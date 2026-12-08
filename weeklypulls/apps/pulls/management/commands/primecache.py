import logging
import math
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db.models import Count, F, Q
from django.utils import timezone
from sentry_sdk.crons import monitor

from weeklypulls.apps.comicvine.http import (
    CACHE_STALE_FALLBACK,
    PostgresCache,
    prune_request_log,
)
from weeklypulls.apps.comicvine.models import ComicVineVolume
from weeklypulls.apps.comicvine.services import ComicVineService
from weeklypulls.apps.pulls.models import Pull

logger = logging.getLogger(__name__)

# Sentry Crons: alerts if the nightly Railway cron run fails, runs long, or
# doesn't happen. Keep the schedule in sync with the primecache service.
MONITOR_CONFIG = {
    "schedule": {"type": "crontab", "value": "0 2 * * *"},
    "timezone": "UTC",
    "checkin_margin": 15,
    "max_runtime": 60,
    "failure_issue_threshold": 1,
    "recovery_threshold": 1,
}

# Weeks kept fresh every night, relative to this week: last week (late
# additions and corrections), this week, and the next two (solicitations).
WEEKS_TO_REFRESH = (-1, 0, 1, 2)
# Batches per week per night; a typical week is 1-2 batches of 100 issues.
WEEK_MAX_BATCHES = 5
# A series whose issue count still doesn't match after a full fetch isn't
# fetched again for this long (ComicVine's counts don't always add up).
BACKFILL_RETRY_AFTER = timedelta(days=7)


class Command(BaseCommand):
    help = (
        "Keep ComicVine data fresh within the API budget: recent weeks, "
        "pulled series, and missing issues of pulled series"
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--limit",
            type=int,
            default=180,
            help="Maximum real ComicVine requests to make (default: 180)",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what would be fetched without making API calls",
        )

    def handle(self, *args, **options):
        if options["dry_run"]:
            return self.prime(**options)
        # A no-op unless Sentry is initialized (production with SENTRY_DSN).
        with monitor(monitor_slug="primecache", monitor_config=MONITOR_CONFIG):
            return self.prime(**options)

    def prime(self, limit, dry_run, **options):
        service = ComicVineService()
        today = timezone.now().date()
        this_monday = today - timedelta(days=today.weekday())
        weeks = [this_monday + timedelta(weeks=n) for n in WEEKS_TO_REFRESH]
        pulled_ids = set(Pull.objects.values_list("series_id", flat=True))
        stale_ids = self._stale_volume_ids(pulled_ids)
        backfill = self._volumes_needing_issues(pulled_ids)

        self.stdout.write(
            f"Plan: {len(weeks)} weeks, {len(stale_ids)} of {len(pulled_ids)} "
            f"pulled series to refresh, {len(backfill)} series missing issues"
        )
        if dry_run:
            issue_total = sum(max(v.count_of_issues, 1) for v in backfill)
            self.stdout.write(
                "DRY RUN - estimated requests: weeks ~"
                f"{2 * len(weeks)}, series {math.ceil(len(stale_ids) / 100)}, "
                f"issues ~{math.ceil(issue_total / 100)}"
            )
            return

        def remaining():
            return limit - service.requests_made

        # 1. Recent weeks: every new issue, for every series, in a few
        # requests. This is how pulled series get their new issues.
        for week_start in weeks:
            if remaining() <= 0:
                break
            info = service.prime_week(week_start, max_batches=WEEK_MAX_BATCHES)
            self.stdout.write(f"Week {week_start}: complete={info['complete']}")

        # 2. Pulled series' details (name, issue count), 100 per request.
        if stale_ids and remaining() > 0:
            max_ids = remaining() * service.VOLUME_BATCH_SIZE
            refreshed = service.refresh_volumes(sorted(stale_ids)[:max_ids])
            self.stdout.write(f"Refreshed {len(refreshed)} pulled series")

        # 3. Pulled series missing issues: full issue lists, many series
        # per request. Recompute, since step 2 may have updated counts.
        backfill = self._volumes_needing_issues(pulled_ids)
        if backfill and remaining() > 0:
            saved = service.backfill_issues(backfill, max_requests=remaining())
            self.stdout.write(f"Backfilled {saved} issues for {len(backfill)} series")

        # 4. Housekeeping: old cached responses and request-log rows.
        pruned = PostgresCache().prune(older_than=CACHE_STALE_FALLBACK)
        pruned_log = prune_request_log()
        self.stdout.write(
            f"Pruned {pruned} cached responses, {pruned_log} request-log rows"
        )

        self.stdout.write(
            self.style.SUCCESS(
                f"Done: {service.requests_made} ComicVine requests "
                f"({service.cache_hits} cache hits), limit {limit}"
            )
        )

    def _stale_volume_ids(self, pulled_ids):
        """Pulled series we don't have, or whose details have expired."""
        fresh = set(
            ComicVineVolume.objects.filter(
                cv_id__in=pulled_ids, cache_expires__gte=timezone.now()
            ).values_list("cv_id", flat=True)
        )
        return pulled_ids - fresh

    def _volumes_needing_issues(self, pulled_ids):
        """Pulled series with fewer stored issues than ComicVine reports."""
        retry_cutoff = timezone.now() - BACKFILL_RETRY_AFTER
        return list(
            ComicVineVolume.objects.filter(cv_id__in=pulled_ids)
            .annotate(stored=Count("issues"))
            .filter(Q(stored=0) | Q(stored__lt=F("count_of_issues")))
            .filter(
                Q(issues_fetched_at__isnull=True)
                | Q(issues_fetched_at__lt=retry_cutoff)
            )
            .order_by("-start_year")
        )
