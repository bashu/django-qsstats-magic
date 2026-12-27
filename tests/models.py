from django.db import models


class NamedDateSample(models.Model):
    day = models.DateField()
    value = models.IntegerField()

    def __str__(self) -> str:
        return str(self.day)
