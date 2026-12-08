"""The Postgres-backed ComicVine cache and rate gate, against a fake server."""

import json
import threading
import zlib
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from django.utils import timezone
from simyan.errors import ServiceError

from weeklypulls.apps.comicvine import http
from weeklypulls.apps.comicvine.models import ComicVineHTTPResponse, ComicVineRequest

KEY = "secret-api-key"


def _body(status_code=1, error="OK"):
    return {
        "status_code": status_code,
        "error": error,
        "number_of_total_results": 0,
        "number_of_page_results": 0,
        "limit": 100,
        "offset": 0,
        "results": [],
    }


@pytest.fixture
def server():
    """Fake ComicVine. `server.bodies` maps a path prefix to a response body;
    `server.hits` lists the paths actually requested."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state.hits.append(self.path)
            body = next(
                (
                    b
                    for prefix, b in state.bodies.items()
                    if self.path.startswith(prefix)
                ),
                _body(),
            )
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    class State:
        hits: list = []
        bodies: dict = {}

    state = State()
    state.hits, state.bodies = [], {}
    srv = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{srv.server_port}"
    yield state
    srv.shutdown()


@pytest.fixture(autouse=True)
def no_spacing_wait(monkeypatch):
    """Skip the 1s spacing sleep; tests that check it record the calls."""
    sleeps = []
    monkeypatch.setattr(http.time, "sleep", sleeps.append)
    return sleeps


def _client(server):
    return http.make_comicvine(KEY, timeout=5, base_url=server.url)


def test_responses_are_shared_between_clients_through_postgres(server):
    _client(server).list_volumes({"filter": "id:1|2"})
    # A second client stands in for another process (web vs. nightly job).
    _client(server).list_volumes({"filter": "id:1|2"})

    assert len(server.hits) == 1
    assert ComicVineHTTPResponse.objects.count() == 1


def test_cached_responses_never_contain_the_api_key(server):
    _client(server).list_volumes({"filter": "id:1"})

    row = ComicVineHTTPResponse.objects.get()
    assert KEY not in row.url
    assert KEY.encode() not in zlib.decompress(bytes(row.value))
    assert KEY in server.hits[0]  # but it was sent to ComicVine


def test_errors_reported_in_a_200_are_not_cached(server):
    server.bodies["/volumes/"] = _body(status_code=100, error="Invalid API Key")

    with pytest.raises(ServiceError):
        _client(server).list_volumes({"filter": "id:1"})

    assert ComicVineHTTPResponse.objects.count() == 0


def test_every_real_request_is_logged_by_resource(server):
    cv = _client(server)
    cv.list_volumes({"filter": "id:1"})
    cv.list_issues({"filter": "volume:1"})
    cv.list_issues({"filter": "volume:1"})  # cached: not charged

    assert sorted(ComicVineRequest.objects.values_list("resource", flat=True)) == [
        "issues",
        "volumes",
    ]


def test_used_up_resource_is_refused_without_a_request(server, caplog):
    now = timezone.now()
    ComicVineRequest.objects.bulk_create(
        ComicVineRequest(resource="issues", at=now - timedelta(minutes=30))
        for _ in range(http.HOURLY_LIMIT)
    )
    cv = _client(server)

    with pytest.raises(ServiceError):
        cv.list_issues({"filter": "volume:1"})
    assert "ComicVine budget for issues used up" in caplog.text
    cv.list_volumes({"filter": "id:1"})  # other resources keep their budget

    assert [h.split("?")[0] for h in server.hits] == ["/volumes/"]


def test_requests_older_than_an_hour_free_up_budget(server):
    ComicVineRequest.objects.bulk_create(
        ComicVineRequest(resource="issues", at=timezone.now() - timedelta(hours=2))
        for _ in range(http.HOURLY_LIMIT)
    )

    _client(server).list_issues({"filter": "volume:1"})

    assert len(server.hits) == 1


def test_requests_are_spaced_a_second_apart(server, no_spacing_wait):
    ComicVineRequest.objects.create(resource="volumes", at=timezone.now())

    _client(server).list_issues({"filter": "volume:1"})

    assert len(no_spacing_wait) == 1 and 0 < no_spacing_wait[0] <= 1


def test_stale_copy_is_served_when_the_budget_is_used_up(server):
    cv = _client(server)
    cv.list_issues({"filter": "volume:1"})
    ComicVineHTTPResponse.objects.update(expires=timezone.now() - timedelta(days=1))
    ComicVineRequest.objects.bulk_create(
        ComicVineRequest(resource="issues", at=timezone.now())
        for _ in range(http.HOURLY_LIMIT)
    )

    results = _client(server).list_issues({"filter": "volume:1"})

    assert results == []  # the stale (empty) page, not an error
    assert len(server.hits) == 1


def test_prune_keeps_recently_expired_responses(server):
    _client(server).list_volumes({"filter": "id:1"})
    _client(server).list_volumes({"filter": "id:2"})
    old, recent = ComicVineHTTPResponse.objects.order_by("created_at")
    ComicVineHTTPResponse.objects.filter(key=old.key).update(
        expires=timezone.now() - timedelta(days=40)
    )
    ComicVineHTTPResponse.objects.filter(key=recent.key).update(
        expires=timezone.now() - timedelta(days=1)
    )

    assert http.PostgresCache().prune(older_than=timedelta(days=30)) == 1
    assert list(ComicVineHTTPResponse.objects.values_list("key", flat=True)) == [
        recent.key
    ]


def test_resource_names_match_simyan_buckets():
    assert http.resource_name("https://x/api/issues/?a=1") == "issues"
    assert http.resource_name("https://x/api/volume/4050-1/") == "get_volume"
    assert http.resource_name("http://127.0.0.1:9/volumes/?a=1") == "volumes"
