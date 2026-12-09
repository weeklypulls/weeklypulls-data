"""Checks that ComicVineService still maps Simyan's schemas onto our models."""

import json
import logging
import threading
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from django.utils import timezone
from simyan.comicvine import Comicvine
from simyan.schemas.issue import BasicIssue
from simyan.schemas.volume import BasicVolume, Volume

from weeklypulls.apps.comicvine.models import (
    ComicVineIssue,
    ComicVinePublisher,
    ComicVineVolume,
)
from weeklypulls.apps.comicvine.services import ComicVineService

URL = "https://comicvine.gamespot.com/api/x/"
IMAGE = {
    key: f"https://comicvine.gamespot.com/a/{key}.jpg"
    for key in (
        "icon_url",
        "medium_url",
        "screen_url",
        "screen_large_url",
        "small_url",
        "super_url",
        "thumb_url",
        "tiny_url",
        "original_url",
    )
} | {"image_tags": "All Images"}


def _entry(id_, name):
    return {"id": id_, "name": name, "api_detail_url": URL, "site_detail_url": URL}


def test_volume_payload_updates_cache(settings):
    settings.COMICVINE_API_KEY = ""
    cv_volume = Volume.model_validate(
        {
            **_entry(1000, "Test Series"),
            "date_added": "2024-01-01 00:00:00",
            "date_last_updated": "2024-01-02 00:00:00",
            "image": IMAGE,
            "count_of_issues": 12,
            "publisher": _entry(31, "Marvel"),
            "start_year": "2024",
        }
    )

    volume = ComicVineService()._apply_cv_volume_payload(None, cv_volume)

    volume = ComicVineVolume.objects.get(cv_id=1000)
    assert volume.name == "Test Series"
    assert volume.start_year == 2024
    assert volume.count_of_issues == 12
    assert volume.publisher.name == "Marvel"


def test_issue_defaults_from_basic_issue(settings):
    settings.COMICVINE_API_KEY = ""
    volume = ComicVineVolume.objects.create(
        cv_id=1000,
        name="Test Series",
        publisher=ComicVinePublisher.objects.create(cv_id=31, name="Marvel"),
        cache_expires=timezone.now() + timedelta(days=1),
    )
    s_issue = BasicIssue.model_validate(
        {
            **_entry(5001, "Issue One"),
            "issue_number": "1",
            "cover_date": "2026-12-01",
            "store_date": "2026-11-25",
            "date_added": "2026-10-01 12:00:00",
            "date_last_updated": "2026-10-02 12:00:00",
            "image": IMAGE,
            "volume": _entry(1000, "Test Series"),
        }
    )

    defaults, store_date, _ = ComicVineService()._build_issue_defaults(s_issue, volume)
    ComicVineIssue.objects.update_or_create(cv_id=s_issue.id, defaults=defaults)

    issue = ComicVineIssue.objects.get(cv_id=5001)
    assert issue.number == "1"
    assert str(issue.date) == "2026-11-25"
    assert issue.date_added.tzinfo is not None
    assert issue.image_original_url.endswith("original_url.jpg")
    assert issue.image_large_screen_url.endswith("screen_large_url.jpg")


class FakeComicvine:
    """Stands in for simyan's client: applies the id/volume/store_date
    filters we use, and counts each call as one real request on `service`."""

    def __init__(self, issues, volumes, service=None):
        self.issues = issues
        self.volumes = {v["id"]: v for v in volumes}
        self.service = service
        self.volume_requests = []
        self.issue_requests = []

    def _spend(self):
        if self.service is not None:
            self.service.requests_made += 1

    def list_issues(self, params, max_results):
        self._spend()
        self.issue_requests.append(params)
        results = self.issues
        for part in params.get("filter", "").split(","):
            key, _, value = part.partition(":")
            if key == "volume":
                ids = {int(v) for v in value.split("|")}
                results = [i for i in results if i["volume"]["id"] in ids]
            elif key == "store_date":
                low, high = value.split("|")
                results = [i for i in results if low <= i["store_date"] <= high]
        offset = int(params.get("offset", 0))
        return [BasicIssue.model_validate(i) for i in results[offset:]][:max_results]

    def list_volumes(self, params, max_results):
        self._spend()
        self.volume_requests.append(params)
        ids = [int(v) for v in params["filter"].removeprefix("id:").split("|")]
        return [
            BasicVolume.model_validate(self.volumes[i])
            for i in ids
            if i in self.volumes
        ]

    def get_volume(self, volume_id):
        raise AssertionError("volumes should be looked up in batches")


def _issue_payload(issue_id, volume_id, store_date="2026-12-02"):
    return {
        **_entry(issue_id, f"Issue {issue_id}"),
        "issue_number": "1",
        "store_date": store_date,
        "date_added": "2026-11-01 12:00:00",
        "date_last_updated": "2026-11-02 12:00:00",
        "image": IMAGE,
        "volume": _entry(volume_id, f"Series {volume_id}"),
    }


def _volume_payload(volume_id, publisher=(31, "Marvel"), count=3):
    return {
        **_entry(volume_id, f"Series {volume_id}"),
        "date_added": "2026-01-01 00:00:00",
        "date_last_updated": "2026-01-02 00:00:00",
        "image": IMAGE,
        "count_of_issues": count,
        "publisher": _entry(*publisher) if publisher else None,
        "start_year": "2026",
    }


def test_weekly_prime_looks_up_new_series_in_one_request(settings):
    settings.COMICVINE_API_KEY = ""
    # 2001 is already cached; 2002 and 2003 are new; 2004 has no publisher.
    ComicVineVolume.objects.create(
        cv_id=2001,
        name="Series 2001",
        publisher=ComicVinePublisher.objects.create(cv_id=31, name="Marvel"),
        cache_expires=timezone.now() + timedelta(days=1),
    )
    fake = FakeComicvine(
        issues=[
            _issue_payload(9001, 2001),
            _issue_payload(9002, 2002),
            _issue_payload(9003, 2002),
            _issue_payload(9004, 2003),
            _issue_payload(9005, 2004),
        ],
        volumes=[
            _volume_payload(2002),
            _volume_payload(2003, (10, "DC Comics")),
            _volume_payload(2004, publisher=None),
        ],
    )
    service = ComicVineService()
    service.cv = fake

    summary = service.prime_issues_for_date_range(date(2026, 11, 30), date(2026, 12, 6))

    assert summary["complete"] is True
    # Only the uncached series, in a single request.
    assert len(fake.volume_requests) == 1
    assert sorted(fake.volume_requests[0]["filter"].removeprefix("id:").split("|")) == [
        "2002",
        "2003",
        "2004",
    ]
    assert set(ComicVineIssue.objects.values_list("cv_id", flat=True)) == {
        9001,
        9002,
        9003,
        9004,
    }
    assert ComicVineVolume.objects.get(cv_id=2003).publisher.name == "DC Comics"


def test_weekly_prime_skips_lookup_when_series_are_cached(settings):
    settings.COMICVINE_API_KEY = ""
    ComicVineVolume.objects.create(
        cv_id=2001,
        name="Series 2001",
        publisher=ComicVinePublisher.objects.create(cv_id=31, name="Marvel"),
        cache_expires=timezone.now() + timedelta(days=1),
    )
    fake = FakeComicvine(issues=[_issue_payload(9001, 2001)], volumes=[])
    service = ComicVineService()
    service.cv = fake

    service.prime_issues_for_date_range(date(2026, 11, 30), date(2026, 12, 6))

    assert fake.volume_requests == []
    assert ComicVineIssue.objects.filter(cv_id=9001).exists()


@pytest.fixture
def fake_comicvine_server():
    """A local stand-in for the ComicVine API that counts real requests."""
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            body = json.dumps(
                {
                    "status_code": 1,
                    "error": "OK",
                    "number_of_total_results": 0,
                    "number_of_page_results": 0,
                    "limit": 100,
                    "offset": 0,
                    "results": [],
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", hits
    server.shutdown()


def test_service_counts_real_requests_and_cache_hits(
    settings, tmp_path, fake_comicvine_server, caplog
):
    base_url, hits = fake_comicvine_server
    settings.COMICVINE_API_KEY = ""
    service = ComicVineService()
    service.cv = Comicvine(
        api_key="secret-key",
        base_url=base_url,
        cache_path=tmp_path / "cache.sqlite",
        ratelimit_path=tmp_path / "ratelimit.sqlite",
    )
    service._count_requests(service.cv)

    with caplog.at_level(logging.INFO):
        service.cv.list_volumes({"filter": "id:1|2"})
        service.cv.list_volumes({"filter": "id:1|2"})  # identical: cached
        service.cv.list_volumes({"filter": "id:3"})

    assert len(hits) == 2
    assert (service.requests_made, service.cache_hits) == (2, 1)
    assert "filter='id:1|2'" in caplog.text
    assert "secret-key" not in caplog.text


def test_weekly_prime_failure_resumes_instead_of_completing(settings, monkeypatch):
    settings.COMICVINE_API_KEY = ""
    fake = FakeComicvine(
        issues=[_issue_payload(9001, 2002), _issue_payload(9002, 2002)],
        volumes=[_volume_payload(2002)],
    )
    service = ComicVineService()
    service.cv = fake
    build = service._build_issue_defaults
    calls = []

    def flaky_build(s_issue, volume):
        calls.append(s_issue.id)
        if len(calls) == 2:
            raise RuntimeError("database hiccup")
        return build(s_issue, volume)

    monkeypatch.setattr(service, "_build_issue_defaults", flaky_build)

    summary = service.prime_issues_for_date_range(date(2026, 11, 30), date(2026, 12, 6))

    assert summary["complete"] is False
    assert summary["next_page"] == 2  # resume at the issue that failed
    assert ComicVineIssue.objects.filter(cv_id=9001).exists()


def _service_with(fake_issues=(), fake_volumes=()):
    service = ComicVineService()
    service.cv = FakeComicvine(list(fake_issues), list(fake_volumes), service)
    return service


def _marvel():
    return ComicVinePublisher.objects.get_or_create(cv_id=31, name="Marvel")[0]


def _cached_volume(cv_id, count=3, expires_in=timedelta(days=1)):
    return ComicVineVolume.objects.create(
        cv_id=cv_id,
        name=f"Series {cv_id}",
        count_of_issues=count,
        publisher=_marvel(),
        cache_expires=timezone.now() + expires_in,
    )


def test_prime_week_serves_a_fresh_week_without_requests(settings):
    settings.COMICVINE_API_KEY = ""
    service = _service_with([_issue_payload(9001, 2001)], [_volume_payload(2001)])

    first = service.prime_week(date(2026, 11, 30))
    second = service.prime_week(date(2026, 11, 30))

    assert first["complete"] and second["complete"]
    # One issues page plus one series batch, then nothing on the repeat.
    assert service.requests_made == 2


def test_prime_week_freezes_old_weeks_and_refreshes_recent_ones(settings):
    settings.COMICVINE_API_KEY = ""
    service = _service_with()
    today = timezone.now().date()
    old = today - timedelta(weeks=10)
    recent = today - timedelta(days=today.weekday())

    assert service.week_expiry(old) > timezone.now() + timedelta(days=300)
    assert service.week_expiry(recent) < timezone.now() + timedelta(days=2)


def test_prime_week_failure_is_retried_not_saved_as_empty(settings, monkeypatch):
    settings.COMICVINE_API_KEY = ""
    service = _service_with()

    def down(*args, **kwargs):
        raise RuntimeError("ComicVine is down")

    monkeypatch.setattr(service.cv, "list_issues", down)

    info = service.prime_week(date(2026, 11, 30))

    from weeklypulls.apps.comicvine.models import ComicVineWeek

    week = ComicVineWeek.objects.get(week_start=date(2026, 11, 30))
    assert info["complete"] is False
    assert week.priming_complete is False
    assert week.api_fetch_failed is True
    assert week.cache_expires < timezone.now() + timedelta(minutes=10)


def test_refresh_volumes_batches_and_updates_existing(settings):
    settings.COMICVINE_API_KEY = ""
    _cached_volume(2001, count=3)
    service = _service_with(
        fake_volumes=[_volume_payload(2001, count=9), _volume_payload(2002)]
    )

    refreshed = service.refresh_volumes([2001, 2002, 2003])

    assert sorted(refreshed) == [2001, 2002]
    assert service.requests_made == 1
    assert ComicVineVolume.objects.get(cv_id=2001).count_of_issues == 9


def test_volume_details_are_saved_from_payloads_we_already_get(settings):
    settings.COMICVINE_API_KEY = ""
    payload = _volume_payload(2001) | {
        "deck": "Collects issues #1-5.",
        "first_issue": _entry(7001, "Volume 1: Beginnings") | {"issue_number": "1"},
        "last_issue": _entry(7003, "Volume 3") | {"issue_number": "3"},
    }
    service = _service_with(fake_volumes=[payload])

    service.refresh_volumes([2001])

    volume = ComicVineVolume.objects.get(cv_id=2001)
    assert volume.summary == "Collects issues #1-5."
    assert volume.first_issue_name == "Volume 1: Beginnings"
    assert (volume.last_issue_number, volume.last_issue_name) == ("3", "Volume 3")
    assert volume.image_small_url == IMAGE["small_url"]
    assert volume.image_medium_url == IMAGE["medium_url"]
    assert volume.site_url == URL
    assert volume.details_fetched_at is not None


def test_backfill_issues_fetches_many_series_per_request(settings):
    settings.COMICVINE_API_KEY = ""
    volumes = [_cached_volume(2001, count=2), _cached_volume(2002, count=1)]
    service = _service_with(
        [
            _issue_payload(9001, 2001, "2020-01-01"),
            _issue_payload(9002, 2001, "2020-02-01"),
            _issue_payload(9003, 2002, "2020-01-01"),
            _issue_payload(9004, 2003, "2020-01-01"),  # not requested
        ]
    )

    saved = service.backfill_issues(volumes, max_requests=10)

    assert saved == 3
    assert service.requests_made == 1
    assert service.cv.issue_requests[0]["filter"] == "volume:2001|2002"
    assert ComicVineVolume.objects.filter(issues_fetched_at__isnull=False).count() == 2


def test_backfill_issues_respects_the_request_budget(settings, monkeypatch):
    settings.COMICVINE_API_KEY = ""
    monkeypatch.setattr(ComicVineService, "BACKFILL_GROUP_ISSUES", 2)
    volumes = [_cached_volume(2001, count=2), _cached_volume(2002, count=2)]
    service = _service_with([_issue_payload(9001, 2001), _issue_payload(9002, 2002)])

    service.backfill_issues(volumes, max_requests=1)

    assert service.requests_made == 1
    assert ComicVineIssue.objects.filter(cv_id=9002).exists() is False
