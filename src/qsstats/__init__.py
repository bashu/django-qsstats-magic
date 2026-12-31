import datetime as dt
import keyword
from collections.abc import Callable
from collections.abc import Mapping
from functools import partial
from typing import Any

from django.core.exceptions import FieldDoesNotExist
from django.db.models import Aggregate
from django.db.models import Case
from django.db.models import Count
from django.db.models import DateField
from django.db.models import DateTimeField
from django.db.models import F
from django.db.models import IntegerField
from django.db.models import QuerySet
from django.db.models import Value
from django.db.models import When
from django.db.models.functions import Trunc
from django.utils import timezone

from dateutil.parser import parse

from qsstats import utils
from qsstats.exceptions import DateFieldMissingError
from qsstats.exceptions import InvalidIntervalError
from qsstats.exceptions import InvalidOperatorError
from qsstats.exceptions import QuerySetMissingError

__all__ = [
    "DateFieldMissingError",
    "InvalidIntervalError",
    "InvalidOperatorError",
    "QuerySetMissingError",
    "QuerySetStats",
]


class QuerySetStats:
    """
    Generates statistics about a queryset using Django aggregates.  QuerySetStats
    is able to handle snapshots of data (for example this day, week, month, or
    year) or generate time series data suitable for graphing.
    """

    def __init__(
        self,
        qs: QuerySet[Any] | None = None,
        date_field: str | None = None,
        aggregate: Aggregate | None = None,
        operator: str | None = None,
        today: dt.datetime | None = None,
    ) -> None:
        self.qs = qs
        self.date_field = date_field
        self.aggregate = aggregate or Count("id", distinct=True)
        self.operator = operator or "lte"
        self.today = today or self.update_today()

    # Aggregates for a specific period of time

    def for_interval(
        self,
        interval: str,
        dt: dt.datetime | dt.date,
        date_field: str | None = None,
        aggregate: Aggregate | None = None,
        *,
        aggregates: Mapping[str, Aggregate] | None = None,
    ) -> Any | None:
        start, end = utils.get_bounds(dt, interval)
        date_field = date_field or self.date_field
        kwargs: dict[str, Any] = {f"{date_field}__range": (start, end)}
        return self._aggregate(date_field, aggregate, kwargs, aggregates=aggregates)

    def this_interval(
        self,
        interval: str,
        date_field: str | None = None,
        aggregate: Aggregate | None = None,
        *,
        aggregates: Mapping[str, Aggregate] | None = None,
    ) -> Any | None:
        method = getattr(self, f"for_{interval}")
        # ``today`` is a date (midnight), so it cannot tell which hour or minute
        # is the current one: those come from the clock.
        moment = (
            utils._get_local_now()  # noqa: SLF001
            if interval in {"minute", "hour"}
            else self.today
        )
        return method(moment, date_field, aggregate, aggregates=aggregates)

    # support for this_* and for_* methods
    def __getattr__(self, name: str) -> Callable[..., Any | None]:
        if name.startswith("for_"):
            return partial(self.for_interval, name[4:])
        if name.startswith("this_"):
            return partial(self.this_interval, name[5:])
        msg = f"{type(self).__name__!r} object has no attribute {name!r}"
        raise AttributeError(msg, name=name, obj=self)

    def time_series(  # noqa: PLR0913, PLR0915, PLR0917, C901
        self,
        start: dt.datetime | dt.date,
        end: dt.datetime | dt.date | None = None,
        interval: str = "days",
        date_field: str | None = None,
        aggregate: Aggregate | None = None,
        engine: object = None,
        *,
        aggregates: Mapping[str, Aggregate] | None = None,
    ) -> list[tuple[dt.datetime, Any]]:
        """Aggregate over time intervals using just 1 sql query"""

        end = end or self.today
        date_field = date_field or self.date_field
        selected = self._select_aggregates(aggregate, aggregates)

        if not date_field:
            msg = "Please provide a date_field."
            raise DateFieldMissingError(msg)

        if self.qs is None:
            msg = "Please provide a queryset."
            raise QuerySetMissingError(msg)

        num, interval = utils._parse_interval(interval)  # noqa: SLF001

        interval_s = interval.rstrip("s")
        start, _ = utils.get_bounds(start, interval_s)
        _, end = utils.get_bounds(end, interval_s)

        kwargs: dict[str, Any] = {f"{date_field}__range": (start, end)}

        # Trunc() unconditionally raises ValueError("tzinfo can only be used
        # with DateTimeField.") if tzinfo is passed for a plain DateField -
        # and a DateField has no timezone component to convert anyway. Only
        # pass tzinfo when date_field actually resolves to a DateTimeField.
        #  TODO: maybe we could use the tzinfo for the user's location
        trunc_kwargs: dict[str, Any] = {}
        try:
            model_field = self.qs.model._meta.get_field(date_field)  # noqa: SLF001
        except (FieldDoesNotExist, AttributeError):
            model_field = None
        if aggregates is not None:
            model_field = F(date_field).resolve_expression(self.qs.query).output_field
        if isinstance(model_field, DateTimeField):
            trunc_kwargs["tzinfo"] = start.tzinfo

        is_date = isinstance(model_field, DateField) and not isinstance(
            model_field,
            DateTimeField,
        )
        if aggregates is not None and is_date:
            kwargs = {f"{date_field}__range": (start.date(), end.date())}

        date_annotation: Trunc | Case = Trunc(date_field, interval_s, **trunc_kwargs)
        buckets = []
        if aggregates is not None and num > 1:
            bounds = _bucket_bounds(start, end, num, interval)
            buckets = [begin for begin, _ in bounds]
            date_annotation = Case(
                *[
                    When(
                        **{
                            f"{date_field}__gte": begin.date() if is_date else begin,
                            f"{date_field}__lt": finish.date() if is_date else finish,
                        },
                        then=Value(index),
                    )
                    for index, (begin, finish) in enumerate(bounds)
                ],
                output_field=IntegerField(),
            )

        aggregate_data = (
            self.qs.filter(**kwargs)
            .annotate(d=date_annotation)
            .order_by()
            .values("d")
            .annotate(**selected)
        )

        today = utils._remove_time(utils._get_local_now())  # noqa: SLF001

        def to_dt(
            truncated: dt.datetime | dt.date | str,
        ) -> dt.datetime:
            if isinstance(truncated, str):
                return parse(truncated, yearfirst=True, default=today)
            if isinstance(truncated, dt.datetime):
                return truncated
            return dt.datetime(
                year=truncated.year,
                month=truncated.month,
                day=truncated.day,
                tzinfo=start.tzinfo,
            )

        if aggregates is not None:
            named_data = {
                (buckets[item["d"]] if num > 1 else to_dt(item["d"])): {
                    name: item[name] for name in selected
                }
                for item in aggregate_data
            }
            empty = self.qs.none().aggregate(**selected)
            if not buckets:
                buckets = [
                    begin for begin, _ in _bucket_bounds(start, end, 1, interval)
                ]
            return [
                (moment, named_data.get(moment, empty.copy())) for moment in buckets
            ]

        data = {to_dt(item["d"]): item["agg"] for item in aggregate_data}

        stat_list: list[tuple[dt.datetime, int]] = []
        moment = start
        while moment < end:
            bucket_start = moment
            value = 0
            for _ in range(num):
                value = value + (data.get(moment) or 0)
                moment = moment + utils.step(interval)

                # Nothing is counted past the end, so a huge count must not
                # keep stepping through empty units.
                if moment >= end:
                    break

            stat_list.append((bucket_start, value))

        return stat_list

    # Aggregate totals using a date or datetime as a pivot

    def until(
        self,
        dt: dt.datetime | dt.date,
        date_field: str | None = None,
        aggregate: Aggregate | None = None,
        *,
        aggregates: Mapping[str, Aggregate] | None = None,
    ) -> Any | None:
        return self.pivot(dt, "lte", date_field, aggregate, aggregates=aggregates)

    def until_now(
        self,
        date_field: str | None = None,
        aggregate: Aggregate | None = None,
        *,
        aggregates: Mapping[str, Aggregate] | None = None,
    ) -> Any | None:
        return self.pivot(
            timezone.now(),
            "lte",
            date_field,
            aggregate,
            aggregates=aggregates,
        )

    def after(
        self,
        dt: dt.datetime | dt.date,
        date_field: str | None = None,
        aggregate: Aggregate | None = None,
        *,
        aggregates: Mapping[str, Aggregate] | None = None,
    ) -> Any | None:
        return self.pivot(dt, "gte", date_field, aggregate, aggregates=aggregates)

    def after_now(
        self,
        date_field: str | None = None,
        aggregate: Aggregate | None = None,
        *,
        aggregates: Mapping[str, Aggregate] | None = None,
    ) -> Any | None:
        return self.pivot(
            timezone.now(),
            "gte",
            date_field,
            aggregate,
            aggregates=aggregates,
        )

    def pivot(
        self,
        dt: dt.datetime | dt.date,
        operator: str | None = None,
        date_field: str | None = None,
        aggregate: Aggregate | None = None,
        *,
        aggregates: Mapping[str, Aggregate] | None = None,
    ) -> Any | None:
        operator = operator or self.operator
        if operator not in ["lt", "lte", "gt", "gte"]:
            msg = "Please provide a valid operator."
            raise InvalidOperatorError(msg)

        kwargs = {f"{date_field or self.date_field}__{operator}": dt}
        return self._aggregate(date_field, aggregate, kwargs, aggregates=aggregates)

    # Utility functions
    def update_today(self) -> dt.datetime:
        self.today = utils._remove_time(utils._get_local_now())  # noqa: SLF001
        return self.today

    def _aggregate(
        self,
        date_field: str | None = None,
        aggregate: Aggregate | None = None,
        filter_kwargs: dict[str, Any] | None = None,
        *,
        aggregates: Mapping[str, Aggregate] | None = None,
    ) -> Any | None:
        date_field = date_field or self.date_field
        selected = self._select_aggregates(aggregate, aggregates)

        if not date_field:
            msg = "Please provide a date_field."
            raise DateFieldMissingError(msg)

        if self.qs is None:
            msg = "Please provide a queryset."
            raise QuerySetMissingError(msg)

        filters = dict(filter_kwargs or {})
        if aggregates is not None:
            field = F(date_field).resolve_expression(self.qs.query).output_field
            if isinstance(field, DateField) and not isinstance(field, DateTimeField):
                for lookup, value in filters.items():
                    filters[lookup] = (
                        tuple(_date_bound(bound) for bound in value)
                        if isinstance(value, tuple)
                        else _date_bound(value)
                    )
        agg = self.qs.filter(**filters).aggregate(**selected)
        return agg if aggregates is not None else agg["agg"]

    def _select_aggregates(
        self,
        aggregate: Aggregate | None,
        aggregates: Mapping[str, Aggregate] | None,
    ) -> dict[str, Aggregate]:
        if aggregates is None:
            return {"agg": aggregate or self.aggregate}
        if aggregate is not None:
            msg = "Pass either aggregate or aggregates, not both."
            raise ValueError(msg)
        if not isinstance(aggregates, Mapping) or not aggregates:
            msg = "aggregates must be a non-empty mapping."
            raise ValueError(msg)
        for name, expression in aggregates.items():
            if (
                not isinstance(name, str)
                or not name.isidentifier()
                or keyword.iskeyword(name)
                or name == "d"
            ):
                msg = "Aggregate names must be identifiers; 'd' is reserved."
                raise ValueError(msg)
            if not isinstance(expression, Aggregate):
                msg = "Each named expression must be a Django Aggregate."
                raise TypeError(msg)
        return dict(aggregates)


def _bucket_bounds(
    start: dt.datetime,
    end: dt.datetime,
    num: int,
    interval: str,
) -> list[tuple[dt.datetime, dt.datetime]]:
    bounds = []
    moment = start
    while moment < end:
        begin = moment
        for _ in range(num):
            moment += utils.step(interval)
            if moment >= end:
                break
        bounds.append((begin, moment))
    return bounds


def _date_bound(value: dt.datetime | dt.date) -> dt.date:
    return value.date() if isinstance(value, dt.datetime) else value
