"""Synthetic operator evidence exports through the API on disposable PostgreSQL."""

import csv
import io
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import Connection, Engine, make_url, text

from deepnull.api.evidence_csv import ExportQuery, ExportRefused, export_from_port
from deepnull.api.fixture_export_port import FIXTURE_EXPORT_POLICY_SHA256, fixture_export_port
from deepnull.api.fixture_forecast_port import FixtureForecastReader
from deepnull.api.forecast_history import ArchiveRead, ForecastReadRecord
from deepnull.api.main import create_app
from deepnull.clock import utc_iso
from deepnull.storage import make_engine, read_fixture_latest
from deepnull.storage.fixture_archive import FixtureArchiveDemo, seed_fixture_archive
from deepnull.storage.forecast_ledger import (
    FixtureOutcomeReason,
    append_fixture_outcome,
    claim_fixture_slot,
    finalize_fixture_no_signal,
    read_fixture_forecast_ledger,
    schedule_fixture_slot,
)

pytestmark = pytest.mark.integration
_ROOT = Path(__file__).resolve().parents[2]
_EXPORT = "/v1/exports/forecasts.csv"
_FROM = datetime(2000, 1, 1, tzinfo=UTC)
_TO = _FROM + timedelta(hours=6)
_QUERY = {"from": utc_iso(_FROM), "to": utc_iso(_TO)}
_OPS_TOKEN = "fixture-export-only-synthetic-ops-token"
_READ_TOKEN = "fixture-export-only-synthetic-read-token"
_OPS = {"Authorization": f"Bearer {_OPS_TOKEN}"}
_READ = {"Authorization": f"Bearer {_READ_TOKEN}"}


def _migrate(connection: Connection) -> None:
    config = Config(str(_ROOT / "alembic.ini"))
    config.attributes["connection"] = connection
    command.upgrade(config, "head")


@pytest.fixture(scope="module")
def databases() -> Iterator[tuple[Engine, Engine, Engine]]:
    names = (
        "DEEPNULL_TEST_DATABASE_URL",
        "DEEPNULL_TEST_WORKER_DATABASE_URL",
        "DEEPNULL_TEST_API_DATABASE_URL",
    )
    configured = [os.getenv(name) for name in names]
    if not all(configured):
        pytest.skip("Set dedicated fixture migrator, worker and API database URLs")
    admin_url, worker_url, api_url = [make_url(url) for url in configured if url is not None]
    if (
        not re.fullmatch(r"deepnull_test(?:_[a-z0-9_]+)?", admin_url.database or "")
        or any(
            url.database != admin_url.database
            or url.host not in ("db", "127.0.0.1", "::1", "localhost")
            for url in (admin_url, worker_url, api_url)
        )
        or [u.username for u in (admin_url, worker_url, api_url)]
        != ["deepnull_migrate", "deepnull_worker", "deepnull_api"]
    ):
        pytest.fail("Use only a disposable fixture database with three dedicated logins")
    admin, worker, api = (make_engine(url) for url in (admin_url, worker_url, api_url))
    try:
        with admin.begin() as conn:
            assert conn.execute(
                text("SELECT current_database()=:db AND current_user='deepnull_migrate'"),
                {"db": admin_url.database},
            ).scalar_one()
            _migrate(conn)
            assert conn.execute(text("SELECT public.dn_fixture_db()")).scalar_one()
        yield admin, worker, api
    finally:
        for engine in (admin, worker, api):
            engine.dispose()


@pytest.fixture(scope="module")
def demo(databases: tuple[Engine, Engine, Engine]) -> FixtureArchiveDemo:
    return seed_fixture_archive(databases[0])


@contextmanager
def _client(
    engine: Engine, *, fixture_mode: bool = True, cutoff: datetime | None = None
) -> Iterator[TestClient]:
    with TestClient(
        create_app(
            ready=lambda: True,  # Exercise the port's own physical and SQL role checks.
            fixture_mode=fixture_mode,
            fixture_reader=(lambda: read_fixture_latest(engine)) if fixture_mode else None,
            export_reader=fixture_export_port(engine),
            read_token=_READ_TOKEN,
            ops_token=_OPS_TOKEN,
            clock=(lambda: cutoff) if cutoff is not None else (lambda: datetime.now(UTC)),
        )
    ) as client:
        yield client


def _csv(response: Response) -> list[dict[str, str]]:
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-disposition"] == (
        'attachment; filename="deepnull-forecast-evidence.csv"'
    )
    return list(csv.DictReader(io.StringIO(response.text, newline="")))


def test_operator_exports_exact_stored_fixture_summaries_only(
    databases: tuple[Engine, Engine, Engine], demo: FixtureArchiveDemo
) -> None:
    _admin, _worker, api = databases
    prior = read_fixture_forecast_ledger(api, start_at=_FROM, end_at=_TO, finalized_only=True)
    direct = export_from_port(
        fixture_export_port(api),
        ExportQuery.model_validate(_QUERY),
        data_mode="FIXTURE",
        cutoff=datetime.now(UTC),
    )
    with _client(api) as client:
        assert client.get(_EXPORT, params=_QUERY).status_code == 401
        denied = client.get(_EXPORT, params=_QUERY, headers=_READ)
        assert denied.status_code == 403 and denied.headers["content-type"].startswith(
            "application/json"
        )
        exported = client.get(_EXPORT, params=_QUERY, headers=_OPS)
        assert exported.status_code == 200 and exported.content == direct
        assert client.get(_EXPORT, params=_QUERY, headers=_OPS).content == exported.content
    rows = _csv(exported)
    assert [row["forecast_id"] for row in rows] == [
        x["forecast_id"] for x in reversed(demo["items"])
    ]
    assert [row["as_of_utc"] for row in rows] == [x["as_of"] for x in reversed(demo["items"])]
    assert [row["outcome_state"] for row in rows] == ["RESOLVED", "UNRESOLVED", "PENDING"]
    assert [row["outcome_revision"] for row in rows] == ["1", "1", ""]
    for row in rows:
        assert row["data_mode"] == row["cohort"] == "FIXTURE"
        assert row["status"] == "NO_SIGNAL" and row["direction"] == ""
        assert row["asset_id"] == "GOLD_18K_IRR_PER_GRAM" and row["price_unit"] == "IRR_PER_GRAM"
        assert row["policy_version"] == "fixture-ledger-v1"
        assert row["source_rights_sha256"] == FIXTURE_EXPORT_POLICY_SHA256
        assert row["reason_codes"] == "NO_APPROVED_MODEL"
        assert row["issued_at_utc"].endswith("Z")
        assert (
            not {
                "raw_value",
                "raw_payload",
                "raw_unit",
                "target_quote_id",
                "source_id",
                "session_id",
            }
            & row.keys()
        )
    resolved, unresolved, pending = rows
    assert resolved["reference_price_irr"] == "100000.1250000000"
    assert resolved["actual_target_price_irr"] == "100405.5000000000"
    assert resolved["actual_direction"] == "UP"
    assert unresolved["outcome_resolved_at_utc"].endswith("Z")
    assert pending["outcome_resolved_at_utc"] == ""
    for incomplete in (unresolved, pending):
        assert incomplete["actual_target_price_irr"] == incomplete["actual_direction"] == ""
    assert (
        read_fixture_forecast_ledger(api, start_at=_FROM, end_at=_TO, finalized_only=True) == prior
    )


def test_json_attachment_uses_the_same_real_operator_projection_and_rights(
    databases: tuple[Engine, Engine, Engine], demo: FixtureArchiveDemo
) -> None:
    _admin, _worker, api = databases
    before = read_fixture_forecast_ledger(api, start_at=_FROM, end_at=_TO, finalized_only=True)
    cutoff = datetime.now(UTC)
    endpoint = "/v1/exports/forecasts.json"
    with _client(api, cutoff=cutoff) as client:
        assert client.get(endpoint, params=_QUERY).status_code == 401
        assert client.get(endpoint, params=_QUERY, headers=_READ).status_code == 403
        response = client.get(endpoint, params=_QUERY, headers=_OPS)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert response.headers["content-type"].startswith("application/json")
        assert response.headers["content-disposition"] == (
            'attachment; filename="deepnull-forecast-evidence.json"'
        )
        assert client.get(endpoint, params=_QUERY, headers=_OPS).content == response.content
        csv_rows = _csv(client.get(_EXPORT, params=_QUERY, headers=_OPS))
        denied = client.get(endpoint, params=_QUERY | {"limit": 1}, headers=_OPS)
        assert denied.status_code == 403 and "content-disposition" not in denied.headers
    report = response.json()
    assert set(report) == {"schema_version", "server_time", "data_mode", "items"}
    assert report["schema_version"] == 1 and report["data_mode"] == "FIXTURE"
    assert datetime.fromisoformat(report["server_time"]) == cutoff
    items = report["items"]
    assert (
        [item["forecast"]["forecast_id"] for item in items]
        == [row["forecast_id"] for row in csv_rows]
        == [row["forecast_id"] for row in reversed(demo["items"])]
    )
    assert [item["outcome_state"] for item in items] == ["RESOLVED", "UNRESOLVED", "PENDING"]
    resolved, unresolved, pending = items
    assert resolved["forecast"]["reference_price_irr"] == "100000.1250000000"
    assert resolved["outcome"]["actual_target_price_irr"] == "100405.5000000000"
    assert unresolved["outcome"]["actual_target_price_irr"] is None
    assert pending["outcome"] is None
    for item in items:
        assert set(item) == {
            "cohort",
            "forecast",
            "outcome_state",
            "outcome",
            "source_rights_sha256",
        }
        assert item["cohort"] == "FIXTURE"
        assert item["source_rights_sha256"] == FIXTURE_EXPORT_POLICY_SHA256
        assert item["forecast"]["direction"] is None
        assert item["forecast"]["status"] == "NO_SIGNAL"
        assert item["forecast"]["reason_codes"] == ["NO_APPROVED_MODEL"]
        assert not {"source_id", "probabilities", "evidence_refs", "raw_payload"} & set(
            item["forecast"]
        )
    assert (
        read_fixture_forecast_ledger(api, start_at=_FROM, end_at=_TO, finalized_only=True) == before
    )


def test_half_open_filters_cutoff_and_caller_cap(
    databases: tuple[Engine, Engine, Engine], demo: FixtureArchiveDemo
) -> None:
    _admin, _worker, api = databases
    with _client(api) as client:
        matched = client.get(
            _EXPORT,
            params={
                "from": demo["items"][1]["as_of"],
                "to": demo["items"][2]["as_of"],
                "status": "NO_SIGNAL",
                "limit": 1,
            },
            headers=_OPS,
        )
        assert [row["forecast_id"] for row in _csv(matched)] == [demo["items"][1]["forecast_id"]]
        for option in ({"model": "fixture-ledger-v1"}, {"status": "SIGNAL"}):
            assert _csv(client.get(_EXPORT, params=_QUERY | option, headers=_OPS)) == []
        assert client.get(_EXPORT, params=_QUERY | {"limit": "2"}, headers=_OPS).status_code == 403
        assert (
            client.get(_EXPORT, params=_QUERY | {"limit": "10001"}, headers=_OPS).status_code == 422
        )
        assert (
            client.get(
                _EXPORT, params=_QUERY | {"from": "2000-01-01T03:30:00+03:30"}, headers=_OPS
            ).status_code
            == 422
        )
        for stop in (
            _FROM,
            _FROM + timedelta(days=90, microseconds=1),
            datetime(2999, 1, 1, tzinfo=UTC),
        ):
            assert (
                client.get(_EXPORT, params=_QUERY | {"to": utc_iso(stop)}, headers=_OPS).status_code
                == 400
            )
        exact = {"from": _QUERY["from"], "to": utc_iso(_FROM + timedelta(days=90))}
        assert len(_csv(client.get(_EXPORT, params=exact, headers=_OPS))) == 3
    with _client(api, cutoff=_TO) as client:
        response = client.get(_EXPORT, params=_QUERY, headers=_OPS)
        assert response.status_code == 403 and response.headers["content-type"].startswith(
            "application/json"
        )


def test_wrong_application_cohort_and_sql_roles_fail_closed(
    databases: tuple[Engine, Engine, Engine], demo: FixtureArchiveDemo
) -> None:
    admin, worker, api = databases
    with _client(api, fixture_mode=False) as client:
        assert client.get(_EXPORT, params=_QUERY, headers=_OPS).status_code == 403
    for wrong_db_role in (admin, worker):
        with _client(wrong_db_role) as client:
            denied = client.get(_EXPORT, params=_QUERY, headers=_OPS)
            assert denied.status_code == 503
            assert all(x["forecast_id"] not in denied.text for x in demo["items"])
            assert FIXTURE_EXPORT_POLICY_SHA256 not in denied.text


def test_wrong_projected_cohort_is_refused_even_beneath_authorized_http_scope(
    databases: tuple[Engine, Engine, Engine],
    demo: FixtureArchiveDemo,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = FixtureForecastReader.list_forecasts

    def corrupt_one_label(
        reader: FixtureForecastReader, request: ArchiveRead
    ) -> tuple[ForecastReadRecord, ...]:
        rows = original(reader, request)
        assert len(rows) == 3
        # Inject a boundary contract fault after a real read, not a purported
        # way to insert a non-fixture row into the synthetic ledger.
        first, *rest = rows
        return (first.model_copy(update={"cohort": "SHADOW"}), *rest)

    monkeypatch.setattr(FixtureForecastReader, "list_forecasts", corrupt_one_label)
    with _client(databases[2]) as client:
        refused = client.get(_EXPORT, params=_QUERY, headers=_OPS)
        assert refused.status_code == 403 and FIXTURE_EXPORT_POLICY_SHA256 not in refused.text
        assert all(item["forecast_id"] not in refused.text for item in demo["items"])


def test_physical_authentic_shape_cannot_be_mislabeled_as_fixture(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    raw = os.getenv("DEEPNULL_TEST_AUTH_MIGRATE_DATABASE_URL")
    if not raw:
        pytest.skip("Set the isolated authentic-shaped migrator DSN for this mode denial")
    auth_url = make_url(raw)
    if (
        not re.fullmatch(r"deepnull_collectcheck_[a-z0-9_]+", auth_url.database or "")
        or auth_url.host not in ("db", "127.0.0.1", "::1", "localhost")
        or auth_url.username != "deepnull_migrate"
    ):
        pytest.fail("Use only an isolated authentic-shaped disposable DB")
    api_url = databases[2].url
    if (api_url.host, api_url.port) != (auth_url.host, auth_url.port):
        pytest.fail("Use the same isolated server and dedicated API role for both databases")
    auth_admin, auth_api = (
        make_engine(url) for url in (auth_url, api_url.set(database=auth_url.database))
    )
    try:
        with auth_admin.begin() as conn:
            assert conn.execute(
                text("SELECT current_database()=:db"), {"db": auth_url.database}
            ).scalar_one()
            _migrate(conn)
        with auth_api.connect() as conn:
            assert conn.execute(
                text("SELECT current_user='deepnull_api' AND public.dn_fixture_db() IS FALSE")
            ).scalar_one()
        with _client(auth_api) as client:
            denied = client.get(_EXPORT, params=_QUERY, headers=_OPS)
            assert denied.status_code == 503 and FIXTURE_EXPORT_POLICY_SHA256 not in denied.text
    finally:
        auth_admin.dispose()
        auth_api.dispose()


def test_actual_latest_revision_is_bound_and_cannot_leak_across_cutoff(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, _worker, api = databases
    origin = datetime(1996, 6, 1, tzinfo=UTC)
    query = {"from": utc_iso(origin), "to": utc_iso(origin + timedelta(minutes=5))}
    with admin.begin() as conn:
        slot = schedule_fixture_slot(conn, origin, grid_minutes=5)
        fence = claim_fixture_slot(conn, slot, uuid4(), lease_seconds=60)
        assert fence is not None
        forecast = finalize_fixture_no_signal(conn, fence)
        append_fixture_outcome(
            conn, forecast, revision=1, reason=FixtureOutcomeReason.BASE_UNAVAILABLE
        )
    with admin.begin() as conn:
        cutoff: datetime = conn.execute(text("SELECT clock_timestamp()")).scalar_one()
        append_fixture_outcome(
            conn, forecast, revision=2, reason=FixtureOutcomeReason.SESSION_UNKNOWN
        )
    rows = tuple(
        fixture_export_port(api)(ExportQuery.model_validate(query), "FIXTURE", datetime.now(UTC))
    )
    assert len(rows) == 1 and rows[0].grant.forecast_id == forecast
    assert rows[0].grant.outcome_revision == 2 and rows[0].grant.authorized is True
    with _client(api) as client:
        assert _csv(client.get(_EXPORT, params=query, headers=_OPS))[0]["outcome_revision"] == "2"
    with _client(api, cutoff=cutoff) as client:
        assert client.get(_EXPORT, params=query, headers=_OPS).status_code == 403


def test_real_200_row_boundary_refuses_lookahead_instead_of_truncating(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, _worker, api = databases
    since = datetime(1996, 7, 1, tzinfo=UTC)
    step = timedelta(minutes=5)
    forecasts = []
    with admin.begin() as conn:
        for i in range(201):
            slot = schedule_fixture_slot(conn, since + i * step, grid_minutes=5)
            fence = claim_fixture_slot(conn, slot, uuid4(), lease_seconds=60)
            assert fence is not None
            forecasts.append(finalize_fixture_no_signal(conn, fence))
    base = {"from": utc_iso(since), "to": utc_iso(since + 200 * step)}
    too_many = base | {"to": utc_iso(since + 201 * step)}
    with _client(api) as client:
        accepted = _csv(client.get(_EXPORT, params=base, headers=_OPS))
        assert [r["forecast_id"] for r in accepted] == [str(x) for x in reversed(forecasts[:200])]
        for options in ({}, {"limit": "200"}, {"limit": "10000"}):
            denied = client.get(_EXPORT, params=too_many | options, headers=_OPS)
            assert denied.status_code == 403 and denied.headers["content-type"].startswith(
                "application/json"
            )
            assert str(forecasts[0]) not in denied.text
    with pytest.raises(ExportRefused, match="row bound"):
        tuple(
            fixture_export_port(api)(
                ExportQuery.model_validate(too_many), "FIXTURE", datetime.now(UTC)
            )
        )


def test_factory_enablement_requires_fixture_database_and_separate_operator(
    databases: tuple[Engine, Engine, Engine],
    demo: FixtureArchiveDemo,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from deepnull.api.main import app_from_env

    _admin, _worker, api = databases
    monkeypatch.setenv("DEEPNULL_PROFILE", "test")
    monkeypatch.setenv("DEEPNULL_MODE", "COLLECT_ONLY")
    monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", "true")
    monkeypatch.setenv("DEEPNULL_DATABASE_URL", api.url.render_as_string(hide_password=False))
    monkeypatch.setenv("DEEPNULL_READ_TOKEN", _READ_TOKEN)
    monkeypatch.setenv("DEEPNULL_OPS_TOKEN", _OPS_TOKEN)
    for key in (
        "DEEPNULL_SOURCE_REGISTRY",
        "DEEPNULL_CURSOR_KEY",
        "DEEPNULL_FIXTURE_EVALUATION_REPORT",
    ):
        monkeypatch.delenv(key, raising=False)

    with TestClient(app_from_env()) as client:
        assert client.get("/health/ready").status_code == 200
        assert client.get(_EXPORT, params=_QUERY, headers=_READ).status_code == 403
        rows = _csv(client.get(_EXPORT, params=_QUERY, headers=_OPS))
        assert set(row["forecast_id"] for row in rows) == {
            row["forecast_id"] for row in demo["items"]
        }
        assert all(row["data_mode"] == "FIXTURE" for row in rows)

    monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", "false")
    with TestClient(app_from_env()) as client:
        assert client.get(_EXPORT, params=_QUERY, headers=_OPS).status_code == 403
