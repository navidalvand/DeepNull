"""Conservative, causal duplicate proposals for already-approved news metadata.

Callers supply the complete known revision history for each considered logical
article within one verified scope. The approval flag is not an entitlement. The
result is a direct lexical/identity proposal for one cutoff, not a pre-existing
cluster, an automatic merge, or independent corroboration. A normalized digest
match is not lossless identity or semantic equivalence, even for text-only titles.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Final, Literal

from deepnull.clock import as_utc
from deepnull.domain.observations import DataOrigin
from deepnull.news.normalize import MAX_TITLE_BYTES, Language, NormalizedNews, normalize_text

DEDUPE_PROPOSAL_VERSION: Final = "direct-news-duplicate:v1"
_MAX_CANDIDATES: Final = 64
_MAX_WORDS: Final = 64
_MIN_SHARED_DISTINCT: Final = 9
_PAST_EVENT_WINDOW: Final = timedelta(days=2)
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", re.ASCII)
_SHA256 = re.compile(r"[a-f0-9]{64}", re.ASCII)
_WORD = re.compile(r"[^\W_]+")
_DECORATORS = {
    Language.EN: frozenset({"update", "report"}),
    Language.FA: frozenset({"گزارش", "خبر"}),
}


class ClusterProposalError(ValueError):
    """Fixed diagnostic only; never includes source text or opaque input values."""


class ClusterProposalStatus(StrEnum):
    MISSING_FOCAL = "MISSING_FOCAL"
    NO_MATCH = "NO_MATCH"
    DUPLICATE_CANDIDATE = "DUPLICATE_CANDIDATE"
    AMBIGUOUS = "AMBIGUOUS"


class DuplicateBasis(StrEnum):
    EXACT_CANONICAL = "EXACT_CANONICAL"
    EXACT_NORMALIZED_CONTENT = "EXACT_NORMALIZED_CONTENT"
    NEAR_HEADLINE = "NEAR_HEADLINE"


@dataclass(frozen=True, slots=True, kw_only=True)
class ScopedNewsRevision:
    article: NormalizedNews = field(repr=False)
    scope_id: str = field(repr=False)
    origin: DataOrigin
    revision: int
    recorded_at: datetime
    canonical_url_sha256: str | None = field(default=None, repr=False)
    metadata_approved: bool = False
    withdrawn: bool = False


@dataclass(frozen=True, slots=True)
class OpaqueNewsRevision:
    article_key_sha256: str
    revision: int
    content_sha256: str


@dataclass(frozen=True, slots=True)
class DuplicateEvidence:
    candidate: OpaqueNewsRevision
    basis: DuplicateBasis
    same_publisher_group: bool


@dataclass(frozen=True, slots=True)
class ClusterProposal:
    as_of: datetime
    status: ClusterProposalStatus
    focal: OpaqueNewsRevision | None = None
    candidates: tuple[DuplicateEvidence, ...] = ()
    version: Literal["direct-news-duplicate:v1"] = DEDUPE_PROPOSAL_VERSION
    independent_corroboration: Literal[False] = False


@dataclass(frozen=True, slots=True)
class _Record:
    key: tuple[str, str]
    publisher_group: str
    language: Language
    content_sha256: str
    canonical_url_sha256: str | None
    revision: int
    first_seen_at: datetime
    available_at: datetime
    published_at: datetime | None
    recorded_at: datetime
    approved: bool
    withdrawn: bool
    normalized_title: str = field(repr=False)

    @property
    def event_at(self) -> datetime:
        return self.published_at if self.published_at is not None else self.first_seen_at


def _utc(value: datetime) -> datetime:
    try:
        return as_utc(value)
    except (ValueError, TypeError, OverflowError):
        raise ClusterProposalError("Invalid news revision time") from None


def _namespace_matches(value: str, origin: DataOrigin) -> bool:
    # The reserved namespace cannot be relabeled as OBSERVED via letter case.
    if origin is DataOrigin.FIXTURE:
        return value.startswith("fixture:")
    return not value.casefold().startswith("fixture:")


def _scoped(value: ScopedNewsRevision) -> None:
    if (
        not isinstance(value, ScopedNewsRevision)
        or not isinstance(value.origin, DataOrigin)
        or not isinstance(value.scope_id, str)
        or not _ID.fullmatch(value.scope_id)
        or not _namespace_matches(value.scope_id, value.origin)
    ):
        raise ClusterProposalError("Invalid news proposal scope")


def _known(value: ScopedNewsRevision, cutoff: datetime) -> _Record | None:
    # Do not open a future record's payload when replaying an older cutoff.
    recorded = _utc(value.recorded_at)
    if recorded > cutoff:
        return None
    item = value.article
    if (
        not isinstance(item, NormalizedNews)
        or not all(
            isinstance(identity, str) and _ID.fullmatch(identity)
            for identity in (item.source_id, item.publisher_group, item.article_id)
        )
        or any(
            not _namespace_matches(identity, value.origin)
            for identity in (item.source_id, item.publisher_group)
        )
        or not isinstance(item.language, Language)
        or not isinstance(item.content_sha256, str)
        or not _SHA256.fullmatch(item.content_sha256)
        or (
            value.canonical_url_sha256 is not None
            and (
                not isinstance(value.canonical_url_sha256, str)
                or not _SHA256.fullmatch(value.canonical_url_sha256)
            )
        )
        or type(value.revision) is not int
        or not 1 <= value.revision < 2**31
        or type(value.metadata_approved) is not bool
        or type(value.withdrawn) is not bool
    ):
        raise ClusterProposalError("Invalid news proposal metadata")
    seen, available = _utc(item.first_seen_at), _utc(item.available_at)
    published = _utc(item.published_at) if item.published_at is not None else None
    if not seen <= available <= recorded or (published is not None and published > available):
        raise ClusterProposalError("News proposal metadata has inconsistent chronology")
    title = ""
    if value.metadata_approved and not value.withdrawn:
        try:
            title = normalize_text(item.title, max_bytes=MAX_TITLE_BYTES)
        except ValueError:
            raise ClusterProposalError("Invalid normalized headline in news proposal") from None
        if not title:
            raise ClusterProposalError("Invalid normalized headline in news proposal")
    return _Record(
        (item.source_id, item.article_id),
        item.publisher_group,
        item.language,
        item.content_sha256,
        value.canonical_url_sha256,
        value.revision,
        seen,
        available,
        published,
        recorded,
        value.metadata_approved,
        value.withdrawn,
        title,
    )


def _opaque(row: _Record, scope: ScopedNewsRevision) -> OpaqueNewsRevision:
    encoded = json.dumps(
        [scope.origin.value, scope.scope_id, *row.key],
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("ascii")
    return OpaqueNewsRevision(hashlib.sha256(encoded).hexdigest(), row.revision, row.content_sha256)


def _drops_decoration(longer: str, intact: str, decorators: frozenset[str]) -> bool:
    prefix, _, suffix = longer.partition(" ")
    if prefix.casefold() in decorators and suffix == intact:
        return True
    prefix, _, suffix = longer.rpartition(" ")
    return suffix.casefold() in decorators and prefix == intact


def _near(left: _Record, right: _Record) -> bool:
    decorators = _DECORATORS.get(left.language)
    if decorators is None or left.language is not right.language:
        return False
    a, b = left.normalized_title, right.normalized_title
    words_a, words_b = _WORD.findall(a.casefold()), _WORD.findall(b.casefold())
    if (
        max(len(words_a), len(words_b)) > _MAX_WORDS
        or min(len(set(words_a)), len(set(words_b))) < _MIN_SHARED_DISTINCT
    ):
        return False
    # Words only bound the strength/work; the evidence compares intact
    # normalized text. Punctuation, signs and numeric separators may be semantic.
    return a == b or _drops_decoration(a, b, decorators) or _drops_decoration(b, a, decorators)


def _basis(focal: _Record, candidate: _Record) -> DuplicateBasis | None:
    if focal.canonical_url_sha256 is not None and (
        focal.canonical_url_sha256 == candidate.canonical_url_sha256
    ):
        return DuplicateBasis.EXACT_CANONICAL
    # Display normalization is not lossless: it intentionally removes markup
    # delimiters and may erase the sign of a numeric comparison. Without
    # separately lossless content identity, neither text basis can safely
    # propose a numerical headline. The independent same-link hint remains.
    if any(
        char.isnumeric()
        for headline in (focal.normalized_title, candidate.normalized_title)
        for char in headline
    ):
        return None
    if focal.content_sha256 == candidate.content_sha256:
        return DuplicateBasis.EXACT_NORMALIZED_CONTENT
    return DuplicateBasis.NEAR_HEADLINE if _near(focal, candidate) else None


def _latest(rows: list[_Record]) -> _Record | None:
    highest = max(row.revision for row in rows)
    peers = {row for row in rows if row.revision == highest}
    if len(peers) != 1:
        return None
    selected = next(iter(peers))
    if any(row.revision < highest and row.recorded_at >= selected.recorded_at for row in rows):
        return None
    first_withdrawal = min((row.revision for row in rows if row.withdrawn), default=None)
    if first_withdrawal is not None and any(
        not row.withdrawn and row.revision > first_withdrawal for row in rows
    ):
        # A caller cannot turn the same logical article back into duplicate
        # evidence with a post-withdrawal row. No reauthorization protocol here.
        return None
    return selected


def propose_news_cluster(
    focal: ScopedNewsRevision,
    past_candidates: tuple[ScopedNewsRevision, ...],
    *,
    as_of: datetime,
) -> ClusterProposal:
    """Compare directly to at most 64 candidate revisions in a two-day event window.

    Recorded availability and event time are independent filters. Choose the
    latest known revision before interpreting its rights, withdrawal, or event
    window. A move, correction or withdrawal never revives older evidence.
    Multiple matches require explicit resolution, not transitive merging.
    """
    cutoff = _utc(as_of)
    _scoped(focal)
    if not isinstance(past_candidates, tuple) or len(past_candidates) > _MAX_CANDIDATES:
        raise ClusterProposalError("News proposal exceeds its candidate bound")
    focal_row = _known(focal, cutoff)
    if focal_row is None or not focal_row.approved or focal_row.withdrawn:
        return ClusterProposal(cutoff, ClusterProposalStatus.MISSING_FOCAL)

    known: defaultdict[tuple[str, str], list[_Record]] = defaultdict(list)
    known[focal_row.key].append(focal_row)
    for candidate in past_candidates:
        _scoped(candidate)
        if candidate.origin is not focal.origin or candidate.scope_id != focal.scope_id:
            continue
        row = _known(candidate, cutoff)
        if row is not None:
            known[row.key].append(row)

    latest_focal = _latest(known.pop(focal_row.key))
    if latest_focal is None:
        return ClusterProposal(cutoff, ClusterProposalStatus.AMBIGUOUS)
    if latest_focal != focal_row:
        return ClusterProposal(cutoff, ClusterProposalStatus.MISSING_FOCAL)

    identity = _opaque(focal_row, focal)
    matches: list[DuplicateEvidence] = []
    for versions in known.values():
        latest = _latest(versions)
        if latest is None:
            # There is no trustworthy current revision even if one peer looks similar.
            return ClusterProposal(cutoff, ClusterProposalStatus.AMBIGUOUS, identity)
        if (
            not latest.approved
            or latest.withdrawn
            or not timedelta() <= focal_row.event_at - latest.event_at <= _PAST_EVENT_WINDOW
        ):
            continue
        basis = _basis(focal_row, latest)
        if basis is not None:
            matches.append(
                DuplicateEvidence(
                    _opaque(latest, focal),
                    basis,
                    latest.publisher_group == focal_row.publisher_group,
                )
            )
    status = (
        ClusterProposalStatus.NO_MATCH
        if not matches
        else ClusterProposalStatus.DUPLICATE_CANDIDATE
        if len(matches) == 1
        else ClusterProposalStatus.AMBIGUOUS
    )
    return ClusterProposal(
        cutoff,
        status,
        identity,
        tuple(sorted(matches, key=lambda match: match.candidate.article_key_sha256)),
    )
