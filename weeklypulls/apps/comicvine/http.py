"""ComicVine HTTP layer: a response cache and a rate limit, both in Postgres.

simyan keeps its cache and rate-limit counters in SQLite files under
~/.cache. On Railway those files belong to one container: they vanish on
each deploy, and the web service and the nightly job each count their own
200 requests an hour against a key they share. Here both live in our
database, so every process shares one cache and one budget.

ComicVine's terms: "200 requests per resource, per hour", and too many
requests per second "may receive temporary blocks".
"""

import logging
import time
import zlib
from datetime import timedelta
from typing import Iterator, Optional
from urllib.parse import urlparse

from django.db import connection
from django.utils import timezone
from requests import PreparedRequest, RequestException, Response, Session
from requests_cache import CacheMixin
from requests_cache.backends.base import BaseCache, BaseStorage
from simyan.comicvine import Comicvine

from .models import ComicVineHTTPResponse, ComicVineRequest

logger = logging.getLogger(__name__)

# Below ComicVine's 200 per resource per hour, leaving room for clock skew.
HOURLY_LIMIT = 190
# Minimum spacing between any two requests, across all processes.
MIN_INTERVAL = timedelta(seconds=1)
# Any Postgres advisory-lock key unique to this purpose.
GATE_LOCK_KEY = 0x0C0DE5  # "comic vine gate"


class ComicVineBudgetExhausted(RequestException):
    """No requests left for this resource this hour.

    A RequestException, so simyan reports it as a ServiceError and the
    response cache can fall back to a stale copy (stale_if_error)."""


def resource_name(url: str) -> str:
    """The rate-limit bucket for a URL, named as simyan names them:
    /api/issues/ -> "issues", /api/volume/4050-1/ -> "get_volume"."""
    parts = [p for p in urlparse(url).path.split("/") if p]
    if parts[:1] == ["api"]:
        parts = parts[1:]
    if len(parts) == 2:
        return f"get_{parts[0]}"
    if len(parts) == 1:
        return parts[0]
    return "comicvine"


def acquire(resource: str) -> None:
    """Record a request against the shared budget, or raise if none is left.

    Serialized with a Postgres advisory lock so concurrent processes can't
    both take the last slot. Waits out the per-second spacing (at most a
    second); never waits for the hourly window, since a web request
    shouldn't hang for up to an hour.
    """
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_lock(%s)", [GATE_LOCK_KEY])
        try:
            now = timezone.now()
            window = ComicVineRequest.objects.filter(
                resource=resource, at__gte=now - timedelta(hours=1)
            )
            if window.count() >= HOURLY_LIMIT:
                oldest = window.order_by("at").values_list("at", flat=True).first()
                retry_in = oldest + timedelta(hours=1) - now
                message = (
                    f"ComicVine budget for {resource} used up; "
                    f"next request allowed in {int(retry_in.total_seconds())}s"
                )
                # simyan rewords this as "Unable to connect", so say it here.
                logger.warning(message)
                raise ComicVineBudgetExhausted(message)
            last = (
                ComicVineRequest.objects.order_by("-at")
                .values_list("at", flat=True)
                .first()
            )
            if last is not None:
                wait = (last + MIN_INTERVAL - now).total_seconds()
                if wait > 0:
                    time.sleep(wait)
            ComicVineRequest.objects.create(resource=resource, at=timezone.now())
        finally:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [GATE_LOCK_KEY])


def prune_request_log(older_than: timedelta = timedelta(days=7)) -> int:
    """Delete request-log rows past the point anything reads them."""
    deleted, _ = ComicVineRequest.objects.filter(
        at__lt=timezone.now() - older_than
    ).delete()
    return deleted


class PostgresStorage(BaseStorage):
    """requests-cache storage backed by ComicVineHTTPResponse rows."""

    def __getitem__(self, key: str):
        value = (
            ComicVineHTTPResponse.objects.filter(key=key)
            .values_list("value", flat=True)
            .first()
        )
        if value is None:
            raise KeyError(key)
        return self.deserialize(key, zlib.decompress(bytes(value)).decode())

    def __setitem__(self, key: str, value) -> None:
        data = self.serialize(value)
        if isinstance(data, str):
            data = data.encode()
        ComicVineHTTPResponse.objects.update_or_create(
            key=key,
            defaults={
                "value": zlib.compress(data, 9),
                "url": getattr(value, "url", "") or "",
                "expires": getattr(value, "expires", None),
            },
        )

    def __delitem__(self, key: str) -> None:
        deleted, _ = ComicVineHTTPResponse.objects.filter(key=key).delete()
        if not deleted:
            raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        return iter(list(ComicVineHTTPResponse.objects.values_list("key", flat=True)))

    def __len__(self) -> int:
        return ComicVineHTTPResponse.objects.count()

    def bulk_delete(self, keys) -> None:
        ComicVineHTTPResponse.objects.filter(key__in=list(keys)).delete()

    def clear(self) -> None:
        ComicVineHTTPResponse.objects.all().delete()


class PostgresCache(BaseCache):
    """requests-cache backend storing responses in Postgres.

    Redirects stay in memory: ComicVine's API doesn't redirect.
    """

    def __init__(self, **kwargs):
        super().__init__(cache_name="comicvine", **kwargs)
        self.responses = PostgresStorage(serializer="json")

    def prune(self, older_than: timedelta) -> int:
        """Delete responses that expired more than `older_than` ago.

        Expired responses are kept a while on purpose: stale_if_error serves
        them when ComicVine is down or the budget is used up.
        """
        deleted, _ = ComicVineHTTPResponse.objects.filter(
            expires__lt=timezone.now() - older_than
        ).delete()
        return deleted


def is_success(response: Response) -> bool:
    """Only cache real answers. ComicVine reports some errors (bad filter,
    rate limit) as HTTP 200 with a non-1 status_code in the body."""
    if response.status_code != 200:
        return False
    try:
        return response.json().get("status_code") == 1
    except ValueError:
        return False


class RateGateMixin:
    """Charges each real request to the shared budget before sending it.
    Sits under CacheMixin, so cache hits never reach it."""

    def send(self, request: PreparedRequest, **kwargs) -> Response:
        acquire(resource_name(request.url or ""))
        return super().send(request, **kwargs)


class ComicVineSession(CacheMixin, RateGateMixin, Session):
    pass


# How long a response is served from cache without asking ComicVine. Our
# tables decide when data is stale; this only absorbs retries and repeats.
CACHE_FRESH_FOR = timedelta(hours=1)
# How long an expired response may still stand in when a request fails.
CACHE_STALE_FALLBACK = timedelta(days=30)


def make_comicvine(
    api_key: str, timeout: float, base_url: Optional[str] = None
) -> Comicvine:
    """A simyan client whose cache and rate limit live in Postgres."""
    cv = Comicvine(api_key=api_key, timeout=timeout, base_url=base_url)
    old: Optional[Session] = getattr(cv, "_session", None)
    if old is None:
        raise RuntimeError("simyan no longer exposes Comicvine._session")
    session = ComicVineSession(
        backend=PostgresCache(),
        expire_after=CACHE_FRESH_FOR,
        ignored_parameters=["api_key"],
        stale_if_error=int(CACHE_STALE_FALLBACK.total_seconds()),
        filter_fn=is_success,
    )
    session.headers.update(old.headers)
    session.params.update(old.params)
    old.close()
    cv._session = session
    return cv
