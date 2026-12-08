"""Checks that ComicVineService still maps Simyan's schemas onto our models."""

from datetime import date, timedelta

from django.utils import timezone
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
    """Stands in for simyan's client and records the requests made."""

    def __init__(self, issues, volumes):
        self.issues = issues
        self.volumes = {v["id"]: v for v in volumes}
        self.volume_requests = []

    def list_issues(self, params, max_results):
        return [BasicIssue.model_validate(i) for i in self.issues]

    def list_volumes(self, params, max_results):
        self.volume_requests.append(params)
        ids = [int(v) for v in params["filter"].removeprefix("id:").split("|")]
        return [
            BasicVolume.model_validate(self.volumes[i])
            for i in ids
            if i in self.volumes
        ]

    def get_volume(self, volume_id):
        raise AssertionError("weekly prime should not look up volumes one at a time")


def _issue_payload(issue_id, volume_id):
    return {
        **_entry(issue_id, f"Issue {issue_id}"),
        "issue_number": "1",
        "store_date": "2026-12-02",
        "date_added": "2026-11-01 12:00:00",
        "date_last_updated": "2026-11-02 12:00:00",
        "image": IMAGE,
        "volume": _entry(volume_id, f"Series {volume_id}"),
    }


def _volume_payload(volume_id, publisher=(31, "Marvel")):
    return {
        **_entry(volume_id, f"Series {volume_id}"),
        "date_added": "2026-01-01 00:00:00",
        "date_last_updated": "2026-01-02 00:00:00",
        "image": IMAGE,
        "count_of_issues": 3,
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
