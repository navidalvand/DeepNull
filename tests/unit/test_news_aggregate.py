"""Synthetic temporal and provenance regressions; never an ablation."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given
from hypothesis import strategies as st

from deepnull.domain.observations import DataOrigin
from deepnull.news import aggregate
from deepnull.news.aggregate import (
    WINDOWS_MINUTES,
    AggregationError,
    ClusterMembershipRevision,
    CoverageState,
    NewsAggregate,
    NewsCoverage,
    NewsEventRevision,
    Pressure,
    aggregate_news,
)
from deepnull.news.normalize import Language, NewsInput, normalize_news
from deepnull.news.rules import EventType, Materiality, ReportStatus, encode_rules

_T = datetime(2026, 12, 8, 12, tzinfo=UTC)
_MIN = timedelta(minutes=1)
_FIXTURE = DataOrigin.FIXTURE
_SCOPE = ("publisher-a", "publisher-b", "publisher-c")
_TITLE = "The Federal Reserve announced a rate decision"


def _event(
    minutes: float = 0,
    *,
    title: str = _TITLE,
    publisher: str = "publisher-a",
    key: str = "a",
    source: str = "fixture:a",
    publish_known: bool = True,
    delay: timedelta = timedelta(0),
    usd: Pressure = Pressure.UNCLEAR,
    xau: Pressure = Pressure.UNCLEAR,
) -> NewsEventRevision:
    point = _T - _MIN * minutes
    annotation = encode_rules(
        normalize_news(
            NewsInput(
                source_id=source,
                publisher_group=publisher,
                article_id=key,
                title=title,
                first_seen_at=point,
                available_at=point,
                published_at=point if publish_known else None,
                language=Language.EN,
            )
        ),
        annotation_available_at=point + delay,
    )
    return NewsEventRevision(
        annotation=annotation,
        recorded_at=point + delay,
        origin=_FIXTURE,
        usd_pressure=usd,
        xau_pressure=xau,
    )


def _coverage(
    *,
    available_at: datetime = _T,
    older: int = 240,
    until: datetime = _T,
    state: CoverageState = CoverageState.COMPLETE,
) -> NewsCoverage:
    return NewsCoverage(
        origin=_FIXTURE,
        state=state,
        publisher_groups=_SCOPE,
        available_at=available_at,
        covered_from=_T - _MIN * older if state is not CoverageState.UNAVAILABLE else None,
        covered_until=until if state is not CoverageState.UNAVAILABLE else None,
    )


def _membership(
    event: NewsEventRevision,
    cluster: str | None = "cluster-v1",
    *,
    at: datetime = _T,
    revision: int = 1,
) -> ClusterMembershipRevision:
    source, article, content = event.versioned_key
    return ClusterMembershipRevision(
        source_id=source,
        article_id=article,
        content_sha256=content,
        origin=_FIXTURE,
        cluster_id=cluster,
        available_at=at,
        revision=revision,
    )


def _agg(
    *events: NewsEventRevision,
    memberships: tuple[ClusterMembershipRevision, ...] = (),
    coverage: tuple[NewsCoverage, ...] = (_coverage(),),
    pressure_half_life: timedelta | None = None,
    cutoff: datetime = _T,
) -> NewsAggregate:
    return aggregate_news(
        as_of=cutoff,
        origin=_FIXTURE,
        events=events,
        memberships=memberships,
        coverage=coverage,
        pressure_half_life=pressure_half_life,
    )


def test_declared_complete_zero_is_not_missing_or_partial() -> None:
    zero = _agg()
    assert zero.as_of == _T
    assert [w.minutes for w in zero.windows] == list(WINDOWS_MINUTES)
    for window in zero.windows:
        assert window.coverage is CoverageState.COMPLETE
        assert (
            window.relevant_articles
            == window.relevant_clusters
            == window.publisher_group_count
            == 0
        )
        assert window.usd_pressure_clusters == 0 and window.decayed_usd_pressure is None
        assert window.newest_event_age_seconds is None
    absent = _agg(_event(), coverage=())
    short = _agg(_event(), coverage=(_coverage(older=15),))
    partial = _agg(_event(), coverage=(_coverage(state=CoverageState.PARTIAL),))
    for window in absent.windows:
        assert window.coverage is CoverageState.UNAVAILABLE
        assert (
            window.relevant_clusters is window.usd_pressure_clusters is window.event_counts is None
        )
    assert short.windows[0].relevant_clusters == 1
    assert all(w.coverage is CoverageState.PARTIAL for w in short.windows[1:])
    assert all(w.relevant_clusters is None for w in partial.windows)
    assert not absent.lineage and not partial.lineage


def test_cutoff_publication_boundaries_and_first_seen_fallback() -> None:
    records = (
        _event(0, title="Spot gold 1", key="t"),
        _event(15, title="Spot gold 2", key="exact15"),
        _event(30, title="Spot gold 3", key="exact30"),
        _event(60, title="Spot gold 4", key="exact60"),
        _event(240, title="Spot gold 5", key="exact240"),
        _event(4, title="US CPI 6", key="unknown-publish", publish_known=False),
        _event(-1, title="US CPI 7", key="genuine-future"),
    )
    result = _agg(*records, cutoff=_T.astimezone(ZoneInfo("Asia/Tehran")))
    assert result.as_of.tzinfo is UTC
    assert [w.relevant_clusters for w in result.windows] == [2, 3, 4, 5]
    assert all(w.first_seen_only_articles == 1 for w in result.windows)
    assert result.windows[0].newest_event_age_seconds == 0
    assert {key for source, key, revision, digest, member in result.lineage} == {
        "t",
        "exact15",
        "exact30",
        "exact60",
        "unknown-publish",
    }


def test_scope_and_canonical_cohort_prevent_fixture_or_unknown_source_contamination() -> None:
    allowed = _event(key="eligible")
    outsider = _event(key="unknown", publisher="outsider")
    observed = replace(
        allowed,
        origin=DataOrigin.OBSERVED,
        annotation=replace(allowed.annotation, source_id="outside-fixtures"),
    )
    result = _agg(
        allowed,
        outsider,
        observed,
        coverage=(
            _coverage(),
            replace(
                _coverage(),
                origin=DataOrigin.OBSERVED,
                state=CoverageState.PARTIAL,
            ),
        ),
    )
    assert result.windows[0].relevant_articles == 1
    assert result.lineage == (
        ("fixture:a", "eligible", 1, allowed.annotation.content_sha256, None),
    )


def test_late_annotation_future_publication_and_receipt_are_not_known() -> None:
    accepted = _event(10, key="valid")
    late = _event(1, delay=_MIN * 2, key="late-annotation")
    late_record = replace(_event(1, key="late-record"), recorded_at=_T + _MIN)
    later_poststamp = _event(3, key="future-publication")
    impossible = replace(
        later_poststamp, annotation=replace(later_poststamp.annotation, published_at=_T + _MIN)
    )
    outside_source_time = replace(
        later_poststamp, annotation=replace(later_poststamp.annotation, published_at=_T - _MIN)
    )
    assert _agg(accepted, late, late_record, impossible) == _agg(accepted)
    assert _agg(accepted, outside_source_time) == _agg(accepted)


def test_causal_membership_only_groups_declared_version_and_supports_detachment() -> None:
    first = _event(7, key="first")
    second = _event(2, title="Spot gold", key="second", publisher="publisher-b")
    m1 = _membership(first)
    m2 = _membership(second, at=_T + _MIN)
    early = _agg(first, second, memberships=(m1, m2))
    assert early.windows[0].relevant_clusters == 2
    assert early.lineage[-1][-1] is None
    cutoff = _T + _MIN
    late_cov = _coverage(until=cutoff, available_at=cutoff)
    late = _agg(first, second, memberships=(m1, m2), coverage=(late_cov,), cutoff=cutoff)
    assert late.windows[0].relevant_clusters == late.windows[0].multi_publisher_clusters == 1
    assert late.windows[0].publisher_group_count == 2
    assert dict(late.windows[0].event_counts or ()) == {
        event: int(event in {EventType.FED_POLICY, EventType.GOLD_MARKET})
        for event in EventType
        if event not in (EventType.OTHER, EventType.UNKNOWN)
    }
    assert dict(late.windows[0].materiality_counts or ())[Materiality.UNCLEAR] == 1
    assert dict(late.windows[0].report_status_counts or ())[ReportStatus.UNCLEAR] == 1
    detached = _membership(second, cluster=None, at=cutoff, revision=2)
    result = _agg(
        first, second, memberships=(m1, m2, detached), coverage=(late_cov,), cutoff=cutoff
    )
    assert result.windows[0].relevant_clusters == 2
    assert result.lineage[-1][-1] == 2


def test_syndication_exact_dedup_and_distinct_publisher_groups_in_transitive_clusters() -> None:
    first = _event(9, key="a", source="fixture:a")
    copy = _event(8, key="b", source="fixture:b", publisher="publisher-b")
    linked = _event(7, title="Fed left rates unchanged", key="c", publisher="publisher-a")
    other = _event(6, title="US CPI", key="d", publisher="publisher-c")
    memberships = (
        _membership(first, "one"),
        _membership(copy, "two"),
        _membership(linked, "one"),
        _membership(other, "two"),
    )
    result = _agg(first, copy, linked, other, memberships=memberships)
    window = result.windows[0]
    assert window.relevant_clusters == 1
    assert window.relevant_articles == 3  # exact syndicated article counted once
    assert window.publisher_group_count == 2  # publisher-b's exact copy is not corroboration
    assert window.multi_publisher_clusters == 1
    assert result == _agg(other, linked, copy, first, memberships=memberships[::-1])
    two_headlines = _agg(first, copy).windows[0]
    assert two_headlines.publisher_group_count == 1 and two_headlines.multi_publisher_clusters == 0


def test_corrections_supersede_before_window_relevance_and_old_cluster_membership_filtering() -> (
    None
):
    original = _event(3, key="first")
    second = _event(2, title="Spot gold", key="second")
    membership = (_membership(original), _membership(second))
    new_digest = replace(
        original,
        revision=2,
        recorded_at=_T,
        annotation=replace(
            original.annotation, content_sha256=sha256(b"synthetic-corrected").hexdigest()
        ),
    )
    assert _agg(original, second, memberships=membership).windows[0].relevant_clusters == 1
    assert (
        _agg(original, second, new_digest, memberships=membership).windows[0].relevant_clusters == 2
    )
    shifted = replace(_event(260, key="first"), revision=3, recorded_at=_T)
    result = _agg(original, second, shifted, new_digest, memberships=membership)
    assert result.windows[-1].relevant_clusters == 1 and len(result.lineage) == 1
    withdrew = replace(original, revision=2, withdrawn=True, recorded_at=_T)
    assert _agg(original, withdrew).windows[0].relevant_clusters == 0
    assert _agg(withdrew, original).windows[0].relevant_clusters == 0


def test_unclear_and_no_match_are_not_neutral_or_reported_as_relevant() -> None:
    unclear = _event(3, title="A gold medal at a school", key="unclear")
    no_match = _event(2, title="Fictional rose gardens", key="no-match")
    window = _agg(unclear, no_match).windows[0]
    assert window.unclear_clusters == 1
    assert window.relevant_clusters == window.publisher_group_count == 0
    assert window.decayed_xau_pressure is None and window.xau_pressure_clusters == 0


def test_typed_semantics_are_cluster_deduped_opt_in_and_not_forecast_probabilities() -> None:
    old = _event(10, usd=Pressure.DOWN)
    new = _event(0, title="US CPI", key="new", usd=Pressure.UP, xau=Pressure.NEUTRAL)
    result = _agg(old, new, pressure_half_life=10 * _MIN).windows[0]
    assert result.usd_pressure_clusters == 2 and result.xau_pressure_clusters == 1
    assert result.decayed_usd_pressure == pytest.approx(1 / 3)
    assert result.decayed_xau_pressure == 0.0  # an actual explicit neutral, not absence
    assert _agg(old, new).windows[0].decayed_usd_pressure is None
    disagreement = _agg(
        old, new, memberships=(_membership(old), _membership(new)), pressure_half_life=_MIN
    ).windows[0]
    assert disagreement.usd_pressure_clusters == 0 and disagreement.decayed_usd_pressure is None
    assert disagreement.xau_pressure_clusters == 1 and disagreement.decayed_xau_pressure == 0.0
    duplicate = replace(
        old,
        usd_pressure=Pressure.UP,
        annotation=replace(
            old.annotation,
            source_id="fixture:b",
            article_id="exact-syndicated",
        ),
    )
    exact_conflict = _agg(old, duplicate, pressure_half_life=_MIN).windows[0]
    assert exact_conflict.usd_pressure_clusters == 0 and exact_conflict.decayed_usd_pressure is None
    revision = replace(old, usd_pressure=Pressure.UP, revision=2, recorded_at=_T + _MIN)
    assert _agg(old, revision, pressure_half_life=_MIN) == _agg(old, pressure_half_life=_MIN)


def test_latest_visible_coverage_failure_replaces_previous_healthy_state() -> None:
    good = _coverage()
    failed = replace(_coverage(state=CoverageState.UNAVAILABLE), revision=2)
    assert _agg(coverage=(good, failed)).windows[0].coverage is CoverageState.UNAVAILABLE
    future = _coverage(state=CoverageState.UNAVAILABLE, available_at=_T + _MIN)
    assert _agg(coverage=(good, future)) == _agg(coverage=(good,))
    behind = _coverage(until=_T - _MIN)
    assert _agg(coverage=(behind,)).windows[0].coverage is CoverageState.PARTIAL
    older = _coverage(until=_T - 30 * _MIN)
    assert _agg(coverage=(older,)).windows[0].coverage is CoverageState.UNAVAILABLE


def test_input_limits_never_silently_truncate_revisions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(aggregate, "MAX_INPUT_ROWS", 2)
    future = _event(-1)
    assert not _agg(future, future).lineage
    with pytest.raises(AggregationError, match="INPUT_LIMIT"):
        _agg(future, future, future)


def test_noncausal_metadata_and_conflicting_revisions_fail_closed() -> None:
    seed = _event()
    with pytest.raises(AggregationError, match="CONFLICTING_REVISION"):
        _agg(seed, replace(seed, withdrawn=True))
    with pytest.raises(AggregationError, match="CONFLICTING_REVISION"):
        _agg(seed, memberships=(_membership(seed, "a"), _membership(seed, "b")))
    with pytest.raises(AggregationError, match="INVALID_MEMBERSHIP_TIME"):
        _agg(seed, memberships=(_membership(seed, at=_T - _MIN),))
    with pytest.raises(AggregationError, match="INVALID_COVERAGE"):
        replace(_coverage(), covered_until=_T + _MIN)
    with pytest.raises(AggregationError, match="INVALID_COVERAGE"):
        replace(_coverage(), publisher_groups=("publisher-a", "publisher-a"))
    with pytest.raises(AggregationError, match="INVALID_COVERAGE"):
        replace(_coverage(), publisher_groups=())
    with pytest.raises(AggregationError, match="INVALID_COVERAGE"):
        replace(_coverage(), state=CoverageState.UNAVAILABLE)
    with pytest.raises(AggregationError, match="INVALID_TIME"):
        replace(seed, recorded_at=_T - _MIN)
    with pytest.raises(AggregationError, match="INVALID_TIME"):
        _agg(cutoff=_T.replace(tzinfo=None))
    with pytest.raises(AggregationError, match="INVALID_TIME"):
        _agg(cutoff=datetime.min.replace(tzinfo=UTC))
    with pytest.raises(AggregationError, match="INVALID_AGGREGATION_CONFIG"):
        _agg(pressure_half_life=timedelta(0))
    with pytest.raises(AggregationError, match="INVALID_ORIGIN"):
        replace(seed, origin=DataOrigin.OBSERVED)
    with pytest.raises(AggregationError, match="INVALID_ANNOTATION"):
        replace(seed, annotation=replace(seed.annotation, candidate_events=()))
    with pytest.raises(AggregationError, match="INVALID_ANNOTATION"):
        replace(seed, usd_pressure="UP")  # type: ignore[arg-type]
    with pytest.raises(AggregationError, match="INVALID_REVISION"):
        replace(seed, revision=0)
    with pytest.raises(AggregationError, match="INVALID_DIGEST"):
        replace(seed, annotation=replace(seed.annotation, content_sha256="secret"))
    with pytest.raises(AggregationError, match="INVALID_ID"):
        replace(
            seed, annotation=replace(seed.annotation, source_id="https://invalid.invalid?secret")
        )


@given(st.integers(min_value=1, max_value=7200), st.integers(min_value=1, max_value=10**14))
def test_future_mutations_of_quotes_clusters_and_coverage_cannot_change_existing_features(
    delta: int,
    revision_seed: int,
) -> None:
    old = _event(1)
    other = _event(2, title="Spot gold", key="other", publisher="publisher-b")
    before = _agg(old, other, memberships=(_membership(old),), pressure_half_life=_MIN)
    later = _T + timedelta(seconds=delta)
    mutation = replace(
        old,
        revision=2,
        recorded_at=later,
        annotation=replace(
            old.annotation,
            content_sha256=sha256(str(revision_seed).encode()).hexdigest(),
        ),
    )
    result = _agg(
        old,
        other,
        mutation,
        memberships=(_membership(old), _membership(other, at=later)),
        coverage=(_coverage(), _coverage(state=CoverageState.UNAVAILABLE, available_at=later)),
        pressure_half_life=_MIN,
    )
    assert result == before


def test_malformed_coverage_and_internal_future_semantics_are_refused() -> None:
    with pytest.raises(AggregationError, match="INVALID_COVERAGE"):
        replace(_coverage(), state="COMPLETE")  # type: ignore[arg-type]
    with pytest.raises(AggregationError, match="INVALID_TIME"):
        aggregate._decayed([(_T + _MIN, Pressure.UP)], _T, _MIN)
    assert _agg(pressure_half_life=_MIN).pressure_half_life == _MIN
