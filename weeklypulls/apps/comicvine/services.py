import time
import logging
import datetime
from datetime import timedelta
from typing import Optional, Any, TypedDict, Dict, List
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.utils import timezone

from simyan.comicvine import Comicvine
from simyan.schemas.issue import BasicIssue
from simyan.schemas.volume import BasicVolume
from simyan.schemas.generic_entries import GenericEntry as CVPublisher
from simyan.errors import ServiceError

from .http import make_comicvine
from .models import ComicVineVolume, ComicVinePublisher

logger = logging.getLogger(__name__)


class WeeklyPrimeSummary(TypedDict):
    created: int
    updated: int
    fetched: int
    complete: bool
    next_page: int
    next_date: Optional[datetime.date]


class ComicVineService:
    """
    Service class for interacting with ComicVine API using Simyan
    with built-in rate limiting and caching.
    """

    def __init__(self):
        self.api_key: Optional[str] = settings.COMICVINE_API_KEY
        self.cache_expire_hours: int = (
            settings.COMICVINE_CACHE_EXPIRE_HOURS
            if hasattr(settings, "COMICVINE_CACHE_EXPIRE_HOURS")
            else 24 * 6
        )

        self.cv: Optional[Comicvine]
        if not self.api_key:
            logger.error("ComicVine API key not configured")
            self.cv = None
        else:
            http_timeout = (
                settings.COMICVINE_HTTP_TIMEOUT
                if hasattr(settings, "COMICVINE_HTTP_TIMEOUT")
                else 12
            )
            # Cache and rate limit live in Postgres, shared by every process.
            self.cv = make_comicvine(self.api_key, http_timeout)
            self._count_requests(self.cv)

    # Real requests (cache misses) and cache hits made through this service.
    # ComicVine allows ~200 requests an hour, so every real one is logged.
    requests_made = 0
    cache_hits = 0

    def _count_requests(self, cv: Comicvine) -> None:
        session = cv._session
        send = session.send

        def counted_send(request, **kwargs):
            start = time.time()
            response = send(request, **kwargs)
            if getattr(response, "from_cache", False):
                self.cache_hits += 1
            else:
                self.requests_made += 1
                url = urlsplit(request.url)
                # Never log the full URL: its query string holds the API key.
                filt = parse_qs(url.query).get("filter", [""])[0]
                logger.info(
                    "ComicVine request #%s %s filter=%r status=%s %sms",
                    self.requests_made,
                    url.path.removeprefix("/api"),
                    filt,
                    response.status_code,
                    int((time.time() - start) * 1000),
                )
            return response

        session.send = counted_send

    # -------------------------
    # Public API
    # -------------------------
    def get_volume(
        self, volume_id: int, force_refresh: bool = False
    ) -> Optional[ComicVineVolume]:
        """Get volume data, either from cache or API."""
        if not self.cv:
            logger.error("ComicVine API not configured")
            return None

        volume: Optional[ComicVineVolume]
        try:
            volume = ComicVineVolume.objects.get(cv_id=volume_id)
            if (
                not force_refresh
                and not volume.is_cache_expired()
                and not volume.api_fetch_failed
            ):
                return volume
        except ComicVineVolume.DoesNotExist:
            volume = None

        # Avoid retry loops on recent failures
        if volume and volume.api_fetch_failed:
            delta = timezone.now() - (volume.api_last_failure or timezone.now())
            if delta < timedelta(hours=1):
                return volume

        logger.info(f"Fetching volume {volume_id} from ComicVine API")
        start = time.time()
        try:
            cv_volume = self.cv.get_volume(volume_id)
            took_ms = int((time.time() - start) * 1000)
            logger.info(f"API SUCCESS: volume/{volume_id} - {took_ms}ms")
            volume = self._apply_cv_volume_payload(volume, cv_volume)
            return volume
        except ServiceError as e:
            took_ms = int((time.time() - start) * 1000)
            logger.error(
                f"API ERROR: volume/{volume_id} - Simyan error: {e} - {took_ms}ms"
            )
        except Exception as e:
            took_ms = int((time.time() - start) * 1000)
            logger.error(
                f"API ERROR: volume/{volume_id} - Unexpected error: {e} - {took_ms}ms"
            )

        # A volume can't be stored without a publisher, so only an existing
        # one can record the failure.
        if not volume:
            return None
        volume.mark_api_failure()
        volume.save()
        return volume

    def search_volumes(self, query: str, limit: int = 20) -> List[ComicVineVolume]:
        """Live-search ComicVine for volumes by name and upsert results into the cache.

        Used as a fallback when a text search finds nothing locally - e.g. a
        newly launched series that's never been primed/cached yet.
        """
        if not self.cv:
            logger.error("ComicVine API not configured")
            return []

        start = time.time()
        try:
            cv_volumes = self.cv.search_volumes(query, max_results=limit)
            took_ms = int((time.time() - start) * 1000)
            logger.info(
                f"API SUCCESS: search_volumes '{query}' - {len(cv_volumes)} results - {took_ms}ms"
            )
        except ServiceError as e:
            took_ms = int((time.time() - start) * 1000)
            logger.error(f"API ERROR: search_volumes '{query}': {e} - {took_ms}ms")
            return []
        except Exception as e:
            took_ms = int((time.time() - start) * 1000)
            logger.error(
                f"Unexpected error in search_volumes '{query}': {e} - {took_ms}ms"
            )
            return []

        volumes = []
        for cv_volume in cv_volumes:
            try:
                existing = ComicVineVolume.objects.filter(cv_id=cv_volume.id).first()
                volumes.append(self._apply_cv_volume_payload(existing, cv_volume))
            except Exception as e:
                logger.error(f"Error upserting searched volume {cv_volume.id}: {e}")
        return volumes

    # Upper bound on issues fetched per backfill request group (5 requests).
    BACKFILL_GROUP_ISSUES = 500

    def backfill_issues(
        self, volumes: List[ComicVineVolume], *, max_requests: int
    ) -> int:
        """Fetch every issue of the given volumes, many volumes per request.

        Volumes are grouped (by their ComicVine issue counts) so each group
        needs at most ~5 requests, using a `volume:a|b|c` filter. Stops
        before starting a group once max_requests real requests are spent.
        Returns the number of issues saved.
        """
        from .models import ComicVineIssue

        if not self.cv:
            return 0

        groups: List[List[ComicVineVolume]] = []
        group: List[ComicVineVolume] = []
        group_issues = 0
        for volume in volumes:
            count = max(volume.count_of_issues, 1)
            if group and (
                group_issues + count > self.BACKFILL_GROUP_ISSUES
                or len(group) >= self.VOLUME_BATCH_SIZE
            ):
                groups.append(group)
                group, group_issues = [], 0
            group.append(volume)
            group_issues += count
        if group:
            groups.append(group)

        saved = 0
        budget_start = self.requests_made
        for group in groups:
            if self.requests_made - budget_start >= max_requests:
                break
            by_id = {v.cv_id: v for v in group}
            expected = sum(max(v.count_of_issues, 1) for v in group)
            try:
                issues = self._list_issues(
                    {
                        "filter": "volume:" + "|".join(str(v) for v in by_id),
                        "sort": "id:asc",
                    },
                    # Room for issues ComicVine added since its count; simyan
                    # stops early when the results run out.
                    max_results=expected + 100,
                )
            except Exception:
                # Budget used up or ComicVine down: keep what's saved and
                # let the next run continue.
                logger.warning("Issue backfill stopped early", exc_info=True)
                break
            for s_issue in issues:
                volume = by_id.get(s_issue.volume.id)
                if volume is None:
                    continue
                defaults, _, _ = self._build_issue_defaults(s_issue, volume)
                ComicVineIssue.objects.update_or_create(
                    cv_id=s_issue.id, defaults=defaults
                )
                saved += 1
            ComicVineVolume.objects.filter(cv_id__in=list(by_id)).update(
                issues_fetched_at=timezone.now()
            )
        return saved

    # A week that ended this long ago won't gain or change issues often
    # enough to re-fetch automatically.
    SETTLED_WEEK_AGE = timedelta(weeks=4)

    def week_expiry(self, week_start: datetime.date) -> datetime.datetime:
        """When a fully fetched week should next be re-fetched."""
        week_end = week_start + timedelta(days=6)
        if timezone.now().date() - week_end > self.SETTLED_WEEK_AGE:
            return timezone.now() + timedelta(days=365)
        # Recent and upcoming weeks still gain issues and dates.
        return timezone.now() + timedelta(days=1)

    def prime_week(
        self, week_start: datetime.date, *, max_batches: int = 1, force: bool = False
    ) -> Dict[str, Any]:
        """Fetch a week's issues from ComicVine unless the stored copy is fresh.

        Each batch is up to 100 issues (one request, plus one for any new
        series). Progress is saved on ComicVineWeek, so a week bigger than
        max_batches resumes on the next call. Returns the priming state:
        {"complete", "next_date", "next_page"}.
        """
        from .models import ComicVineWeek

        week, _ = ComicVineWeek.objects.get_or_create(
            week_start=week_start,
            defaults={"cache_expires": timezone.now(), "priming_complete": False},
        )
        fresh = (
            week.priming_complete
            and not week.is_cache_expired()
            and not week.api_fetch_failed
        )
        if (fresh and not force) or not self.cv:
            return {
                "complete": week.priming_complete or not self.cv,
                "next_date": week.next_date_to_prime,
                "next_page": week.current_day_page,
            }

        # A completed week that expired starts over from the beginning.
        if week.priming_complete:
            week.next_date_to_prime = None
            week.current_day_page = 1

        week_end = week_start + timedelta(days=6)
        summary: Dict[str, Any] = {"complete": False}
        try:
            for _ in range(max_batches):
                summary = self.prime_issues_for_date_range(
                    week_start,
                    week_end,
                    start_page=week.current_day_page or 1,
                    resume_date=week.next_date_to_prime,
                )
                if summary.get("complete"):
                    week.next_date_to_prime = None
                    week.current_day_page = 0
                    break
                week.next_date_to_prime = summary.get("next_date")
                week.current_day_page = int(summary.get("next_page") or 1)
        except Exception:
            logger.exception("Priming week %s failed", week_start)
            week.mark_api_failure()
            week.cache_expires = timezone.now() + timedelta(minutes=5)
            week.save()
            return {
                "complete": False,
                "next_date": week.next_date_to_prime,
                "next_page": week.current_day_page,
            }

        week.reset_api_failure()
        week.priming_complete = bool(summary.get("complete"))
        week.cache_expires = (
            self.week_expiry(week_start)
            if week.priming_complete
            # Unfinished: let the next request (or the page's auto-continue)
            # pick up where this one stopped.
            else timezone.now() + timedelta(seconds=60)
        )
        week.save()
        return {
            "complete": week.priming_complete,
            "next_date": week.next_date_to_prime,
            "next_page": week.current_day_page,
        }

    def prime_issues_for_date_range(
        self,
        start_date: datetime.date,
        end_date: datetime.date,
        *,
        start_page: int = 1,
        resume_date: Optional[datetime.date] = None,
    ) -> WeeklyPrimeSummary:
        """Fetch and upsert all issues with store_date in [start_date, end_date].

        Uses a single ComicVine date-range filter (store_date:START|END) instead
        of one query per day - the API supports range filters natively, and
        simyan already paginates internally up to `max_results`. `start_page`
        is reused here as an item offset (not a page number) so an interrupted
        prime can resume mid-range without refetching already-processed issues.
        """
        if not self.cv:
            logger.warning("ComicVine API not configured; skipping weekly prime")
            return {"created": 0, "updated": 0, "fetched": 0, "complete": True}

        from .models import ComicVineIssue

        delta_days = (timezone.now().date() - start_date).days
        weeks_back = max(0, delta_days // 7)
        ttl_days = weeks_back + 1

        range_start = resume_date or start_date
        if range_start > end_date:
            # Stale resume marker (e.g. from before this range-query rewrite,
            # when next_date could be end_date + 1) - nothing left to fetch.
            return {"created": 0, "updated": 0, "fetched": 0, "complete": True}
        offset = max(0, start_page - 1)
        # Cap at ComicVine's own per-page size (100) so simyan never chains
        # more than one real HTTP call - and thus one rate-limit wait - per
        # request. A range with more results than this resumes via next_page
        # on a subsequent request instead of blocking longer here.
        max_results = 100

        issues = self._list_issues(
            {
                "offset": offset,
                "filter": (
                    f"store_date:{range_start.strftime('%Y-%m-%d')}"
                    f"|{end_date.strftime('%Y-%m-%d')}"
                ),
                # Unique and stable, so offset paging never skips or repeats an
                # issue; store_date has ties that may come back in any order.
                "sort": "id:asc",
            },
            max_results=max_results,
        )

        # Look up every series in this batch at once: one request instead of
        # one per new series, which at ComicVine's 200 requests/hour limit is
        # the difference between a week loading in a few clicks or never.
        volumes = self._ensure_volumes({i.volume.id: i.volume.name for i in issues})

        # Saving is database-only, so the whole batch is stored: a time budget
        # here only threw away a ComicVine response we'd already paid for.
        processed = 0
        failed = False
        try:
            for s_issue in issues:
                volume = volumes.get(s_issue.volume.id)
                if volume is not None:
                    defaults, _, _ = self._build_issue_defaults(s_issue, volume)
                    # Override per-issue cache TTL based on week recency
                    defaults["cache_expires"] = timezone.now() + timedelta(
                        days=ttl_days
                    )
                    ComicVineIssue.objects.update_or_create(
                        cv_id=s_issue.id, defaults=defaults
                    )

                processed += 1
        except Exception:
            # Resume from the first unsaved issue rather than marking the
            # week complete with a gap in it.
            failed = True
            logger.exception(
                "Error saving weekly issues for %s..%s", range_start, end_date
            )

        more_available = len(issues) >= max_results
        complete = not failed and not more_available

        summary = {
            "created": 0,
            "updated": 0,
            "fetched": processed,
            "complete": complete,
            "next_page": 1 if complete else offset + processed + 1,
            "next_date": None if complete else range_start,
        }
        logger.info(
            f"Weekly prime {start_date}..{end_date}: {summary['fetched']} fetched"
        )
        return summary

    def _ensure_utc(
        self, dt: Optional[datetime.datetime]
    ) -> Optional[datetime.datetime]:
        if dt is None:
            return None
        if timezone.is_naive(dt):
            return timezone.make_aware(dt, datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)

    def _list_issues(
        self, params: Dict[str, Any], max_results: int = 500
    ) -> List[BasicIssue]:
        """Call simyan's list_issues; simyan pages 100 results per request.

        Errors are logged and re-raised: an empty list would be read as "no
        issues", and a week or series would be saved as complete and empty.
        """
        if not self.cv:
            return []
        start = time.time()
        try:
            result = self.cv.list_issues(params=params, max_results=max_results)
        except Exception as e:
            took_ms = int((time.time() - start) * 1000)
            logger.error(f"API ERROR list_issues {params}: {e} - {took_ms}ms")
            raise
        took_ms = int((time.time() - start) * 1000)
        logger.info(
            f"API SUCCESS: list_issues {params} - {len(result)} issues - {took_ms}ms"
        )
        return result

    def _get_or_create_publisher(
        self, payload: CVPublisher
    ) -> Optional[ComicVinePublisher]:
        if not payload:
            return None
        pub_id = payload.id
        pub_name = payload.name
        try:
            publisher_obj, _ = ComicVinePublisher.objects.get_or_create(
                cv_id=pub_id, defaults={"name": pub_name or f"Publisher {pub_id}"}
            )
            if pub_name and publisher_obj.name != pub_name:
                publisher_obj.name = pub_name
                publisher_obj.save(update_fields=["name"])
            return publisher_obj
        except Exception:
            return None

    # ComicVine's list endpoints return at most 100 results per request.
    VOLUME_BATCH_SIZE = 100

    def _ensure_volumes(
        self, names_by_id: Dict[int, Optional[str]]
    ) -> Dict[int, ComicVineVolume]:
        """Return the cached volume for each id, fetching uncached ones.

        A volume ComicVine gives no publisher for can't be stored (publisher
        is required), so it's left out, and so are its issues.
        """
        found: Dict[int, ComicVineVolume] = {
            v.cv_id: v
            for v in ComicVineVolume.objects.filter(cv_id__in=list(names_by_id))
        }
        missing = [vol_id for vol_id in names_by_id if vol_id not in found]
        found.update(self.refresh_volumes(missing))
        return found

    def refresh_volumes(self, volume_ids: List[int]) -> Dict[int, ComicVineVolume]:
        """Fetch volumes from ComicVine, 100 per request, and save them.

        Uses an `id:a|b|c` filter. Returns the saved volumes by id; ids that
        ComicVine didn't return, or returned without a publisher, are absent.
        """
        found: Dict[int, ComicVineVolume] = {}
        missing = list(volume_ids)
        existing = {
            v.cv_id: v for v in ComicVineVolume.objects.filter(cv_id__in=missing)
        }
        if missing and self.cv:
            for i in range(0, len(missing), self.VOLUME_BATCH_SIZE):
                chunk = missing[i : i + self.VOLUME_BATCH_SIZE]
                try:
                    cv_volumes = self.cv.list_volumes(
                        {"filter": "id:" + "|".join(str(v) for v in chunk)},
                        max_results=self.VOLUME_BATCH_SIZE,
                    )
                except Exception:
                    logger.exception(
                        "Batch volume lookup failed for %s ids", len(chunk)
                    )
                    continue
                for cv_volume in cv_volumes:
                    if cv_volume.publisher is None:
                        continue
                    found[cv_volume.id] = self._apply_cv_volume_payload(
                        existing.get(cv_volume.id), cv_volume
                    )
        return found

    def _apply_cv_volume_payload(
        self, volume: Optional[ComicVineVolume], cv_volume: BasicVolume
    ) -> ComicVineVolume:
        vol_id = cv_volume.id

        if volume is None:
            volume = ComicVineVolume(cv_id=vol_id)

        name = cv_volume.name
        volume.name = name or (f"Volume {vol_id}" if vol_id else volume.name)
        volume.start_year = cv_volume.start_year
        volume.count_of_issues = cv_volume.issue_count or 0
        volume.summary = cv_volume.summary
        image = cv_volume.image
        volume.image_small_url = str(image.small_url) if image else None
        volume.image_medium_url = str(image.medium_url) if image else None
        volume.site_url = str(cv_volume.site_url) if cv_volume.site_url else None
        first, last = cv_volume.first_issue, cv_volume.last_issue
        volume.first_issue_number = first.number if first else None
        volume.first_issue_name = first.name if first else None
        volume.last_issue_number = last.number if last else None
        volume.last_issue_name = last.name if last else None
        volume.details_fetched_at = timezone.now()
        pub = cv_volume.publisher

        if pub is not None:
            publisher_obj = self._get_or_create_publisher(pub)
            if publisher_obj:
                volume.publisher = publisher_obj

        volume.cache_expires = timezone.now() + timedelta(hours=self.cache_expire_hours)
        volume.reset_api_failure()
        volume.save()

        return volume

    def _build_issue_defaults(
        self, s_issue: BasicIssue, volume: ComicVineVolume
    ) -> tuple[Dict[str, Any], Optional[datetime.date], Optional[datetime.datetime]]:
        img = s_issue.image
        defaults = {
            "volume": volume,
            "date": (s_issue.store_date or s_issue.cover_date),
            "date_added": self._ensure_utc(s_issue.date_added),
            "date_last_updated": self._ensure_utc(s_issue.date_last_updated),
            "cache_expires": timezone.now() + timedelta(hours=self.cache_expire_hours),
            "image_original_url": str(img.original_url),
            "image_thumbnail_url": str(img.thumbnail),
            "image_tiny_url": str(img.tiny_url),
            "image_icon_url": str(img.icon_url),
            "image_screen_url": str(img.screen_url),
            "image_super_url": str(img.super_url),
            "image_large_screen_url": str(img.large_screen_url),
            "name": s_issue.name,
            "number": s_issue.number,
            "description": s_issue.description,
            "api_url": str(s_issue.api_url),
            "site_url": str(s_issue.site_url),
        }

        return defaults, s_issue.store_date, s_issue.date_added
