"""Common UTC range and signed keyset enforcement for private read projections."""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, Literal

from pydantic import Field

from deepnull.api.cursor import CursorCodec, CursorError, PageBoundary, PageScope, filter_digest
from deepnull.api.forecast_history import UTCQuery
from deepnull.api.schemas import DTO, DataMode
from deepnull.clock import as_utc

_PAGE_MAX: Final = 200
_MAX_RANGE: Final = timedelta(days=90)
_DEFAULT_RANGE: Final = timedelta(days=30)
type RefusalCode = Literal["INVALID_RANGE", "INVALID_CURSOR", "REPORT_LIMIT_EXCEEDED"]


class ReadRefused(ValueError):
    def __init__(self, code: RefusalCode) -> None:
        self.code = code
        super().__init__(code)


class DateQuery(DTO):
    from_at: UTCQuery | None = Field(
        default=None, alias="from", description="Inclusive UTC range start"
    )
    to_at: UTCQuery | None = Field(default=None, alias="to", description="Exclusive UTC range end")


def dates(query: DateQuery, cutoff: datetime) -> tuple[datetime, datetime]:
    try:
        until = as_utc(query.to_at) if query.to_at is not None else cutoff
        start = as_utc(query.from_at) if query.from_at is not None else until - _DEFAULT_RANGE
        if until > cutoff or not timedelta(0) < until - start <= _MAX_RANGE:
            raise ValueError
        return start, until
    except (ValueError, OverflowError):
        raise ReadRefused("INVALID_RANGE") from None


@dataclass(frozen=True, slots=True, kw_only=True)
class PageGate:
    scope: PageScope
    digest: str
    cutoff: datetime
    codec: CursorCodec | None
    after: PageBoundary | None

    @classmethod
    def open(
        cls,
        *,
        scope: PageScope,
        filters: DTO,
        data_mode: DataMode,
        cutoff: datetime,
        codec: CursorCodec | None,
        token: str | None,
        visibility: str,
    ) -> "PageGate":
        payload = {
            "filters": filters.model_dump(mode="json", by_alias=True),
            "data_mode": data_mode,
            "order": "timestamp_desc,id_desc",
            "visibility": visibility,
        }
        digest = filter_digest(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())
        after: PageBoundary | None = None
        if token is not None:
            if codec is None:
                raise ReadRefused("INVALID_CURSOR")
            try:
                after = codec.open(token, scope=scope, filters_sha256=digest, now=cutoff)
            except CursorError:
                raise ReadRefused("INVALID_CURSOR") from None
        return cls(scope=scope, digest=digest, cutoff=cutoff, codec=codec, after=after)

    def seal(self, boundary: PageBoundary) -> str:
        if self.codec is None:
            raise ValueError("Dedicated paging key is unavailable")
        return self.codec.seal(
            boundary, scope=self.scope, filters_sha256=self.digest, now=self.cutoff
        )


def bound_page(rows: object, maximum_rows: int) -> None:
    if not isinstance(rows, tuple) or len(rows) > maximum_rows or maximum_rows > _PAGE_MAX + 1:
        raise ValueError("Read port exceeded its result bound")
