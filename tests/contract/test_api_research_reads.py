"""Private evaluation/model contract tests use synthetic metadata, not actual skill."""

from datetime import UTC, datetime, timedelta, timezone
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from deepnull.api.cursor import CursorCodec
from deepnull.api.evaluation_read import (
    ClassPrecision,
    ClassRecall,
    CompletedReport,
    ConfusionMatrix,
    Counts,
    EvaluationRead,
    EvaluationReadRecord,
    Interval,
    MeasuredMetrics,
    ReliabilityBin,
)
from deepnull.api.main import create_app
from deepnull.api.models_read import ModelCard, ModelRead, ModelReadRecord
from deepnull.clock import utc_iso
from deepnull.models.registry_policy import Stage, Track

READ = "read-test-credential-not-for-deployments"
OPS = "ops-test-credential-not-for-deployments"
HEADERS = {"Authorization": f"Bearer {READ}"}
NOW = datetime(2026, 12, 8, 20, 10, tzinfo=UTC)
AT = NOW - timedelta(days=2)
MIN = timedelta(minutes=1)
RANGE = {"from": utc_iso(AT - 10 * MIN), "to": utc_iso(AT + 10 * MIN)}
OFFSET = timezone(timedelta(hours=3, minutes=30))


def _report(
    i: int = 8, *, cohort="DEVELOPMENT", data_mode="AUTHENTIC", permitted=True
) -> EvaluationReadRecord:
    local = AT.astimezone(OFFSET)
    report = CompletedReport(
        report_id=UUID(int=i),
        bundle_id="bundle-qa",
        baseline_id="baseline-logistic",
        report_version="report-qa-v1",
        methodology_version="method-qa-v1",
        period_start=local,
        period_end=local + 5 * MIN,
        completed_at=local + 30 * MIN,
        counts=Counts(
            scheduled=50,
            eligible=40,
            issued=35,
            accepted=20,
            resolved=30,
            unresolved=5,
            scored=24,
            non_overlapping_resolved=10,
            sessions=3,
        ),
        metrics=MeasuredMetrics(
            log_loss=1.2,
            brier=0.6,
            macro_f1=0.43,
            class_recall=ClassRecall(up=0.4, flat=0.3, down=None),
            ece=0.1,
            reliability=(
                ReliabilityBin(lower=0.33, upper=0.6, count=10, mean_confidence=0.5, accuracy=0.3),
                ReliabilityBin(lower=0.6, upper=1.0, count=14, mean_confidence=0.75, accuracy=0.65),
            ),
        ),
        uncertainty=Interval(
            method="PAIRED_SESSION_BOOTSTRAP",
            metric="PAIRED_LOG_LOSS_DELTA",
            estimate=-0.1,
            lower=-0.2,
            upper=0.1,
            confidence_level=0.95,
            samples=24,
        ),
    )
    return EvaluationReadRecord(
        report=report,
        cohort=cohort,
        data_mode=data_mode,
        read_permitted=permitted,
    )


def _model(
    i: int = 8, *, stage: Stage = Stage.APPROVED, mode="AUTHENTIC", permitted=True
) -> ModelReadRecord:
    card = ModelCard(
        card_id=UUID(int=i),
        bundle_id=f"bundle-qa-{i}",
        model_version="catboost-v1",
        family="CATBOOST",
        grid_minutes=30,
        track=Track.MARKET_ONLY,
        approved_at=AT.astimezone(OFFSET),
        feature_version="features-v1",
        calibration_version="cal-v1",
        policy_version="policy-v1",
    )
    return ModelReadRecord(
        card=card, data_mode=mode, registry_stage=stage, metadata_permitted=permitted
    )


def _client(*, eval_reader=None, model_reader=None, fixture=False, ready=True) -> TestClient:
    return TestClient(
        create_app(
            ready=lambda: ready,
            clock=lambda: NOW,
            read_token=READ,
            ops_token=OPS,
            evaluation_reader=eval_reader,
            model_reader=model_reader,
            cursor_codec=CursorCodec(key=bytes(range(32))),
            fixture_mode=fixture,
            fixture_reader=tuple if fixture else None,
        )
    )


def test_explicit_empty_responses_do_not_invent_report_metrics_or_approved_models() -> None:
    with _client() as c:
        for path, status in (
            ("/v1/evaluation", "NO_COMPLETED_REPORT"),
            ("/v1/models", "NO_APPROVED_MODELS"),
        ):
            assert c.get(path).status_code == 401
            payload = c.get(path, headers=HEADERS).json()
            assert payload["status"] == status and payload["items"] == []
            assert payload["mode"] == "COLLECT_ONLY"
            assert c.post(path, headers=HEADERS).status_code == 405


def test_evaluation_projects_only_completed_methodology_and_denominators() -> None:
    calls: list[EvaluationRead] = []

    def port(request: EvaluationRead):
        calls.append(request)
        return (_report(),)

    with _client(eval_reader=port) as c:
        response = c.get(
            "/v1/evaluation",
            params={**RANGE, "cohort": "DEVELOPMENT", "bundle_id": "bundle-qa"},
            headers=HEADERS,
        )
    assert response.status_code == 200
    output = response.json()
    assert output["status"] == "RESEARCH_ONLY" and output["filters"]["cohort"] == "DEVELOPMENT"
    assert output["items"][0]["eligible_coverage"] == 0.5
    assert output["items"][0]["counts"]["scored"] == 24
    assert output["items"][0]["methodology_version"] == "method-qa-v1"
    assert output["items"][0]["report_version"] == "report-qa-v1"
    assert output["items"][0]["completed_at"] == utc_iso(AT + 30 * MIN)
    assert output["items"][0]["uncertainty"]["samples"] == 24
    assert output["items"][0]["metrics"]["class_recall"]["down"] is None
    assert output["items"][0]["metrics"]["class_precision"] is None
    assert output["items"][0]["metrics"]["confusion_matrix"] is None
    assert calls[0].maximum_rows == 51 and calls[0].data_mode == "AUTHENTIC"


def test_evaluation_filters_never_mix_cohorts_and_refuse_fixture_scope_overlap() -> None:
    data = (
        _report(10, cohort="DEVELOPMENT"),
        _report(9, cohort="SHADOW"),
        _report(8, cohort="PROSPECTIVE", permitted=False),
        _report(7, cohort="FIXTURE_QA", data_mode="FIXTURE"),
    )
    with _client(eval_reader=lambda _: data) as c:
        for headers in (HEADERS, {"Authorization": f"Bearer {OPS}"}):
            p = c.get("/v1/evaluation", params=RANGE, headers=headers)
            assert [r["report_id"] for r in p.json()["items"]] == [str(UUID(int=10))]
        assert (
            c.get(
                "/v1/evaluation", params={**RANGE, "cohort": "SHADOW"}, headers=HEADERS
            ).status_code
            == 422
        )
        assert (
            c.get(
                "/v1/evaluation", params={**RANGE, "cohort": "PROSPECTIVE"}, headers=HEADERS
            ).json()["items"]
            == []
        )
        assert (
            c.get(
                "/v1/evaluation", params={**RANGE, "cohort": "FIXTURE_QA"}, headers=HEADERS
            ).json()["items"]
            == []
        )
    with _client(eval_reader=lambda _: data, fixture=True) as c:
        p = c.get("/v1/evaluation", params=RANGE, headers=HEADERS)
        assert p.json()["data_mode"] == "FIXTURE"
        assert p.json()["filters"]["cohort"] == "FIXTURE_QA"
        assert [r["report_id"] for r in p.json()["items"]] == [str(UUID(int=7))]


def test_evaluation_limits_or_invalid_denominators_are_not_fake_success() -> None:
    clean = _report()
    corrupted = clean.model_copy(
        update={
            "report": clean.report.model_copy(
                update={
                    "counts": clean.report.counts.model_copy(update={"scored": 100}),
                }
            )
        }
    )
    with _client(eval_reader=lambda _: (corrupted,)) as c:
        result = c.get("/v1/evaluation", params=RANGE, headers=HEADERS)
        assert result.status_code == 503 and "metrics" not in result.json()
    with _client(eval_reader=lambda _: (_report(10), _report(9))) as c:
        result = c.get("/v1/evaluation", params={**RANGE, "limit": 1}, headers=HEADERS)
        assert (
            result.status_code == 400 and result.json()["error"]["code"] == "REPORT_LIMIT_EXCEEDED"
        )
        assert (
            c.get(
                "/v1/evaluation",
                params={**RANGE, "from": utc_iso(AT - timedelta(days=91))},
                headers=HEADERS,
            ).status_code
            == 400
        )


def test_report_readiness_and_invalid_queries_do_not_call_adapters() -> None:
    def forbidden(*args, **kwargs):
        pytest.fail("Adapter called unexpectedly")

    with _client(eval_reader=forbidden, model_reader=forbidden, ready=False) as c:
        for path in ("/v1/evaluation", "/v1/models"):
            assert c.get(path, headers=HEADERS).status_code == 503
    with _client(eval_reader=forbidden, model_reader=forbidden) as c:
        assert c.get("/v1/models?limit=201", headers=HEADERS).status_code == 422
        assert c.get("/v1/models?limit=1&limit=2", headers=HEADERS).status_code == 422
        assert c.get("/v1/evaluation?model=private-path", headers=HEADERS).status_code == 422


def test_only_approved_safe_model_cards_are_shown_to_both_roles() -> None:
    data = (
        _model(10),
        _model(9, stage=Stage.SHADOW),
        _model(8, stage=Stage.VALIDATED),
        _model(7, stage=Stage.RETIRED),
        _model(6, mode="FIXTURE"),
        _model(5, permitted=False),
    )
    with _client(model_reader=lambda _: data) as c:
        for headers in (HEADERS, {"Authorization": f"Bearer {OPS}"}):
            response = c.get("/v1/models", headers=headers)
            assert response.status_code == 200
            body = response.json()
            assert body["status"] == "APPROVED_CARDS"
            (entry,) = body["items"]
            assert entry["card_id"] == str(UUID(int=10))
            assert entry["status"] == "APPROVED"
            assert entry["approved_at"] == utc_iso(AT) and entry["grid_minutes"] == 30
            assert not any(
                key in entry
                for key in ("url", "artifact", "artifact_path", "raw_model", "registry_stage")
            )
    with _client(
        model_reader=lambda _: pytest.fail("Fixture must not read approved model cards"),
        fixture=True,
    ) as c:
        payload = c.get("/v1/models", headers=HEADERS).json()
        assert payload["data_mode"] == "FIXTURE" and payload["items"] == []


def test_models_signed_keyset_bound_and_scope() -> None:
    calls: list[ModelRead] = []

    def port(request: ModelRead):
        calls.append(request)
        return tuple(
            _model(i) for i in [9, 8, 7] if request.after is None or i < request.after.entity_id.int
        )[: request.maximum_rows]

    with _client(model_reader=port) as c:
        p = c.get("/v1/models", params={"limit": 2}, headers=HEADERS).json()
        cursor = p["next_cursor"]
        assert [r["card_id"] for r in p["items"]] == [str(UUID(int=9)), str(UUID(int=8))]
        next_page = c.get("/v1/models", params={"limit": 2, "cursor": cursor}, headers=HEADERS)
        assert next_page.status_code == 200
        assert [r["card_id"] for r in next_page.json()["items"]] == [str(UUID(int=7))]
        assert next_page.json()["next_cursor"] is None
        assert (
            c.get("/v1/models", params={"limit": 3, "cursor": cursor}, headers=HEADERS).status_code
            == 400
        )
        assert (
            c.get(
                "/v1/news", params={**RANGE, "limit": 2, "cursor": cursor}, headers=HEADERS
            ).status_code
            == 400
        )
    assert (
        len(calls) == 2 and calls[0].maximum_rows == 3 and calls[1].after.entity_id == UUID(int=8)
    )


@pytest.mark.parametrize("kind", ["too_many", "wrong_order", "duplicate", "future", "link"])
def test_invalid_model_metadata_fails_without_exposing_raw_paths(kind: str) -> None:
    item = _model(1)
    if kind == "too_many":
        rows = (item,) * 3
    elif kind == "wrong_order":
        rows = (item, _model(2))
    elif kind == "duplicate":
        rows = (item, item)
    elif kind == "future":
        rows = (
            item.model_copy(
                update={"card": item.card.model_copy(update={"approved_at": NOW + MIN})}
            ),
        )
    else:
        rows = (
            item.model_copy(
                update={
                    "card": item.card.model_copy(
                        update={"model_version": "https://qa.example.org/private"}
                    )
                }
            ),
        )
    with _client(model_reader=lambda _: rows) as c:
        result = c.get("/v1/models", params={"limit": 1}, headers=HEADERS)
    assert result.status_code == 503 and "qa.example.org/private" not in result.text


def test_private_research_route_schema_describes_bounds_and_filters() -> None:
    with _client() as c:
        schema = c.get("/openapi.json", headers=HEADERS).json()
    for path in ("/v1/evaluation", "/v1/models"):
        assert schema["paths"][path]["get"]["security"] == [{"PrivateBearer": []}]
    assert {p["name"] for p in schema["paths"]["/v1/evaluation"]["get"]["parameters"]} == {
        "cohort",
        "from",
        "to",
        "bundle_id",
        "limit",
    }


def _matrix_fixture_report() -> EvaluationReadRecord:
    fixture = _report(cohort="FIXTURE_QA", data_mode="FIXTURE")
    metrics = MeasuredMetrics(
        log_loss=1.2,
        brier=0.6,
        class_recall=ClassRecall(up=0.0, flat=1.0, down=0.0),
        class_precision=ClassPrecision(up=None, flat=0.3000000000001, down=None),
        confusion_matrix=ConfusionMatrix(
            class_order=("UP", "FLAT", "DOWN"),
            counts=((0, 6, 0), (0, 3, 0), (0, 1, 0)),
            hard_scored=10,
        ),
    )
    return fixture.model_copy(
        update={"report": fixture.report.model_copy(update={"metrics": metrics})}
    )


def test_fixture_evaluation_exposes_exact_orientation_and_null_not_zero() -> None:
    fixture = _matrix_fixture_report()
    with _client(eval_reader=lambda _: (fixture,), fixture=True) as c:
        assert c.get("/v1/evaluation", params=RANGE).status_code == 401
        response = c.get("/v1/evaluation", params=RANGE, headers=HEADERS)
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "RESEARCH_ONLY" and payload["mode"] == "COLLECT_ONLY"
    metrics = payload["items"][0]["metrics"]
    assert metrics["class_recall"] == {"up": 0.0, "flat": 1.0, "down": 0.0}
    assert metrics["class_precision"] == {"up": None, "flat": 0.3000000000001, "down": None}
    assert metrics["confusion_matrix"] == {
        "class_order": ["UP", "FLAT", "DOWN"],
        "counts": [[0, 6, 0], [0, 3, 0], [0, 1, 0]],
        "hard_scored": 10,
    }


def test_invalid_or_wrong_cohort_matrix_is_not_a_completed_evaluation() -> None:
    fixture = _matrix_fixture_report()
    report = fixture.report
    metrics = report.metrics
    matrix = metrics.confusion_matrix
    assert matrix is not None
    failures = (
        {
            "report": report.model_copy(
                update={"metrics": metrics.model_copy(update={"class_precision": None})}
            )
        },
        {
            "report": report.model_copy(
                update={
                    "metrics": metrics.model_copy(
                        update={"confusion_matrix": matrix.model_copy(update={"hard_scored": 9})}
                    )
                }
            )
        },
        {
            "report": report.model_copy(
                update={"counts": report.counts.model_copy(update={"scored": 9})}
            )
        },
        {"data_mode": "AUTHENTIC", "cohort": "DEVELOPMENT"},
    )
    for updates in failures:
        wrong_lane = "data_mode" in updates
        broken = fixture.model_copy(update=updates)
        with _client(eval_reader=lambda _, row=broken: (row,), fixture=not wrong_lane) as c:
            response = c.get("/v1/evaluation", params=RANGE, headers=HEADERS)
        assert response.status_code == 503 and "metrics" not in response.json()


def test_zero_hard_rows_do_not_create_class_ratios_when_soft_predictions_were_scored() -> None:
    fixture = _matrix_fixture_report()
    report = fixture.report
    metrics = MeasuredMetrics(
        log_loss=report.metrics.log_loss,
        brier=report.metrics.brier,
        class_recall=ClassRecall(up=None, flat=None, down=None),
        class_precision=ClassPrecision(up=None, flat=None, down=None),
        confusion_matrix=ConfusionMatrix(
            class_order=("UP", "FLAT", "DOWN"), counts=((0, 0, 0),) * 3, hard_scored=0
        ),
    )
    checked = CompletedReport.model_validate(report.model_copy(update={"metrics": metrics}))
    assert checked.counts.scored == 24
    assert checked.metrics.confusion_matrix is not None
    assert checked.metrics.confusion_matrix.hard_scored == 0
