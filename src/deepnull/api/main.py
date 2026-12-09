"""Private read API: liveness, DB readiness and the collect-only/fixture vertical slice."""

import logging
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, monotonic_ns
from typing import Annotated, Any, Literal
from urllib.parse import unquote_to_bytes
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.exceptions import HTTPException as StarletteHTTPException

from deepnull.api.access import Access
from deepnull.api.cursor import CursorCodec
from deepnull.api.evaluation_read import (
    EvaluationPage,
    EvaluationQuery,
    EvaluationReadPort,
    evaluation_page,
)
from deepnull.api.evidence_csv import (
    EvidenceJSONReport,
    ExportQuery,
    ExportReadPort,
    ExportRefused,
    export_from_port,
    validate_range,
)
from deepnull.api.forecast_history import (
    ForecastDetail,
    ForecastPage,
    ForecastQuery,
    ForecastReadPort,
    HistoryRequestError,
    forecast_details,
    forecast_page,
)
from deepnull.api.market import ObservedMarketReader, project, project_observed
from deepnull.api.models_read import ModelPage, ModelQuery, ModelReadPort, model_page
from deepnull.api.news_read import NewsLinkPolicy, NewsPage, NewsQuery, NewsReadPort, news_page
from deepnull.api.ops_metrics import PROMETHEUS_MEDIA_TYPE, ApiMetrics
from deepnull.api.read_paging import ReadRefused
from deepnull.api.schemas import (
    DataMode,
    Error,
    ErrorEnvelope,
    Health,
    LatestForecast,
    LatestMarket,
    MarketFilter,
    MarketStatus,
    TargetFilter,
)
from deepnull.api.series import (
    MarketSeries,
    SeriesQuery,
    SeriesReadPort,
    SeriesRequestError,
    market_series,
)
from deepnull.api.sources import (
    SourceFilter,
    SourceReadPort,
    Sources,
    database_source_port,
    load_source_port,
    source_response,
)

logger = logging.getLogger(__name__)
bearer = HTTPBearer(auto_error=False, scheme_name="PrivateBearer")
_messages = {
    400: ("INVALID_REQUEST", "Invalid request"),
    401: ("UNAUTHENTICATED", "A valid bearer token is required"),
    403: ("FORBIDDEN", "Insufficient permission"),
    404: ("NOT_FOUND", "Resource not found"),
    405: ("METHOD_NOT_ALLOWED", "Method not allowed"),
    414: ("QUERY_TOO_LARGE", "Query exceeds the allowed size"),
    422: ("INVALID_INPUT", "Request parameters are invalid"),
    429: ("RATE_LIMITED", "Read request limit reached"),
    500: ("INTERNAL_ERROR", "Request could not be completed"),
    503: ("UNAVAILABLE", "Read service unavailable"),
}


def _error(
    request: Request,
    status: int,
    headers: Mapping[str, str] | None = None,
    *,
    override: tuple[str, str] | None = None,
) -> JSONResponse:
    code, message = override or _messages.get(
        status, ("HTTP_ERROR", "Request could not be completed")
    )
    dto = ErrorEnvelope(
        error=Error(code=code, message=message, request_id=request.state.request_id)
    )
    return JSONResponse(dto.model_dump(mode="json"), status_code=status, headers=headers)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def create_app(
    *,
    ready: Callable[[], bool],
    fixture_reader: Callable[[], Sequence[Mapping[str, object]]] | None = None,
    fixture_mode: bool = False,
    observed_market_reader: ObservedMarketReader | None = None,
    source_reader: SourceReadPort | None = None,
    series_reader: SeriesReadPort | None = None,
    forecast_reader: ForecastReadPort | None = None,
    news_reader: NewsReadPort | None = None,
    evaluation_reader: EvaluationReadPort | None = None,
    model_reader: ModelReadPort | None = None,
    news_article_hosts: Mapping[str, frozenset[str]] | None = None,
    fixture_news_metadata_sources: frozenset[str] = frozenset(),
    export_reader: ExportReadPort | None = None,
    cursor_codec: CursorCodec | None = None,
    read_token: str | None = None,
    ops_token: str | None = None,
    clock: Callable[[], datetime] = _utcnow,
    shutdown: Callable[[], None] | None = None,
    requests_per_minute: int = 60,
    timer: Callable[[], float] = monotonic,
) -> FastAPI:
    """All external reads are injected. There is deliberately no publication/write port."""
    if fixture_mode and observed_market_reader is not None:
        raise ValueError("An observed market reader cannot run in fixture mode")
    if fixture_news_metadata_sources and not fixture_mode:
        raise ValueError("Fixture news cannot run in authentic mode")
    access = Access(read_token, ops_token, requests_per_minute, timer)
    metrics = ApiMetrics(timer=timer)
    data_mode: DataMode = "FIXTURE" if fixture_mode else "AUTHENTIC"
    link_policy = NewsLinkPolicy(
        news_article_hosts, metadata_only_fixture=fixture_news_metadata_sources
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if shutdown is not None:
                shutdown()

    app = FastAPI(
        title="DeepNull private read API",
        version="1.0.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def envelope(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        entered_at = monotonic_ns()
        request.state.request_id = str(uuid4())
        query: bytes = request.scope.get("query_string", b"")
        response: Response
        if len(query) > 2048:
            response = _error(request, 414)
        else:
            try:
                unquote_to_bytes(query).decode("utf-8", "strict")
            except UnicodeDecodeError:
                response = _error(request, 400)
            else:
                try:
                    response = await call_next(request)
                except Exception:
                    # Do not let a request input/credential or a storage DSN enter logs.
                    logger.error("Unhandled read error; request_id=%s", request.state.request_id)
                    response = _error(request, 500)
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        metrics.record_response(response.status_code, elapsed_ns=monotonic_ns() - entered_at)
        return response

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        return _error(request, exc.status_code, exc.headers)

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request: Request, _: RequestValidationError) -> JSONResponse:
        return _error(request, 422)

    @app.exception_handler(HistoryRequestError)
    async def invalid_history(request: Request, exc: HistoryRequestError) -> JSONResponse:
        message = (
            "Requested UTC range must be increasing, at most 90 days, and not in the future"
            if exc.code == "INVALID_RANGE"
            else "Invalid or expired cursor; repeat the previous response filters"
        )
        return _error(request, 400, override=(exc.code, message))

    @app.exception_handler(SeriesRequestError)
    async def invalid_series(request: Request, exc: SeriesRequestError) -> JSONResponse:
        message = (
            "Requested UTC range must be increasing, at most 90 days, and not in the future"
            if exc.code == "INVALID_RANGE"
            else "Series exceeds the point limit; narrow the range or request an available coarser native grid"
        )
        return _error(request, 400, override=(exc.code, message))

    @app.exception_handler(ReadRefused)
    async def invalid_report_read(request: Request, exc: ReadRefused) -> JSONResponse:
        messages = {
            "INVALID_RANGE": "Requested UTC range must be increasing, at most 90 days, and not in the future",
            "INVALID_CURSOR": "Invalid or expired cursor; repeat the previous response filters",
            "REPORT_LIMIT_EXCEEDED": "Narrow the report range or choose a bundle",
        }
        return _error(request, 400, override=(exc.code, messages[exc.code]))

    def authenticated(
        request: Request,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> Literal["read", "ops"]:
        if len(request.headers.getlist("authorization")) != 1:
            raise HTTPException(401, headers={"WWW-Authenticate": "Bearer"})
        return access.authorize(None if credentials is None else credentials.credentials)

    def check_ready() -> None:
        healthy = False
        if not fixture_mode or fixture_reader is not None:
            try:
                healthy = ready() is True
            except Exception:
                healthy = False
        metrics.record_readiness(healthy)
        if not healthy:
            raise HTTPException(503)

    def now() -> datetime:
        result = clock()
        if result.tzinfo is None or result.utcoffset() is None:
            raise HTTPException(503)
        return result.astimezone(UTC)

    @app.get("/health/live")
    def live() -> Health:
        return Health(status="live")

    @app.get("/health/ready", responses={503: {"model": ErrorEnvelope}})
    def readiness() -> Health:
        check_ready()
        return Health(status="ready")

    protected = APIRouter(
        dependencies=[Depends(authenticated)],
        responses={
            status: {"model": ErrorEnvelope} for status in (400, 401, 414, 422, 429, 500, 503)
        },
    )

    @protected.get("/openapi.json", include_in_schema=False)
    def openapi() -> dict[str, Any]:
        return app.openapi()

    @protected.get("/v1/status")
    def status(_: Annotated[TargetFilter, Query()]) -> MarketStatus:
        check_ready()
        return MarketStatus(
            server_time=now(),
            data_mode=data_mode,
            source_degradation=[
                "FIXTURE_ONLY"
                if fixture_mode
                else "LATEST_READ_UNVERIFIED"
                if observed_market_reader is not None
                else "NO_ADMITTED_SOURCE"
            ],
        )

    @protected.get("/v1/forecast/latest")
    def latest_forecast(_: Annotated[TargetFilter, Query()]) -> LatestForecast:
        check_ready()
        return LatestForecast(server_time=now(), data_mode=data_mode)

    @protected.get("/v1/market/latest")
    def latest_market(filters: Annotated[MarketFilter, Query()]) -> LatestMarket:
        check_ready()
        cutoff = now()
        try:
            if fixture_mode:
                if fixture_reader is None:
                    raise ValueError("fixture storage is unavailable")
                items = project(fixture_reader(), filters.assets, cutoff)
            else:
                items = project_observed(observed_market_reader, filters.assets, cutoff)
        except Exception:
            raise HTTPException(503) from None
        return LatestMarket(server_time=cutoff, data_mode=data_mode, items=items)

    @protected.get("/v1/market/series")
    def series(request: Request, query: Annotated[SeriesQuery, Query()]) -> MarketSeries:
        if len(request.query_params) != len(request.query_params.multi_items()):
            raise HTTPException(422)
        check_ready()
        cut = now()
        try:
            return market_series(query, cutoff=cut, data_mode=data_mode, port=series_reader)
        except SeriesRequestError:
            raise
        except Exception:
            raise HTTPException(503) from None

    @protected.get("/v1/sources")
    def sources(request: Request, filters: Annotated[SourceFilter, Query()]) -> Sources:
        if len(request.query_params.getlist("asset")) > 1:
            raise HTTPException(422)
        check_ready()
        cutoff = now()
        try:
            return source_response(
                source_reader, cutoff=cutoff, data_mode=data_mode, asset=filters.asset
            )
        except Exception:
            raise HTTPException(503) from None

    def _export_content(
        request: Request,
        query: ExportQuery,
        scope: Literal["read", "ops"],
        *,
        output: Literal["csv", "json"],
    ) -> bytes:
        if scope != "ops" or export_reader is None:
            raise HTTPException(403)
        if len(request.query_params) != len(request.query_params.multi_items()):
            raise HTTPException(422)
        check_ready()
        cutoff = now()
        try:
            validate_range(query.from_at, query.to_at, cutoff)
        except ExportRefused:
            raise HTTPException(400) from None
        try:
            return export_from_port(
                export_reader, query, data_mode=data_mode, cutoff=cutoff, output=output
            )
        except ExportRefused:
            raise HTTPException(403) from None
        except Exception:
            raise HTTPException(503) from None

    @protected.get(
        "/v1/exports/forecasts.csv",
        response_class=Response,
        responses={
            200: {"content": {"text/csv": {"schema": {"type": "string"}}}},
            403: {"model": ErrorEnvelope},
        },
    )
    def export_forecasts(
        request: Request,
        query: Annotated[ExportQuery, Query()],
        scope: Annotated[Literal["read", "ops"], Depends(authenticated)],
    ) -> Response:
        return Response(
            _export_content(request, query, scope, output="csv"),
            media_type="text/csv",
            headers={
                "Content-Disposition": 'attachment; filename="deepnull-forecast-evidence.csv"'
            },
        )

    @protected.get(
        "/v1/exports/forecasts.json",
        response_model=EvidenceJSONReport,
        responses={403: {"model": ErrorEnvelope}},
    )
    def export_forecasts_json(
        request: Request,
        query: Annotated[ExportQuery, Query()],
        scope: Annotated[Literal["read", "ops"], Depends(authenticated)],
    ) -> Response:
        return Response(
            _export_content(request, query, scope, output="json"),
            media_type="application/json",
            headers={
                "Content-Disposition": 'attachment; filename="deepnull-forecast-evidence.json"'
            },
        )

    @protected.get("/v1/forecasts")
    def archive_list(request: Request, query: Annotated[ForecastQuery, Query()]) -> ForecastPage:
        if len(request.query_params) != len(request.query_params.multi_items()):
            raise HTTPException(422)
        check_ready()
        cut = now()
        try:
            return forecast_page(
                query, cutoff=cut, data_mode=data_mode, codec=cursor_codec, port=forecast_reader
            )
        except HistoryRequestError:
            raise
        except Exception:
            raise HTTPException(503) from None

    @protected.get("/v1/forecasts/{forecast_id}", responses={404: {"model": ErrorEnvelope}})
    def archive_detail(forecast_id: UUID, request: Request) -> ForecastDetail:
        if request.query_params:
            raise HTTPException(422)
        check_ready()
        cut = now()
        try:
            result = forecast_details(
                forecast_id, cutoff=cut, data_mode=data_mode, port=forecast_reader
            )
        except Exception:
            raise HTTPException(503) from None
        if result is None:
            raise HTTPException(404)
        return result

    @protected.get("/v1/news")
    def news(request: Request, query: Annotated[NewsQuery, Query()]) -> NewsPage:
        if len(request.query_params) != len(request.query_params.multi_items()):
            raise HTTPException(422)
        check_ready()
        cut = now()
        try:
            return news_page(
                query,
                cutoff=cut,
                data_mode=data_mode,
                codec=cursor_codec,
                policy=link_policy,
                port=news_reader,
            )
        except ReadRefused:
            raise
        except Exception:
            raise HTTPException(503) from None

    @protected.get("/v1/evaluation")
    def evaluation_reports(
        request: Request, query: Annotated[EvaluationQuery, Query()]
    ) -> EvaluationPage:
        if len(request.query_params) != len(request.query_params.multi_items()):
            raise HTTPException(422)
        check_ready()
        cut = now()
        try:
            return evaluation_page(query, cutoff=cut, data_mode=data_mode, port=evaluation_reader)
        except ReadRefused:
            raise
        except Exception:
            raise HTTPException(503) from None

    @protected.get("/v1/models")
    def model_cards(request: Request, query: Annotated[ModelQuery, Query()]) -> ModelPage:
        if len(request.query_params) != len(request.query_params.multi_items()):
            raise HTTPException(422)
        check_ready()
        cut = now()
        try:
            return model_page(
                query, cutoff=cut, data_mode=data_mode, codec=cursor_codec, port=model_reader
            )
        except ReadRefused:
            raise
        except Exception:
            raise HTTPException(503) from None

    @protected.get(
        "/internal/metrics",
        response_class=Response,
        responses={
            200: {
                "description": "Process-local Prometheus metrics; readiness may be unobserved",
                "content": {"text/plain": {"schema": {"type": "string"}}},
            },
            403: {"model": ErrorEnvelope},
        },
    )
    def operator_metrics(
        request: Request,
        scope: Annotated[Literal["read", "ops"], Depends(authenticated)],
    ) -> Response:
        if scope != "ops":
            raise HTTPException(403)
        if request.scope.get("query_string", b""):
            raise HTTPException(422)
        return Response(metrics.exposition(), media_type=PROMETHEUS_MEDIA_TYPE)

    app.include_router(protected)
    return app


def _load_fixture_evaluation(ready: Callable[[], bool]) -> EvaluationReadPort | None:
    from deepnull.api.fixture_eval_port import fixture_evaluation_port
    from deepnull.storage.local_evidence import read_pinned_report

    path = os.environ.get("DEEPNULL_FIXTURE_EVALUATION_REPORT")
    digest = os.environ.get("DEEPNULL_FIXTURE_EVALUATION_SHA256")
    completed = os.environ.get("DEEPNULL_FIXTURE_EVALUATION_COMPLETED_AT")
    if not any((path, digest, completed)):
        return None
    if not path or not digest or not completed or ready() is not True:
        raise ValueError(
            "A migrated fixture reader and complete pinned evaluation metadata are required"
        )
    try:
        stamp = datetime.fromisoformat(completed)
        return fixture_evaluation_port(
            read_pinned_report(Path(path), digest), expected_sha256=digest, completed_at=stamp
        )
    except ValueError:
        raise ValueError("Unable to verify the configured private fixture evaluation") from None


def app_from_env() -> FastAPI:
    """Process composition root for uvicorn --factory deepnull.api.main:app_from_env."""
    from deepnull.api.fixture_export_port import fixture_export_port
    from deepnull.api.fixture_forecast_port import FixtureForecastReader
    from deepnull.api.fixture_news_port import FIXTURE_NEWS_SOURCES, fixture_news_port
    from deepnull.api.fixture_series_port import FixtureMarketSeriesReader
    from deepnull.config import load_deployment
    from deepnull.storage import is_api_ready, make_engine, read_fixture_latest

    settings = load_deployment(os.environ)
    read = settings.read_token.get_secret_value() if settings.read_token else None
    ops = settings.ops_token.get_secret_value() if settings.ops_token else None
    if settings.database_url is None:
        return create_app(
            ready=lambda: False,
            fixture_mode=settings.fixture_mode,
            read_token=read,
            ops_token=ops,
            requests_per_minute=settings.requests_per_minute,
        )
    cursor_key = os.environ.get("DEEPNULL_CURSOR_KEY") or None
    cursor_codec = None
    if cursor_key is not None:
        key_error = "A dedicated 32-byte forecast cursor key in hex is required"
        if not re.fullmatch(r"[a-fA-F0-9]{64}", cursor_key):
            raise ValueError(key_error)
        decoded_key = bytes.fromhex(cursor_key)
        if any(
            token is not None
            and (token.casefold() == cursor_key.casefold() or token.encode() == decoded_key)
            for token in (read, ops)
        ):
            raise ValueError(key_error)
        cursor_codec = CursorCodec(key=decoded_key)
    registry = os.environ.get("DEEPNULL_SOURCE_REGISTRY")
    catalog = load_source_port(Path(registry)) if registry and not settings.fixture_mode else None
    engine = make_engine(settings.database_url.get_secret_value())
    source_reader = database_source_port(
        engine, fixture_mode=settings.fixture_mode, catalog=catalog
    )

    def ready() -> bool:
        return is_api_ready(engine, fixture_mode=settings.fixture_mode)

    try:
        evaluation = _load_fixture_evaluation(ready) if settings.fixture_mode else None
        news = fixture_news_port() if settings.fixture_mode else None
    except Exception:
        engine.dispose()
        raise
    # Authentic quote reads remain disabled. No protected live receipt reader is wired.
    return create_app(
        ready=ready,
        fixture_mode=settings.fixture_mode,
        source_reader=source_reader,
        cursor_codec=cursor_codec,
        fixture_reader=(lambda: read_fixture_latest(engine)) if settings.fixture_mode else None,
        forecast_reader=FixtureForecastReader(engine) if settings.fixture_mode else None,
        export_reader=fixture_export_port(engine) if settings.fixture_mode and ops else None,
        series_reader=FixtureMarketSeriesReader(engine) if settings.fixture_mode else None,
        evaluation_reader=evaluation,
        news_reader=news,
        fixture_news_metadata_sources=FIXTURE_NEWS_SOURCES
        if settings.fixture_mode
        else frozenset(),
        read_token=read,
        ops_token=ops,
        requests_per_minute=settings.requests_per_minute,
        shutdown=engine.dispose,
    )
