"""Contract tests for the synthetic owner preview, never fetched or persisted."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from deepnull import storage
from deepnull.api import fixture_news_port as fixture
from deepnull.api.cursor import CursorCodec
from deepnull.api.main import app_from_env, create_app
from deepnull.api.news_read import NewsLinkPolicy
from deepnull.clock import utc_iso
from deepnull.news.rules import ENCODER_VERSION

_READ = "unit-test-reader-do-not-deploy-token"
_HEADERS = {"Authorization": f"Bearer {_READ}"}
_PATH = "/v1/news"
_CUTOFF = datetime(2026, 12, 9, tzinfo=UTC)
_WINDOW = {"from": "2025-01-02T00:00:00Z", "to": "2025-01-04T00:00:00Z"}
_EXPECTED = (
    ("fa", "GOLD_MARKET", "2025-01-03T12:00:00Z", "fixture:synthetic-news-fa"),
    ("en", "FED_POLICY", "2025-01-02T14:00:00Z", "fixture:synthetic-news-en"),
    ("fa", "IRAN_FX", "2025-01-02T09:00:00Z", "fixture:synthetic-news-fa"),
)


def _client(*, fixture_mode: bool = True, ready: bool = True) -> TestClient:
    return TestClient(
        create_app(
            read_token=_READ,
            ready=lambda: ready,
            clock=lambda: _CUTOFF,
            cursor_codec=CursorCodec(key=bytes(range(32))),
            fixture_mode=fixture_mode,
            fixture_reader=tuple if fixture_mode else None,
            news_reader=fixture.fixture_news_port() if fixture_mode else None,
            fixture_news_metadata_sources=fixture.FIXTURE_NEWS_SOURCES
            if fixture_mode
            else frozenset(),
        )
    )


def test_private_fixed_cards_are_bilingual_dated_and_only_the_fixture_metadata():
    with _client() as client:
        assert client.get(_PATH, params=_WINDOW).status_code == 401
        assert (
            client.get(
                _PATH, params=_WINDOW, headers={"Authorization": "Bearer " + "x" * 32}
            ).status_code
            == 401
        )
        current = client.get(_PATH, headers=_HEADERS)
        assert current.status_code == 200 and current.json()["items"] == []
        assert current.json()["status"] == "NO_PERMITTED_ARTICLES"
        historical = client.get(_PATH, params=_WINDOW, headers=_HEADERS)
        repeat = client.get(_PATH, params=_WINDOW, headers=_HEADERS)
        assert historical.content == repeat.content
    assert historical.status_code == 200 and historical.headers["cache-control"] == "no-store"
    output = historical.json()
    assert output["data_mode"] == "FIXTURE" and output["mode"] == "COLLECT_ONLY"
    assert output["status"] == "AVAILABLE" and output["next_cursor"] is None
    assert len({c["article_id"] for c in output["items"]}) == 3
    for card, (language, category, available, source) in zip(
        output["items"], _EXPECTED, strict=True
    ):
        assert card["title"].startswith("[آزمایشی]" if language == "fa" else "[SYNTHETIC]")
        assert (card["language"], card["source_id"], card["available_at"]) == (
            language,
            source,
            available,
        )
        t = datetime.fromisoformat(available)
        assert card["published_at"] == utc_iso(t - timedelta(minutes=3))
        assert card["first_seen_at"] == utc_iso(t - timedelta(minutes=1))
        assert card["annotation"]["available_at"] == utc_iso(t + timedelta(minutes=2))
        assert card["annotation"]["category"] == category
        assert card["annotation"]["encoder_version"] == ENCODER_VERSION.replace(":", ".")
        assert card["annotation"]["relevance"] == "RELEVANT"
        assert card["original_url"] is None and card["link_status"] == "UNSUPPORTED_LINK_POLICY"
        assert card["cluster_id"] is None and card["cluster_available_at"] is None
        assert (
            not {"body", "publisher_group", "content_sha256", "forecast", "probabilities"}
            & card.keys()
        )
        assert "https://" not in card["title"]
    assert output["items"][0]["annotation"]["report_status"] == "OPINION"
    assert output["items"][1]["annotation"]["report_status"] == "UNCLEAR"


def test_annotation_at_cutoff_and_exact_filtered_window():
    with _client() as client:
        q = {"from": "2025-01-02T09:00:00Z", "to": "2025-01-02T09:01:00Z"}
        early = client.get(_PATH, params=q, headers=_HEADERS)
        assert early.status_code == 200
        [pending] = early.json()["items"]
        assert pending["annotation_status"] == "PENDING" and pending["annotation"] is None
        early_filtered = client.get(_PATH, params={**q, "category": "IRAN_FX"}, headers=_HEADERS)
        assert early_filtered.status_code == 200 and early_filtered.json()["items"] == []
        visible = client.get(
            _PATH,
            params={**q, "to": "2025-01-02T09:02:00Z", "category": "IRAN_FX", "language": "fa"},
            headers=_HEADERS,
        )
        assert (
            visible.status_code == 200
            and visible.json()["items"][0]["annotation_status"] == "AVAILABLE"
        )
        excluded = client.get(
            _PATH, params={**_WINDOW, "category": "IRAN_FX", "language": "en"}, headers=_HEADERS
        )
        assert excluded.status_code == 200 and excluded.json()["items"] == []
        exact_end = client.get(
            _PATH, params={**_WINDOW, "to": "2025-01-02T09:00:00Z"}, headers=_HEADERS
        )
        assert exact_end.status_code == 200 and exact_end.json()["items"] == []


def test_fixture_cursors_scope_advance_and_cannot_cross_authentic():
    params = {**_WINDOW, "limit": "1"}
    with _client() as client, _client(fixture_mode=False) as authentic:
        current = client.get(_PATH, params=params, headers=_HEADERS).json()
        seen = [current["items"][0]["article_id"]]
        first = current["next_cursor"]
        assert first
        for _ in range(2):
            current = client.get(
                _PATH, params={**params, "cursor": current["next_cursor"]}, headers=_HEADERS
            ).json()
            seen.append(current["items"][0]["article_id"])
        assert len(set(seen)) == 3 and current["next_cursor"] is None
        for c, more in ((client, {"language": "en"}), (authentic, {})):
            r = c.get(_PATH, params={**params, "cursor": first, **more}, headers=_HEADERS)
            assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_CURSOR"
        r = authentic.get(_PATH, params=_WINDOW, headers=_HEADERS)
        assert r.status_code == 200 and r.json()["items"] == []


def test_metadata_only_policy_has_no_url_rights_and_preserves_authentic_cursor_digest():
    hosts = {"qa-publisher": frozenset({"news.example.org", "wire.example.org"})}
    baseline = NewsLinkPolicy(hosts)
    expected = sha256(b"qa-publisher=news.example.org,wire.example.org").hexdigest()
    assert baseline.digest == expected
    assert NewsLinkPolicy(hosts, metadata_only_fixture=frozenset()).digest == expected
    assert NewsLinkPolicy().digest == sha256(b"").hexdigest()
    policy = NewsLinkPolicy(hosts, metadata_only_fixture=fixture.FIXTURE_NEWS_SOURCES)
    assert policy.digest != baseline.digest
    for source in fixture.FIXTURE_NEWS_SOURCES:
        assert policy.is_admitted(source)
        with pytest.raises(ValueError, match="Unsafe"):
            policy.check_link(source, "https://news.example.org/fictional")
    for invalid in (
        frozenset({"qa-publisher"}),
        frozenset({"fixture:"}),
        frozenset({"fixture:THIS"}),
        frozenset(f"fixture:synthetic-{i}" for i in range(9)),
    ):
        with pytest.raises(ValueError, match="fixture-only"):
            NewsLinkPolicy(hosts, metadata_only_fixture=invalid)
    with pytest.raises(ValueError, match="fixture-only"):
        NewsLinkPolicy(
            {"fixture:synthetic-news-fa": hosts["qa-publisher"]},
            metadata_only_fixture=fixture.FIXTURE_NEWS_SOURCES,
        )
    with pytest.raises(ValueError, match="authentic mode"):
        create_app(ready=lambda: True, fixture_news_metadata_sources=fixture.FIXTURE_NEWS_SOURCES)


@pytest.mark.parametrize(
    ("fixture_mode", "ready", "expected"), [(False, True, 0), (True, True, 3), (True, False, 0)]
)
def test_uvicorn_factory_enrolls_no_fixture_reader_in_authentic_and_retains_attestation(
    monkeypatch: pytest.MonkeyPatch, fixture_mode: bool, ready: bool, expected: int
):
    for key in ("DEEPNULL_SOURCE_REGISTRY", "DEEPNULL_CURSOR_KEY", "DEEPNULL_OPS_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DEEPNULL_PROFILE", "test")
    monkeypatch.setenv("DEEPNULL_MODE", "COLLECT_ONLY")
    monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", str(fixture_mode).lower())
    monkeypatch.setenv("DEEPNULL_READ_TOKEN", _READ)
    monkeypatch.setenv("DEEPNULL_DATABASE_URL", "postgresql://not-used.invalid/disposable")
    monkeypatch.setenv("DEEPNULL_API_REQUESTS_PER_MINUTE", "10")
    for key in (
        "DEEPNULL_FIXTURE_EVALUATION_REPORT",
        "DEEPNULL_FIXTURE_EVALUATION_SHA256",
        "DEEPNULL_FIXTURE_EVALUATION_COMPLETED_AT",
    ):
        monkeypatch.delenv(key, raising=False)
    events = []

    class StubEngine:
        def dispose(self):
            events.append("disposed")

    engine = StubEngine()
    monkeypatch.setattr(storage, "make_engine", lambda _: engine)

    def attest(candidate, *, fixture_mode: bool):
        assert candidate is engine
        events.append(fixture_mode)
        return ready

    monkeypatch.setattr(storage, "is_api_ready", attest)
    with (
        patch.object(fixture, "fixture_news_port", wraps=fixture.fixture_news_port) as factory,
        TestClient(app_from_env()) as client,
    ):
        assert client.get(_PATH, params=_WINDOW).status_code == 401 and not events
        result = client.get(_PATH, params=_WINDOW, headers=_HEADERS)
        assert factory.call_count == int(fixture_mode)
        assert result.status_code == (200 if ready else 503)
        assert len(result.json().get("items", ())) == expected
    assert events == [fixture_mode, "disposed"]


def test_existing_openapi_file_matches_fixture_and_authentic_read_shapes():
    import json

    tree = json.loads(Path("src/deepnull/api/openapi.v1.json").read_text())
    for fixture_mode in (True, False):
        with _client(fixture_mode=fixture_mode) as client:
            response = client.get("/openapi.json", headers=_HEADERS)
            assert response.status_code == 200 and response.json() == tree
