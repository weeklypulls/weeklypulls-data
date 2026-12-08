from datetime import timedelta

from django.db import migrations
from django.utils import timezone


def refetch_recent_weeks(apps, schema_editor):
    """Re-fetch weeks whose stored copy may have gaps.

    Weeks used to be fetched in offset pages sorted by store_date, which has
    ties, so pages could skip issues. Resume offsets saved under that order
    are meaningless now that fetches sort by id. Reset incomplete weeks and
    recent ones (the nightly job refreshes those); older complete weeks
    expire within 7 days and are re-fetched when next viewed.
    """
    ComicVineWeek = apps.get_model("comicvine", "ComicVineWeek")
    now = timezone.now()
    recent = now.date() - timedelta(weeks=5)
    ComicVineWeek.objects.filter(week_start__gte=recent).update(
        priming_complete=False,
        next_date_to_prime=None,
        current_day_page=1,
        cache_expires=now,
    )
    ComicVineWeek.objects.filter(priming_complete=False).update(
        next_date_to_prime=None, current_day_page=1, cache_expires=now
    )


class Migration(migrations.Migration):
    dependencies = [("comicvine", "0014_volume_issues_fetched_at")]

    operations = [migrations.RunPython(refetch_recent_weeks, migrations.RunPython.noop)]
