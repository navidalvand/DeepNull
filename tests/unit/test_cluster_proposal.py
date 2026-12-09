"""Offline duplicate proposals, with no cluster persistence or corroboration claims."""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from deepnull.domain.observations import DataOrigin
from deepnull.news.cluster_proposal import (
    ClusterProposalError,
    ClusterProposalStatus,
    DuplicateBasis,
    ScopedNewsRevision,
    propose_news_cluster,
)
from deepnull.news.normalize import Language, NewsInput, normalize_news

_T = datetime(2025, 1, 2, 12, tzinfo=UTC)
_M = timedelta(minutes=1)
_D = timedelta(days=1)
_EN = "Iran gold traders review latest central bank currency policy after market closes"
_FA = "بازار طلای ایران نرخ دلار آزاد پس از نشست بانک مرکزی را بررسی می کند"
_FA_UNFOLDED = "بازار طلاي ايران نرخ دلار آزاد پس از نشست بانك مركزي را بررسي مي كند"
_URL_DIGEST = "b" * 64


def _news(
    source: str = "fixture:focal",
    *,
    key: str = "article-1",
    scope: str = "fixture:eligible-metadata",
    origin: DataOrigin = DataOrigin.FIXTURE,
    publisher: str = "fixture:original-publisher",
    title: str = _EN,
    body: str | None = None,
    language: Language = Language.EN,
    event_at: datetime = _T - 10 * _M,
    recorded_at: datetime | None = None,
    revision: int = 1,
    approved: bool = True,
    withdrawn: bool = False,
    canonical: str | None = None,
    published: bool = True,
) -> ScopedNewsRevision:
    note = normalize_news(
        NewsInput(
            source_id=source,
            publisher_group=publisher,
            article_id=key,
            first_seen_at=event_at if not published else event_at + _M,
            available_at=event_at + 2 * _M,
            published_at=event_at if published else None,
            language=language,
            title=title,
            body=body,
            body_permitted=body is not None,
        )
    )
    return ScopedNewsRevision(
        article=note,
        scope_id=scope,
        origin=origin,
        revision=revision,
        recorded_at=recorded_at if recorded_at is not None else event_at + 3 * _M,
        metadata_approved=approved,
        withdrawn=withdrawn,
        canonical_url_sha256=canonical,
    )


def test_exact_canonical_match_is_advisory_even_across_publishers_and_language() -> None:
    focal = _news(canonical=_URL_DIGEST)
    copy = _news(
        "fixture:syndicated",
        publisher="fixture:second-publisher",
        title=_FA,
        language=Language.FA,
        canonical=_URL_DIGEST,
    )
    result = propose_news_cluster(focal, (copy,), as_of=_T)
    assert result.status is ClusterProposalStatus.DUPLICATE_CANDIDATE
    assert result.focal is not None and result.focal.revision == 1
    assert result.candidates[0].basis is DuplicateBasis.EXACT_CANONICAL
    assert result.candidates[0].candidate.content_sha256 == copy.article.content_sha256
    assert result.candidates[0].same_publisher_group is False
    assert not result.independent_corroboration
    assert result.as_of == _T
    # No raw input title, body, canonical URL, source or article identifier escapes.
    public = repr(asdict(result))
    for content in (_EN, _FA, focal.article.article_id, copy.article.source_id, _URL_DIGEST):
        assert content not in public
    assert "cluster_id" not in public


def test_persian_normalization_and_conservative_same_language_overlap() -> None:
    focal = _news(title=_FA, language=Language.FA)
    normalized_copy = _news(
        "fixture:copy",
        title=_FA_UNFOLDED,
        language=Language.FA,
        canonical="1" * 64,
    )
    tagged_copy = _news("fixture:tagged", title="گزارش " + _FA_UNFOLDED, language=Language.FA)
    exact = propose_news_cluster(focal, (normalized_copy,), as_of=_T)
    assert exact.candidates[0].basis is DuplicateBasis.EXACT_NORMALIZED_CONTENT
    assert exact.candidates[0].same_publisher_group is True
    assert normalized_copy.article.title == focal.article.title
    assert normalized_copy.article.content_sha256 == focal.article.content_sha256
    near = propose_news_cluster(focal, (tagged_copy,), as_of=_T)
    assert near.candidates[0].basis is DuplicateBasis.NEAR_HEADLINE
    assert tagged_copy.article.content_sha256 != focal.article.content_sha256


@pytest.mark.parametrize(
    ("title", "language"),
    (
        (_EN.replace("central bank", "commercial bank"), Language.EN),
        (_EN.replace("market closes", "market does not close"), Language.EN),
        ("update " + _EN, Language.UNKNOWN),
        ("update " + _EN, Language.FA),
        ("rare revision " + _EN, Language.EN),
        ("update " + _EN.replace(" gold ", " USD "), Language.EN),
    ),
)
def test_decorative_near_match_is_not_generic_word_overlap(title: str, language: Language) -> None:
    focal = _news()
    possible = _news("fixture:alternate", title=title, language=language)
    result = propose_news_cluster(focal, (possible,), as_of=_T)
    assert result.status is ClusterProposalStatus.NO_MATCH
    assert result.candidates == ()


def test_single_named_edge_decoration_preserves_intact_headline() -> None:
    headline = _EN
    focal = _news(title=headline)
    decorated = _news("fixture:identical", title="UPDATE " + headline)
    assert (
        propose_news_cluster(focal, (decorated,), as_of=_T).candidates[0].basis
        is DuplicateBasis.NEAR_HEADLINE
    )
    suffix = _news("fixture:suffix", title=headline + " report")
    assert (
        propose_news_cluster(focal, (suffix,), as_of=_T).candidates[0].basis
        is DuplicateBasis.NEAR_HEADLINE
    )
    identical_title = _news("fixture:same-title", title=headline, body="different synthetic notes")
    assert identical_title.article.content_sha256 != focal.article.content_sha256
    assert (
        propose_news_cluster(focal, (identical_title,), as_of=_T).candidates[0].basis
        is DuplicateBasis.NEAR_HEADLINE
    )
    two_decorations = _news("fixture:two", title="update " + headline + " report")
    assert (
        propose_news_cluster(focal, (two_decorations,), as_of=_T).status
        is ClusterProposalStatus.NO_MATCH
    )


def test_normalized_numbers_get_no_text_based_duplicate_evidence() -> None:
    focal = _news(title=_EN + " at +0.5 percent")
    identical = _news("fixture:same", title=focal.article.title)
    decorated = _news("fixture:decoration", title="update " + focal.article.title)
    for row in (identical, decorated):
        result = propose_news_cluster(focal, (row,), as_of=_T)
        assert result.status is ClusterProposalStatus.NO_MATCH and result.candidates == ()

    less = _news(title=_EN + " <0.5")
    greater = _news("fixture:greater", title="update " + _EN + " >0.5")
    assert greater.article.title.removeprefix("update ") == less.article.title
    assert propose_news_cluster(less, (greater,), as_of=_T).status is ClusterProposalStatus.NO_MATCH


@pytest.mark.parametrize("body", [None, "identical synthetic body"])
def test_unadorned_numeric_inequality_collision_is_not_normalized_duplicate_evidence(
    body: str | None,
) -> None:
    less = _news(title=_EN + " <0.5", body=body)
    greater = _news("fixture:opposite-inequality", title=_EN + " >0.5", body=body)
    # Display normalization intentionally removes both comparator characters.
    assert less.article.title == greater.article.title
    assert less.article.content_sha256 == greater.article.content_sha256
    result = propose_news_cluster(less, (greater,), as_of=_T)
    assert result.status is ClusterProposalStatus.NO_MATCH and result.candidates == ()
    same_link = propose_news_cluster(
        replace(less, canonical_url_sha256=_URL_DIGEST),
        (replace(greater, canonical_url_sha256=_URL_DIGEST),),
        as_of=_T,
    )
    assert same_link.candidates[0].basis is DuplicateBasis.EXACT_CANONICAL
    assert not same_link.independent_corroboration


@pytest.mark.parametrize(
    ("left", "right", "lang"),
    [
        ("+0.5", "\u22120.5", Language.EN),
        ("\u00b10.5", "0.5", Language.EN),
        ("1:2", "1/2", Language.EN),
        ("\u06f0\u066b\u06f5", "\u06f0\u066c\u06f5", Language.FA),
        ("US", "us", Language.EN),
        ("confirmed?", "confirmed!", Language.EN),
    ],
)
def test_preserves_semantic_sign_punctuation_separator_or_case(
    left: str, right: str, lang: Language
) -> None:
    title = _FA if lang is Language.FA else _EN
    prefix = "گزارش" if lang is Language.FA else "update"
    focal = _news(title=title + " " + left, language=lang)
    other = _news("fixture:altered", title=prefix + " " + title + " " + right, language=lang)
    result = propose_news_cluster(focal, (other,), as_of=_T)
    assert result.status is ClusterProposalStatus.NO_MATCH and result.candidates == ()


def test_late_correction_does_not_change_older_cutoff_and_does_not_resurrect() -> None:
    focal = _news()
    linked = _news("fixture:candidate")
    correction = _news(
        "fixture:candidate",
        revision=2,
        title="Withdraw discarded duplicate identification",
        recorded_at=_T + _M,
    )
    before = propose_news_cluster(focal, (linked,), as_of=_T)
    assert before.status is ClusterProposalStatus.DUPLICATE_CANDIDATE
    assert propose_news_cluster(focal, (correction, linked), as_of=_T) == before
    assert (
        propose_news_cluster(focal, (correction, linked), as_of=_T + _M).status
        is ClusterProposalStatus.NO_MATCH
    )
    for suppressed in (
        replace(correction, withdrawn=True),
        replace(correction, metadata_approved=False),
        _news("fixture:candidate", revision=2, event_at=_T - _M, recorded_at=_T + 2 * _M),
        _news("fixture:candidate", revision=2, event_at=_T - 3 * _D, recorded_at=_T + 2 * _M),
    ):
        result = propose_news_cluster(focal, (linked, suppressed), as_of=_T + 2 * _M)
        assert result.status is ClusterProposalStatus.NO_MATCH and result.candidates == ()


def test_withdrawn_history_cannot_be_repaired_by_readding_the_same_logical_article() -> None:
    focal, old = _news(), _news("fixture:publisher")
    withdrawn = replace(old, revision=2, recorded_at=_T + _M, withdrawn=True)
    republished_same_key = replace(old, revision=3, recorded_at=_T + 2 * _M)
    before = propose_news_cluster(focal, (old, withdrawn, republished_same_key), as_of=_T)
    assert before.status is ClusterProposalStatus.DUPLICATE_CANDIDATE
    after_withdrawal = propose_news_cluster(
        focal,
        (old, withdrawn, republished_same_key),
        as_of=_T + _M,
    )
    assert after_withdrawal.status is ClusterProposalStatus.NO_MATCH
    assert after_withdrawal.candidates == ()
    after_repair = propose_news_cluster(
        focal,
        (republished_same_key, old, withdrawn),
        as_of=_T + 2 * _M,
    )
    assert after_repair.status is ClusterProposalStatus.AMBIGUOUS
    assert after_repair.candidates == ()
    focal_repair = propose_news_cluster(
        republished_same_key,
        (focal, old, withdrawn),
        as_of=_T + 2 * _M,
    )
    assert focal_repair.status is ClusterProposalStatus.AMBIGUOUS and focal_repair.focal is None
    withdrawn_again = replace(withdrawn, revision=4, recorded_at=_T + 3 * _M)
    assert (
        propose_news_cluster(
            focal, (withdrawn, republished_same_key, withdrawn_again), as_of=_T + 3 * _M
        ).status
        is ClusterProposalStatus.AMBIGUOUS
    )

    # A separately authorized new logical identity does not resurrect the old key.
    separately_reissued = _news(
        "fixture:publisher", key="different-authorized-article", recorded_at=_T + 2 * _M
    )
    valid = propose_news_cluster(focal, (old, withdrawn, separately_reissued), as_of=_T + 2 * _M)
    assert valid.status is ClusterProposalStatus.DUPLICATE_CANDIDATE
    assert valid.candidates[0].candidate.article_key_sha256 != (
        before.candidates[0].candidate.article_key_sha256
    )


@pytest.mark.parametrize("prefix", ["Fixture:", "FIXTURE:", "fIxTuRe:"])
def test_fixture_namespace_is_reserved_case_insensitively_in_observed_metadata(prefix: str) -> None:
    observed = _news(
        "public-source",
        origin=DataOrigin.OBSERVED,
        scope="historic",
        publisher="public-publisher",
    )
    for source in (
        replace(observed, scope_id=prefix + "protected"),
        replace(observed, article=replace(observed.article, source_id=prefix + "protected")),
        replace(observed, article=replace(observed.article, publisher_group=prefix + "protected")),
    ):
        with pytest.raises(ClusterProposalError, match=r"proposal scope|proposal metadata"):
            propose_news_cluster(source, (), as_of=_T)


@pytest.mark.parametrize("origin_field", ["scope", "source", "publisher"])
def test_fixture_metadata_requires_canonical_lowercase_fixture_marker(origin_field: str) -> None:
    focal = _news()
    invalid = (
        replace(focal, scope_id="FIXTURE:not-canonical")
        if origin_field == "scope"
        else replace(
            focal,
            article=replace(
                focal.article,
                **{
                    (
                        "source_id" if origin_field == "source" else "publisher_group"
                    ): "FIXTURE:not-canonical"
                },
            ),
        )
    )
    with pytest.raises(ClusterProposalError, match=r"proposal scope|proposal metadata"):
        propose_news_cluster(invalid, (), as_of=_T)


def test_both_event_and_recorded_cutoffs_apply_with_inclusive_visible_boundaries() -> None:
    focal = _news(event_at=_T - 10 * _M, published=False)
    oldest = _news("fixture:oldest", event_at=focal.article.first_seen_at - 2 * _D, recorded_at=_T)
    newer = _news("fixture:newer", event_at=focal.article.first_seen_at + _M)
    before = propose_news_cluster(focal, (oldest, newer), as_of=_T - timedelta(microseconds=1))
    assert before.status is ClusterProposalStatus.NO_MATCH
    exact = propose_news_cluster(focal, (oldest, newer), as_of=_T)
    assert exact.status is ClusterProposalStatus.DUPLICATE_CANDIDATE
    assert (
        exact.candidates[0].candidate
        == propose_news_cluster(focal, (oldest,), as_of=_T).candidates[0].candidate
    )


def test_wrong_scope_origin_and_unapproved_inputs_produce_no_evidence() -> None:
    focal = _news()
    other_scope = _news("fixture:different-scope", scope="fixture:other-approved")
    observed = _news(
        "observed-source",
        origin=DataOrigin.OBSERVED,
        scope="historic",
        publisher="another-publisher",
    )
    unapproved = _news("fixture:not-approved", approved=False)
    unknown = _news("fixture:future", recorded_at=_T + _M)
    denied_focal = replace(focal, metadata_approved=False)
    assert (
        propose_news_cluster(
            focal, (other_scope, observed, unapproved, unknown), as_of=_T
        ).candidates
        == ()
    )
    for absent in (denied_focal, unknown, replace(focal, withdrawn=True)):
        result = propose_news_cluster(absent, (focal,), as_of=_T)
        assert result.status is ClusterProposalStatus.MISSING_FOCAL
        assert result.focal is None and not result.candidates
    observed_peer = _news(
        "another-observed",
        origin=DataOrigin.OBSERVED,
        scope="historic",
        publisher="another-publisher",
    )
    assert propose_news_cluster(observed, (observed_peer, focal), as_of=_T).status is (
        ClusterProposalStatus.DUPLICATE_CANDIDATE
    )


def test_conflicting_versions_and_competing_direct_matches_are_deterministic_ambiguity() -> None:
    focal = _news()
    a, b = _news("fixture:a"), _news("fixture:b", title="update " + _EN)
    expected = propose_news_cluster(focal, (a, b), as_of=_T)
    assert expected.status is ClusterProposalStatus.AMBIGUOUS and len(expected.candidates) == 2
    assert propose_news_cluster(focal, (b, a, b), as_of=_T) == expected
    contradictory = _news("fixture:a", title="news claims totally different outcome")
    conflict = propose_news_cluster(focal, (a, contradictory, b), as_of=_T)
    assert conflict.status is ClusterProposalStatus.AMBIGUOUS and conflict.candidates == ()
    assert propose_news_cluster(focal, (b, contradictory, a), as_of=_T) == conflict

    retroactive_revision = replace(a, revision=2, recorded_at=a.recorded_at - _M)
    assert (
        propose_news_cluster(focal, (a, retroactive_revision), as_of=_T).status
        is ClusterProposalStatus.AMBIGUOUS
    )
    conflicting_focal = replace(focal, canonical_url_sha256=_URL_DIGEST)
    assert propose_news_cluster(focal, (conflicting_focal,), as_of=_T).focal is None
    newer_focal = replace(focal, revision=2, recorded_at=_T)
    stale_request = propose_news_cluster(focal, (newer_focal, a), as_of=_T)
    assert (
        stale_request.status is ClusterProposalStatus.MISSING_FOCAL and stale_request.focal is None
    )


def test_work_scope_timestamps_and_title_inputs_fail_closed_or_stay_missing() -> None:
    focal = _news()
    with pytest.raises(ClusterProposalError, match="candidate bound"):
        propose_news_cluster(focal, (focal,) * 65, as_of=_T)
    with pytest.raises(ClusterProposalError, match="candidate bound"):
        propose_news_cluster(focal, [focal], as_of=_T)  # type: ignore[arg-type]
    with pytest.raises(ClusterProposalError, match="revision time"):
        propose_news_cluster(focal, (), as_of=_T.replace(tzinfo=None))
    with pytest.raises(ClusterProposalError, match="proposal scope"):
        propose_news_cluster(replace(focal, scope_id="not-a-fixture"), (), as_of=_T)
    with pytest.raises(ClusterProposalError, match="metadata has inconsistent chronology"):
        propose_news_cluster(
            replace(focal, recorded_at=focal.article.available_at - _M), (), as_of=_T
        )
    for invalid in (
        replace(focal, revision=True),
        replace(focal, canonical_url_sha256="https://invalid.example/not-a-digest"),
        replace(focal, article=replace(focal.article, source_id="observed-not-fixture")),
        replace(focal, article=replace(focal.article, content_sha256="not-a-digest")),
    ):
        with pytest.raises(ClusterProposalError, match="proposal metadata"):
            propose_news_cluster(invalid, (), as_of=_T)
    for title in ("   ", "a" * 2049):
        with pytest.raises(
            ClusterProposalError, match=r"^Invalid normalized headline in news proposal$"
        ):
            propose_news_cluster(
                replace(focal, article=replace(focal.article, title=title)), (), as_of=_T
            )
    assert (
        propose_news_cluster(
            replace(focal, recorded_at=_T + _D, article=replace(focal.article, title="a" * 2049)),
            (),
            as_of=_T.astimezone(timezone(timedelta(hours=3, minutes=30))),
        ).status
        is ClusterProposalStatus.MISSING_FOCAL
    )


def test_matching_never_chains_through_a_second_unrelated_candidate() -> None:
    primary = _news(canonical=_URL_DIGEST)
    direct = _news(
        "fixture:direct", canonical=_URL_DIGEST, title="another independent set of fields"
    )
    indirect = _news("fixture:indirect", title=direct.article.title)
    proposed = propose_news_cluster(primary, (direct, indirect), as_of=_T)
    assert proposed.status is ClusterProposalStatus.DUPLICATE_CANDIDATE
    assert len(proposed.candidates) == 1
    assert proposed == propose_news_cluster(primary, (direct,), as_of=_T)
