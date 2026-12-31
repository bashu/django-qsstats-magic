import datetime as dt
from collections.abc import Callable
from typing import Any
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.db.models import Avg
from django.db.models import Count
from django.db.models import Sum
from django.db.models.functions import TruncDate
from django.utils import timezone

import pytest

from qsstats import QuerySetStats

from .models import NamedDateSample


@pytest.fixture
def statistics(db: None, today: dt.datetime) -> QuerySetStats:
    for identifier, offset in [(10, 0), (20, 0), (30, 1)]:
        User.objects.create(
            id=identifier,
            username=f"u{identifier}",
            date_joined=today + dt.timedelta(days=offset),
        )
    return QuerySetStats(User.objects.all(), "date_joined")


def test_named_time_series_one_query(
    statistics: QuerySetStats,
    today: dt.datetime,
    django_assert_num_queries: Any,
) -> None:
    with django_assert_num_queries(1):
        result = statistics.time_series(
            today,
            today + dt.timedelta(days=2),
            aggregates={"count": Count("id"), "total": Sum("id"), "average": Avg("id")},
        )
    assert result == [
        (today, {"count": 2, "total": 30, "average": 15}),
        (today + dt.timedelta(days=1), {"count": 1, "total": 30, "average": 30}),
        (today + dt.timedelta(days=2), {"count": 0, "total": None, "average": None}),
    ]


def test_multi_unit_aggregates_use_rows_not_daily_subtotals(
    statistics: QuerySetStats,
    today: dt.datetime,
    django_assert_num_queries: Any,
) -> None:
    with django_assert_num_queries(1):
        result = statistics.time_series(
            today,
            today + dt.timedelta(days=3),
            interval="2days",
            aggregates={
                "count": Count("id"),
                "total": Sum("id"),
                "average": Avg("id"),
                "active": Count("is_active", distinct=True),
            },
        )
    assert result == [
        (today, {"count": 3, "total": 60, "average": 20, "active": 1}),
        (
            today + dt.timedelta(days=2),
            {"count": 0, "total": None, "average": None, "active": 0},
        ),
    ]


@pytest.mark.parametrize("interval", ["days", "2days"])
def test_empty_defaults_and_bucket_independence(
    statistics: QuerySetStats,
    today: dt.datetime,
    interval: str,
    django_assert_num_queries: Any,
) -> None:
    statistics.qs = User.objects.filter(username="missing")
    with django_assert_num_queries(1):
        result = statistics.time_series(
            today,
            today + dt.timedelta(days=4),
            interval=interval,
            aggregates={"count": Count("id"), "total": Sum("id", default=7)},
        )
    assert all(value == {"count": 0, "total": 7} for _, value in result)
    result[0][1]["count"] = 99
    assert result[1][1]["count"] == 0


@pytest.mark.parametrize(
    "method",
    [
        lambda q, day, **kw: q.for_day(day, **kw),
        lambda q, day, **kw: q.this_day(**kw),
        lambda q, day, **kw: q.until(day, **kw),
        lambda q, day, **kw: q.until_now(**kw),
        lambda q, day, **kw: q.pivot(day, **kw),
        lambda q, day, **kw: q.after(day - dt.timedelta(days=1), **kw),
        lambda q, day, **kw: q.after_now(**kw),
    ],
)
def test_period_and_pivot_methods_one_query(
    statistics: QuerySetStats,
    today: dt.datetime,
    method: Callable[..., Any],
    django_assert_num_queries: Any,
) -> None:
    with django_assert_num_queries(1):
        result = method(
            statistics,
            today,
            aggregates={"count": Count("id"), "total": Sum("id")},
        )
    with django_assert_num_queries(2):
        expected = {
            "count": method(statistics, today, aggregate=Count("id")),
            "total": method(statistics, today, aggregate=Sum("id")),
        }
    assert result == expected


@pytest.mark.parametrize(
    "aggregates",
    [
        {},
        {"d": Count("id")},
        {"bad name": Count("id")},
        {"class": Count("id")},
        {1: Count("id")},
    ],
)
def test_invalid_names_rejected_without_query(
    statistics: QuerySetStats,
    today: dt.datetime,
    aggregates: Any,
    django_assert_num_queries: Any,
) -> None:
    with (
        django_assert_num_queries(0),
        pytest.raises(ValueError, match=r"mapping|names"),
    ):
        statistics.time_series(today, aggregates=aggregates)


def test_conflicting_arguments_and_invalid_expression(
    statistics: QuerySetStats,
    today: dt.datetime,
    django_assert_num_queries: Any,
) -> None:
    with django_assert_num_queries(0):
        with pytest.raises(ValueError, match="not both"):
            statistics.time_series(
                today,
                aggregate=Count("id"),
                aggregates={"n": Count("id")},
            )
        with pytest.raises(ValueError, match="not both"):
            statistics.this_day(aggregate=Count("id"), aggregates={"n": Count("id")})
        with pytest.raises(TypeError, match="Django Aggregate"):
            statistics.this_day(aggregates={"n": "id"})


def test_named_option_does_not_change_scalar_defaults(
    statistics: QuerySetStats,
    today: dt.datetime,
) -> None:
    statistics.aggregate = Sum("id")
    assert statistics.this_day(aggregates={"n": Count("id")}) == {"n": 2}
    expected_total = 30
    assert statistics.this_day() == expected_total
    assert statistics.time_series(today, today) == [(today, 30)]
    assert statistics.time_series(today, today, aggregate=Count("id")) == [(today, 2)]


@pytest.mark.django_db
@pytest.mark.parametrize("interval", ["days", "2days"])
def test_date_field_uses_calendar_dates(
    settings: Any,
    interval: str,
    django_assert_num_queries: Any,
) -> None:
    settings.TIME_ZONE = "America/Chicago"
    settings.USE_TZ = True
    NamedDateSample.objects.bulk_create(
        [
            NamedDateSample(day=dt.date(2026, 1, 1), value=10),
            NamedDateSample(day=dt.date(2026, 1, 2), value=30),
        ],
    )
    with timezone.override("UTC"), django_assert_num_queries(1):
        result = QuerySetStats(NamedDateSample.objects.all(), "day").time_series(
            dt.date(2026, 1, 1),
            dt.date(2026, 1, 4),
            interval=interval,
            aggregates={"n": Count("id"), "mean": Avg("value")},
        )
    expected = (
        [{"n": 2, "mean": 20}, {"n": 0, "mean": None}]
        if interval == "2days"
        else [
            {"n": 1, "mean": 10},
            {"n": 1, "mean": 30},
            {"n": 0, "mean": None},
            {"n": 0, "mean": None},
        ]
    )
    assert [value for _, value in result] == expected


@pytest.mark.django_db
def test_multi_hour_bucket_across_dst_fold(
    settings: Any,
    django_assert_num_queries: Any,
) -> None:
    settings.TIME_ZONE = "America/New_York"
    settings.USE_TZ = True
    zone = ZoneInfo("America/New_York")
    start = dt.datetime(2026, 11, 1, 1, tzinfo=zone)
    for fold in (0, 1):
        User.objects.create(
            username=f"fold-{fold}",
            date_joined=start.replace(minute=30, fold=fold),
        )
    with timezone.override(zone), django_assert_num_queries(1):
        result = QuerySetStats(User.objects.all(), "date_joined").time_series(
            start,
            start.replace(hour=4),
            interval="2hours",
            aggregates={"n": Count("id")},
        )
    assert result == [(start, {"n": 2}), (start.replace(hour=3), {"n": 0})]


@pytest.mark.django_db
def test_named_date_period_and_pivot_use_calendar_dates(settings: Any) -> None:
    settings.TIME_ZONE = "America/Chicago"
    settings.USE_TZ = True
    NamedDateSample.objects.bulk_create(
        [
            NamedDateSample(day=dt.date(2026, 1, 1), value=10),
            NamedDateSample(day=dt.date(2026, 1, 2), value=30),
        ],
    )
    with timezone.override("UTC"):
        qss = QuerySetStats(NamedDateSample.objects.all(), "day")
        moment = dt.datetime(2026, 1, 2, tzinfo=dt.UTC)
        assert qss.for_day(moment, aggregates={"n": Count("id")}) == {"n": 1}
        assert qss.after(moment, aggregates={"n": Count("id")}) == {"n": 1}
        assert qss.until(moment, aggregates={"n": Count("id")}) == {"n": 2}


@pytest.mark.django_db
def test_annotated_dates_use_calendar_buckets(settings: Any) -> None:
    settings.TIME_ZONE = "America/Chicago"
    settings.USE_TZ = True
    with timezone.override("UTC"):
        for day in (1, 2):
            User.objects.create(
                username=f"day-{day}",
                date_joined=dt.datetime(2026, 1, day, 12, tzinfo=dt.UTC),
            )
        qs = User.objects.annotate(day=TruncDate("date_joined"))
        qss = QuerySetStats(qs, "day")
        result = qss.time_series(
            dt.date(2026, 1, 1),
            dt.date(2026, 1, 4),
            interval="2days",
            aggregates={"n": Count("id")},
        )
        assert [value for _, value in result] == [{"n": 2}, {"n": 0}]
        day_result = qss.for_day(dt.date(2026, 1, 2), aggregates={"n": Count("id")})
        assert day_result == {"n": 1}
