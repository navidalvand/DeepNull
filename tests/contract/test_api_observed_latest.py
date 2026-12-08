"""Attestation-contract tests using synthetic, in-memory evidence only."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from deepnull.api import main
from deepnull.api.market import (
    AttestedLatestQuote,
    LatestMarketRead,
    LiveQuoteAdmission,
    LiveQuoteReceipt,
    project_observed,
)
from deepnull.domain.assets import Asset, Unit, canonical_unit
from deepnull.domain.observations import (
    AvailabilityBasis,
    DataOrigin,
    Observation,
    Quality,
    QuoteKind,
)

_NOW = datetime(2026, 12, 9, 10, tzinfo=UTC)
_READ = "synthetic-only-latest-market-test-token"
_HEADERS = {"Authorization": f"Bearer {_READ}"}
_PATH = "/v1/market/latest"
_GOLD = Asset.GOLD_18K_IRR_PER_GRAM
_FX = Asset.USD_IRR_FREE
_XAU = Asset.XAUUSD_USD_PER_TROY_OZ
_HASH = "b" * 64


def _evidence(
    asset: Asset = _GOLD,
    *,
    event: datetime = _NOW - timedelta(seconds=12),
    raw: str = "101.0100000001",
    unit: Unit | None = None,
    kind: QuoteKind = QuoteKind.QUOTE,
) -> AttestedLatestQuote:
    raw_unit = unit if unit is not None else canonical_unit(asset)
    source = f"synthetic-{list(Asset).index(asset)}"
    receipt_time = event + timedelta(milliseconds=10)
    event_key = f"test-only-{asset.value}"
    row = Observation(
        asset=asset,
        source_id=source,
        event_key=event_key,
        revision=3,
        event_at=event,
        ingested_at=receipt_time,
        available_at=receipt_time + timedelta(milliseconds=10),
        basis=AvailabilityBasis.LIVE_OBSERVED,
        raw_value=Decimal(raw),
        raw_unit=raw_unit,
        payload_hash=_HASH,
        quality=Quality.VALID,
        kind=kind,
        origin=DataOrigin.OBSERVED,
    )
    return AttestedLatestQuote(
        observation=row,
        receipt=LiveQuoteReceipt(
            capture_id=UUID(int=12),
            capture_mode="ACTUAL_LIVE_QUOTE",
            source_id=source,
            asset=asset,
            event_key=event_key,
            revision=row.revision,
            received_at=receipt_time,
            payload_sha256=_HASH,
        ),
        admission=LiveQuoteAdmission(
            source_id=source,
            asset=asset,
            raw_unit=raw_unit,
            quote_kind=kind,
            rights="APPROVED_INTERNAL",
            capture_mode="ACTUAL_LIVE_QUOTE",
            registry_version="qa-v1",
            known_at=_NOW - timedelta(days=2),
            valid_from=_NOW - timedelta(days=1),
            valid_until=_NOW + timedelta(days=1),
            freshness_limit_seconds=300,
        ),
    )


def test_authentic_default_returns_only_missing_never_calls_a_fixture_reader() -> None:
    def must_not_call() -> tuple[dict[str, object], ...]:
        pytest.fail("fixture source called in authentic mode")

    with TestClient(
        main.create_app(
            ready=lambda: True, read_token=_READ, fixture_reader=must_not_call, clock=lambda: _NOW
        )
    ) as client:
        market = client.get(_PATH, headers=_HEADERS)
        assert market.status_code == 200
        assert market.json()["data_mode"] == "AUTHENTIC"
        assert market.json()["mode"] == "COLLECT_ONLY"
        assert len(market.json()["items"]) == 4
        assert [
            (row["status"], row["price"], row["event_at"]) for row in market.json()["items"]
        ] == [("MISSING", None, None)] * 4
        assert client.get("/v1/status", headers=_HEADERS).json()["source_degradation"] == [
            "NO_ADMITTED_SOURCE"
        ]


def test_private_injected_quotes_exact_scope_units_utc_and_recency_boundary() -> None:
    zone = timezone(timedelta(hours=3, minutes=30))
    boundary = _NOW - timedelta(seconds=300)
    gold = _evidence(
        _GOLD, event=boundary.astimezone(zone), raw="10.1010000000", unit=Unit.TMN_PER_GRAM
    )
    later_expired = _evidence(_FX, event=boundary - timedelta(microseconds=1), raw="99.001")
    xau = _evidence(_XAU, raw="12.3456789010000", kind=QuoteKind.TRADE)
    usdt = _evidence(Asset.USDT_IRR, raw="999.0100000001")
    rows = (gold, later_expired, xau, usdt)
    calls: list[LatestMarketRead] = []

    def synthetic_reader(request: LatestMarketRead) -> tuple[AttestedLatestQuote, ...]:
        calls.append(request)
        return tuple(row for row in rows if row.observation.asset in request.assets)

    with TestClient(
        main.create_app(
            ready=lambda: True,
            read_token=_READ,
            observed_market_reader=synthetic_reader,
            clock=lambda: _NOW.astimezone(zone),
        )
    ) as client:
        assert client.get(_PATH).status_code == 401 and not calls
        result = client.get(_PATH, headers=_HEADERS)
        assert result.status_code == 200
        value = result.json()
        assert (value["mode"], value["data_mode"], value["server_time"]) == (
            "COLLECT_ONLY",
            "AUTHENTIC",
            "2026-12-09T10:00:00Z",
        )
        expected = (
            (_GOLD, "IRR_PER_GRAM", "101.010000000", "OBSERVED", "QUOTE"),
            (_FX, "IRR_PER_USD", "99.001", "STALE", "QUOTE"),
            (_XAU, "USD_PER_TROY_OZ", "12.345678901", "OBSERVED", "TRADE"),
            (Asset.USDT_IRR, "IRR_PER_USDT", "999.0100000001", "OBSERVED", "QUOTE"),
        )
        for item, expected_row in zip(value["items"], expected, strict=True):
            assert (
                tuple(item[k] for k in ("asset_id", "unit", "price", "status", "quote_kind"))
                == expected_row
            )
            assert item["availability_basis"] == "LIVE_OBSERVED"
            assert item["origin_kind"] == "OBSERVED"
            assert item["freshness_limit_seconds"] == 300
            assert item["event_at"].endswith("Z") and item["available_at"].endswith("Z")
            assert (
                not {"capture_id", "payload_sha256", "registry_version", "event_key"} & item.keys()
            )
        assert value["items"][0]["age_seconds"] == value["items"][1]["age_seconds"] == 300
        assert value["items"][0]["event_at"] == "2026-12-09T09:55:00Z"
        assert calls == [LatestMarketRead(assets=tuple(Asset), cutoff=_NOW)]
        one = client.get(_PATH, headers=_HEADERS, params={"assets": Asset.USDT_IRR.value})
        assert [row["asset_id"] for row in one.json()["items"]] == [Asset.USDT_IRR.value]
        assert calls[-1] == LatestMarketRead(assets=(Asset.USDT_IRR,), cutoff=_NOW)
        assert client.get("/v1/forecast/latest", headers=_HEADERS).json()["forecast"] is None
        assert client.get("/v1/status", headers=_HEADERS).json()["source_degradation"] == [
            "LATEST_READ_UNVERIFIED"
        ]


@pytest.mark.parametrize(
    "basis",
    [
        AvailabilityBasis.UNKNOWN,
        AvailabilityBasis.CONSERVATIVE_ESTIMATE,
        AvailabilityBasis.PROVIDER_RELEASE,
    ],
)
def test_archive_estimate_and_provider_release_rows_never_become_live(
    basis: AvailabilityBasis,
) -> None:
    valid = _evidence()
    row = replace(valid.observation, basis=basis, available_at=valid.observation.ingested_at)
    with pytest.raises(ValueError, match="Unattested, unadmitted, or non-causal"):
        project_observed(lambda _: (replace(valid, observation=row),), [_GOLD], _NOW)


def _invalid(case: str) -> AttestedLatestQuote:
    value = _evidence()
    row, receipt, admission = value.observation, value.receipt, value.admission
    if case == "fixture":
        return replace(value, observation=replace(row, origin=DataOrigin.FIXTURE))
    if case == "quarantined":
        return replace(value, observation=replace(row, quality=Quality.QUARANTINED))
    if case == "conflict":
        return replace(value, observation=replace(row, quality=Quality.CONFLICT))
    if case == "replayed_receipt":
        return replace(value, receipt=receipt.model_copy(update={"revision": 2}))
    if case == "nil_receipt":
        return replace(value, receipt=receipt.model_copy(update={"capture_id": UUID(int=0)}))
    if case == "wrong_digest":
        return replace(value, receipt=receipt.model_copy(update={"payload_sha256": "c" * 64}))
    if case == "wrong_key":
        return replace(value, receipt=receipt.model_copy(update={"event_key": "different-id"}))
    if case == "wrong_asset":
        return replace(value, receipt=receipt.model_copy(update={"asset": _FX}))
    if case == "wrong_source":
        return replace(value, admission=admission.model_copy(update={"source_id": "unrelated"}))
    if case == "wrong_unit":
        return replace(
            value, admission=admission.model_copy(update={"raw_unit": Unit.TMN_PER_GRAM})
        )
    if case == "wrong_kind":
        return replace(
            value, admission=admission.model_copy(update={"quote_kind": QuoteKind.TRADE})
        )
    if case == "wrong_rights":
        return replace(value, admission=admission.model_copy(update={"rights": "UNKNOWN"}))
    if case == "unaudited_freshness":
        return replace(
            value, admission=admission.model_copy(update={"freshness_limit_seconds": 3601})
        )
    if case == "undocumented_capture":
        return replace(
            value, receipt=receipt.model_copy(update={"capture_mode": "OFFLINE_ARCHIVE"})
        )
    if case == "expired_admission":
        return replace(value, admission=admission.model_copy(update={"valid_until": _NOW}))
    if case == "admitted_after_receipt":
        return replace(value, admission=admission.model_copy(update={"known_at": _NOW}))
    if case == "receipt_before_effective":
        return replace(value, admission=admission.model_copy(update={"valid_from": _NOW}))
    if case == "receipt_mismatch":
        return replace(value, receipt=receipt.model_copy(update={"received_at": _NOW}))
    if case == "future_availability":
        return replace(
            value, observation=replace(row, available_at=_NOW + timedelta(microseconds=1))
        )
    if case == "invalid_event_order":
        return replace(value, observation=replace(row, event_at=row.available_at))
    if case == "future_event":
        return _evidence(event=_NOW + timedelta(microseconds=1))
    raise AssertionError("unhandled test case")


@pytest.mark.parametrize(
    "case",
    [
        "fixture",
        "quarantined",
        "conflict",
        "replayed_receipt",
        "nil_receipt",
        "wrong_digest",
        "wrong_key",
        "wrong_asset",
        "wrong_source",
        "wrong_unit",
        "wrong_kind",
        "wrong_rights",
        "undocumented_capture",
        "unaudited_freshness",
        "expired_admission",
        "admitted_after_receipt",
        "receipt_before_effective",
        "receipt_mismatch",
        "future_availability",
        "invalid_event_order",
        "future_event",
    ],
)
def test_invalid_segregation_provenance_admission_or_clock_refuses_without_fallback(
    case: str,
) -> None:
    evidence = _invalid(case)
    with TestClient(
        main.create_app(
            ready=lambda: True,
            read_token=_READ,
            observed_market_reader=lambda _: (evidence,),
            clock=lambda: _NOW,
        )
    ) as client:
        result = client.get(_PATH, headers=_HEADERS)
        assert result.status_code == 503
        assert result.json()["error"]["code"] == "UNAVAILABLE"
        assert (
            _HASH not in result.text
            and "test-only" not in result.text
            and "synthetic-" not in result.text
        )


def test_duplicate_extraneous_and_unbounded_rows_fail_without_choosing_a_fallback() -> None:
    first = _evidence()
    second = _evidence(_FX)
    for result in ((first, first), (second,), (first, second, first)):
        with pytest.raises(ValueError, match=r"Ambiguous observed quote|projection exceeded"):
            project_observed(lambda _, value=result: value, [_GOLD, _XAU], _NOW)
    partial = project_observed(lambda _: (first,), [_GOLD, _XAU], _NOW)
    assert [row.status for row in partial] == ["OBSERVED", "MISSING"]
    assert project_observed(lambda _: (), [_GOLD], _NOW)[0].status == "MISSING"


def test_fixture_app_rejects_an_observed_port_before_reading_payloads() -> None:
    def must_not_call(_: LatestMarketRead) -> tuple[AttestedLatestQuote, ...]:
        pytest.fail("observed port called in fixture mode")

    with pytest.raises(ValueError, match="cannot run in fixture mode"):
        main.create_app(ready=lambda: True, fixture_mode=True, observed_market_reader=must_not_call)


def test_deployment_with_ready_database_does_not_wire_authentic_quotes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from deepnull import storage

    class FakeEngine:
        def dispose(self) -> None:
            pass

    monkeypatch.setattr(storage, "make_engine", lambda _: FakeEngine())
    monkeypatch.setattr(storage, "is_api_ready", lambda _engine, *, fixture_mode: not fixture_mode)
    monkeypatch.setenv("DEEPNULL_PROFILE", "production")
    monkeypatch.setenv("DEEPNULL_MODE", "COLLECT_ONLY")
    monkeypatch.setenv("DEEPNULL_READ_TOKEN", _READ)
    monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", "false")
    monkeypatch.setenv("DEEPNULL_DATABASE_URL", "postgresql://unused.invalid/deepnull")
    monkeypatch.setenv("DEEPNULL_OBSERVED_LATEST", "true")  # not an admission or supported switch
    for key in ("DEEPNULL_OPS_TOKEN", "DEEPNULL_SOURCE_REGISTRY", "DEEPNULL_CURSOR_KEY"):
        monkeypatch.delenv(key, raising=False)

    with TestClient(main.app_from_env()) as client:
        assert client.get("/health/ready").status_code == 200
        result = client.get(_PATH, headers=_HEADERS)
        assert result.status_code == 200 and result.json()["data_mode"] == "AUTHENTIC"
        assert {item["status"] for item in result.json()["items"]} == {"MISSING"}


def test_observed_requires_typed_bounded_port_rows() -> None:
    value = _evidence()
    with pytest.raises(ValueError, match="projection exceeded"):
        project_observed(lambda _: [value], [_GOLD], _NOW)  # type: ignore[return-value]
    with pytest.raises(ValueError, match="Unexpected observed quote evidence"):
        project_observed(lambda _: ({"price": "101.0100000001"},), [_GOLD], _NOW)  # type: ignore[return-value]
