"""The nightly ComicVine job, run against a fake ComicVine client."""

from datetime import timedelta
from io import StringIO

from django.contrib.auth.models import User
from django.core.management import call_command
from django.utils import timezone

from weeklypulls.apps.comicvine.models import ComicVineIssue, ComicVineVolume
from weeklypulls.apps.comicvine.services import ComicVineService
from weeklypulls.apps.comicvine.tests import (
    FakeComicvine,
    _issue_payload,
    _volume_payload,
)
from weeklypulls.apps.pull_lists.models import PullList
from weeklypulls.apps.pulls import models as pull_models
from weeklypulls.apps.pulls.management.commands import primecache


def _run(monkeypatch, settings, issues, volumes, args=()):
    settings.COMICVINE_API_KEY = ""
    service = ComicVineService()
    service.cv = FakeComicvine(issues, volumes, service)
    monkeypatch.setattr(primecache, "ComicVineService", lambda: service)
    out = StringIO()
    call_command("primecache", *args, stdout=out)
    return service, out.getvalue()


def _pull(series_id):
    user = User.objects.create_user("reader", password="x")
    pull_list = PullList.objects.create(title="Mine", owner=user)
    pull_models.Pull.objects.create(
        owner=user, pull_list=pull_list, series_id=series_id, read=[]
    )


def test_nightly_fills_in_a_new_pulled_series(monkeypatch, settings):
    _pull(2001)
    this_week = timezone.now().date().isoformat()
    service, out = _run(
        monkeypatch,
        settings,
        issues=[
            _issue_payload(9001, 2001, this_week),
            _issue_payload(9002, 2001, "2020-01-01"),
            _issue_payload(9003, 2002, this_week),
        ],
        volumes=[_volume_payload(2001, count=2), _volume_payload(2002)],
    )

    assert ComicVineVolume.objects.get(cv_id=2001).issues_fetched_at is not None
    assert set(ComicVineIssue.objects.values_list("cv_id", flat=True)) == {
        9001,
        9002,
        9003,
    }
    # 4 weeks (1 issues page each, plus 1 series batch for the week with
    # new series) + 1 series refresh + 1 backfill. Nothing per series.
    assert service.requests_made <= 8
    assert f"Done: {service.requests_made} ComicVine requests" in out


def test_nightly_stops_at_the_request_limit(monkeypatch, settings):
    _pull(2001)
    service, _ = _run(
        monkeypatch,
        settings,
        issues=[_issue_payload(9002, 2001, "2020-01-01")],
        volumes=[_volume_payload(2001, count=1)],
        args=("--limit", "2"),
    )

    assert service.requests_made <= 2


def test_nightly_skips_series_already_complete(monkeypatch, settings):
    _pull(2001)
    volume = ComicVineVolume.objects.create(
        cv_id=2001,
        name="Series 2001",
        count_of_issues=1,
        publisher=ComicVineVolume._meta.get_field(
            "publisher"
        ).related_model.objects.create(cv_id=31, name="Marvel"),
        cache_expires=timezone.now() + timedelta(days=1),
    )
    ComicVineIssue.objects.create(
        cv_id=9002,
        volume=volume,
        cache_expires=timezone.now() + timedelta(days=1),
    )
    service, _ = _run(monkeypatch, settings, issues=[], volumes=[])

    # Only the four week checks; no series refresh, no backfill.
    assert service.cv.volume_requests == []
    assert all("volume:" not in r.get("filter", "") for r in service.cv.issue_requests)
