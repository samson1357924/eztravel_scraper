"""Same-origin HTTP adapter. Startup opens existing state, never a worker."""

import argparse
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
import logging
from pathlib import Path
from threading import Lock
from typing import Annotated, get_args

from fastapi import APIRouter, Depends, FastAPI, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.security import APIKeyCookie
from fastapi.staticfiles import StaticFiles
from pydantic import AwareDatetime, BaseModel, BeforeValidator
from starlette.exceptions import HTTPException

from . import catalog_policy, catalog_retention, dto, enrichment_jobs, expansion_jobs, stops
from .catalog_read import StaleCatalog
import request_ledger
from .auth import Auth, AuthError, validate_bind
from .contracts import CreateTaskSpec, FareScope, PreservedSettingsError, iso_date
from .store import FlightFilterConflict, JitterMigrationRequired, PromotionMigrationRequired, ScheduleConflict
from .services import ChannelTestCooldown, Conflict, MonitorService, NotFound

PREFIX = "/api/v1"
Limit = Annotated[int, Query(ge=1, le=500)]
# 121 UTC buckets (latest + 120 prior months) * 2 extrema * N sources.
_TREND_LIMIT = len(get_args(dto.Source)) * 121 * 2
assert _TREND_LIMIT <= 500
Offset = Annotated[int, Query(ge=0, le=2**63 - 1)]
Version = Annotated[int | None, Query(gt=0)]
Day = Annotated[date, BeforeValidator(iso_date)]
Since = Annotated[AwareDatetime, BeforeValidator(lambda s: datetime.fromisoformat(s))]
Filter = Annotated[str | None, Query(min_length=1, max_length=64)]
ERRORS = {
    code: {"model": dto.ErrorResponse}
    for code in (400, 401, 403, 404, 405, 409, 411, 413, 415, 422, 429, 500, 503)
}
# FastAPI otherwise picks up different HTTPStatus phrases across Python versions.
ERRORS[413]["description"] = "Request Entity Too Large"
ERRORS[422]["description"] = "Unprocessable Entity"


def _error(status: int, code: str, message: str):
    return JSONResponse({"error": {"code": code, "message": message}}, status)


def _http_error(status):
    code, message = {
        404: ("not_found", "找不到指定的資源。"),
        405: ("method_not_allowed", "不支援此操作。"),
        411: ("length_required", "請提供請求內容長度。"),
        413: ("too_large", "請求內容過大。"),
        415: ("content_type", "請使用 JSON。"),
        422: ("invalid_input", "請檢查欄位、格式及日期範圍。"),
    }.get(status, ("bad_request", "無法處理請求。"))
    return _error(status, code, message)


class AdminRoute(APIRoute):
    """Authorize every management operation before FastAPI decodes its body."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Auth.require checks this before body parsing, outside FastAPI's
        # dependency validation. Document the same requirement for clients.
        if self.methods - {"GET", "HEAD"}:
            self.openapi_extra = {
                **(self.openapi_extra or {}),
                "parameters": [
                    {
                        "in": "header",
                        "name": "X-CSRF-Token",
                        "required": True,
                        "schema": {"type": "string"},
                    }
                ],
            }

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def authorized(request):
            request.state.csrf = await run_in_threadpool(
                request.app.state.auth.require, request
            )
            return await handler(request)

        return authorized


class SPA(StaticFiles):
    async def get_response(self, path, scope):
        parts = Path(path).parts
        if parts and (parts[0] == "api" or any(p.startswith(".") for p in parts)):
            raise HTTPException(404)
        if not parts or (parts[0] != "assets" and not Path(path).suffix):
            path = "index.html"
        return await super().get_response(path, scope)


def _check_body(request):
    # Same-origin browser JSON has a known length. Bound it before decoding
    # (including unauthenticated login); no streaming uploads are accepted.
    length = request.headers.get("content-length", "0")
    if "transfer-encoding" in request.headers:
        return _http_error(411)
    if not length.isdecimal() or len(length) > 8 or int(length) > 65536:
        return _http_error(413)
    if (
        int(length)
        and request.headers.get("content-type", "").partition(";")[0].strip().lower()
        != "application/json"
    ):
        return _http_error(415)


async def _respond(request: Request, call_next):
    try:
        if request.url.path.startswith("/api/"):
            error = _check_body(request)
            if error:
                return error
        return await call_next(request)
    except AuthError as exc:
        return _error(exc.status_code, exc.code, exc.message)
    except JitterMigrationRequired:
        return _error(503, "jitter_migration_required", "請先將資料庫升級至 0018 或更新版本，再使用自訂排程偏移或請求延遲。")
    except PromotionMigrationRequired:
        return _error(503, "promotion_migration_required", "請先將資料庫升級至 0017 或更新版本，再使用促銷排程。")
    except NotFound:
        return _http_error(404)
    except Conflict:
        return _error(409, "conflict", "任務版本已變更或仍在執行，請重新整理。")
    except ChannelTestCooldown:
        return _error(429, "test_cooldown", "同一管道的測試通知需間隔至少一分鐘。")
    except ValueError:
        return _http_error(422)
    except Exception as exc:
        # Validation and database exceptions can contain request bodies or paths.
        logging.getLogger(__name__).error("API failure (%s)", type(exc).__name__)
        return _error(500, "internal", "服務發生錯誤。")


class Readiness(BaseModel):
    ok: bool


def create_app(
    data_dir: Path, *, public_origin: str | None = None, dist: Path | None = None
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app):
        app.state.auth = Auth(data_dir, public_origin)
        app.state.monitor = MonitorService(data_dir)
        if dist is not None:
            root = dist.resolve()
            if (
                data_dir.resolve().is_relative_to(root)
                or root.is_relative_to(data_dir.resolve())
                or not (root / "index.html").resolve().is_relative_to(root)
                or not (root / "index.html").is_file()
            ):
                raise ValueError("請指定獨立且含 index.html 的前端建置目錄。")
        yield

    app = FastAPI(
        title="ezTravel Monitor",
        version="1.0.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )

    @app.middleware("http")
    async def respond(request, call_next):
        response = await _respond(request, call_next)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; object-src 'none'; "
            "base-uri 'none'; form-action 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:"
        )
        return response

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        return _http_error(exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return _http_error(422)

    @app.get("/healthz")
    def alive() -> dto.OK:
        return dto.OK(ok=True)

    # Never allow slow SQLite probes to occupy the entire request thread pool.
    probe = Lock()

    @app.get("/readyz", responses={503: {"model": Readiness}})
    def ready(request: Request, response: Response) -> Readiness:
        state = request.app.state
        ok = False
        if probe.acquire(blocking=False):
            try:
                ok = state.monitor.schema_ready() and state.auth.ready()
            finally:
                probe.release()
        if not ok:
            response.status_code = 503
        return Readiness(ok=ok)

    @app.post(PREFIX + "/login", responses=ERRORS)
    def login(request: Request, response: Response, body: dto.Login) -> dto.Session:
        csrf = request.app.state.auth.login(
            request, response, body.password.get_secret_value()
        )
        return dto.Session(csrf=csrf)

    cookie = APIKeyCookie(
        name="__Host-eztravel_session" if public_origin else "eztravel_session",
        auto_error=False,
        description=(
            "Origin-bound HttpOnly session. HTTPS uses __Host-eztravel_session, "
            "localhost HTTP uses eztravel_session."
        ),
    )
    routes = APIRouter(
        prefix=PREFIX,
        route_class=AdminRoute,
        dependencies=[Depends(cookie)],
        responses=ERRORS,
    )

    def monitor(request: Request) -> MonitorService:
        return request.app.state.monitor

    Service = Annotated[MonitorService, Depends(monitor)]

    @routes.get("/session")
    def session(request: Request) -> dto.Session:
        return dto.Session(csrf=request.state.csrf)

    @routes.post("/logout")
    def logout(request: Request, response: Response) -> dto.OK:
        request.app.state.auth.logout(request, response)
        return dto.OK(ok=True)

    @routes.get("/health", response_model=dto.Health)
    def health(service: Service, task_id: str | None = None):
        return service.health(task_id)

    @app.exception_handler(catalog_retention.RetentionBusy)
    async def retention_busy(request, exc):
        return _error(
            503,
            "catalog_retention_busy",
            "資料庫忙碌。若正在清理，本批可能已部分完成。請稍後重新讀取設定、核對已清理的清單並重新預覽。",
        )

    @app.exception_handler(catalog_retention.RetentionStorageError)
    async def retention_storage_error(request, exc):
        return _error(
            503,
            "catalog_retention_storage",
            "儲存裝置異常，部分操作可能已完成。請暫停清理，檢查磁碟空間、權限與備份，並核對已完成的變更。",
        )

    @app.exception_handler(catalog_retention.RetentionBlocked)
    async def retention_blocked(request, exc):
        logging.getLogger(__name__).error(
            "Catalog retention blocked (%s, observation_id=%s)",
            exc.reason,
            exc.observation_id or "-",
        )
        location = f"代碼：{exc.reason}" + (
            f"，觀測 ID：{exc.observation_id}" if exc.observation_id else ""
        )
        return _error(
            503,
            "catalog_retention_blocked",
            f"偵測到異常或無法核對的資料庫資料（{location}），已停止清理。請勿重試，並檢查資料庫完整性與已驗證的備份。",
        )

    @routes.get("/catalog-retention", response_model=dto.CatalogRetention)
    def retention_status(service: Service):
        with catalog_retention.database_errors(), service.engine.connect() as conn:
            conn.exec_driver_sql("BEGIN")
            policy = catalog_policy.read_policy(conn)
            cap = catalog_policy.capacity(service, datetime.now(UTC), conn=conn)
        return {"policy": policy, "capacity": cap}

    @routes.put("/catalog-retention", response_model=dto.CatalogPolicy)
    def update_retention(body: dto.CatalogPolicyUpdate, service: Service):
        try:
            with catalog_retention.database_errors():
                return catalog_policy.update_policy(service, **body.model_dump())
        except Conflict:
            return _error(409, "retention_conflict", "保留設定已變更，請重新讀取。")

    @routes.post("/catalog-retention/preview", response_model=dto.CatalogPreview)
    def preview_retention(service: Service):
        return catalog_retention.preview(service, datetime.now(UTC))

    @routes.post("/catalog-retention/prune", response_model=dto.CatalogPruned)
    def prune_catalogs(body: dto.CatalogPrune, service: Service):
        try:
            return catalog_retention.prune(
                service, datetime.now(UTC), **body.model_dump(exclude={"confirm"})
            )
        except Conflict:
            return _error(409, "retention_conflict", "設定或清理範圍已變更，請重新預覽。")

    @routes.get("/stop", response_model=stops.Status)
    def stop_status(service: Service):
        try:
            return stops.report(service.path.parent)
        except (ValueError, OSError, TypeError, KeyError, OverflowError, RecursionError):
            return _error(503, "stop_unavailable", "無法讀取停查狀態與操作紀錄。")

    @routes.post("/stop/release", response_model=dto.OK)
    def release_stop(body: stops.Release, service: Service):
        try:
            stops.release(service.path.parent, body)
        except stops.Refused as exc:
            if exc.args[0] == "busy":
                return _error(409, "stop_busy", "查價程序忙碌中，需等本輪結束後才能解除。")
            message = {
                "changed": "停查狀態已變更，請重新確認。",
                "unconfirmed": "請先確認服務方允許存取。",
                "backup_failed": "備份驗證失敗，維持停查。",
            }.get(exc.args[0], "等待期尚未結束或限制無法安全解除。")
            return _error(409, "stop_conflict", message)
        except (ValueError, OSError, TypeError, KeyError, OverflowError, RecursionError):
            return _error(503, "stop_unavailable", "無法確認操作結果，查價可能已恢復。請重新讀取停查狀態與操作紀錄。")
        return dto.OK(ok=True)

    @routes.get("/budget", response_model=dto.BudgetPolicy)
    def budget(service: Service):
        try:
            return service.budget_policy()
        except (OSError, ValueError):
            return _error(503, "budget_unavailable", "請求額度設定無法驗證，已停止新增查價。")

    @routes.put("/budget", response_model=dto.BudgetPolicy)
    def update_budget(body: dto.BudgetUpdate, service: Service):
        try:
            return service.update_budget_policy(body.model_dump())
        except request_ledger.PolicyConflict:
            return _error(409, "budget_conflict", "請求額度設定已變更，請重新讀取後再試。")
        except (OSError, ValueError):
            return _error(503, "budget_unavailable", "無法確認請求額度是否已更新，請重新讀取設定與用量。")


    simulation_lock = Lock()

    @routes.post(
        "/tasks/{id}/notification-simulation", response_model=dto.NotificationSimulation
    )
    def notification_simulation(
        id: str, body: dto.NotificationSimulationRequest, service: Service
    ):
        """Replay local rounds completed in [start, end) over at most 366 UTC days.

        Cold start with empty rule history and automatic observation reset at
        start. Explicit observe_until remains absolute. Hits simulate decisions
        without delivery. Truncated results cover only a prefix of the interval.
        """
        if not simulation_lock.acquire(blocking=False):
            return _error(503, "simulation_busy", "通知模擬進行中，請稍後再試。")
        try:
            return service.notification_simulation(
                id, body.version, body.spec, body.start, body.end
            )
        finally:
            simulation_lock.release()

    @routes.post("/promotion-preview", response_model=dto.PromotionPreview)
    def promotion_preview(body: dto.PromotionPreviewRequest, service: Service):
        try:
            return service.promotion_preview(body.spec, body.task_id, body.version)
        except PreservedSettingsError:
            return _http_error(422)

    @routes.get("/tasks", response_model=list[dto.TaskListItem])
    def tasks(service: Service, limit: Limit = 50, offset: Offset = 0):
        return service.list_tasks(limit, offset, include_latest=True)

    @routes.get("/tasks/{id}", response_model=dto.Task)
    def task(id: str, service: Service):
        return service.get_task(id)

    @routes.post("/tasks", response_model=dto.Task)
    def create_task(spec: CreateTaskSpec, service: Service):
        return service.create_task(spec.for_creation(), datetime.now(UTC))

    @routes.put("/tasks/{id}", response_model=dto.Task)
    def update_task(id: str, body: dto.TaskUpdate, service: Service):
        options = {}
        if "expected_next_run_at" in body.model_fields_set:
            options["expected_next_run_at"] = body.expected_next_run_at
        try:
            return service.update_task(
                id, body.spec, body.version, datetime.now(UTC), **options
            )
        except PreservedSettingsError:
            return _http_error(422)
        except FlightFilterConflict as exc:
            message = {
                "omitted": "關閉已啟用的航程、保留轉機、跨來源或即時日曆（live_calendar）選項時，須明確傳入 false。停用自訂規則請明確傳入 rules=null。",
                "pending": "仍有待評估的紀錄、待送通知或觀察期結束報表，請稍後再變更航程範圍。",
                "active": "任務正在排隊或執行，暫時無法變更直飛或跨來源最低價設定。",
                "history": "任務已有執行紀錄或比價基準，請複製為新任務再變更設定。",
                "paired": "此任務已配對回程，請先解除配對或複製為新任務。",
            }[exc.reason]
            return _error(409, f"flight_filter_{exc.reason}", message)
        except ScheduleConflict:
            return _error(
                409, "schedule_conflict", "排程已變更，請重新確認下次執行時間。"
            )

    @routes.delete("/tasks/{id}")
    def delete_task(
        id: str, version: Annotated[int, Query(gt=0)], service: Service
    ) -> dto.OK:
        service.delete_task(id, version)
        return dto.OK(ok=True)

    @routes.post("/tasks/{id}/runs", response_model=dto.Run)
    def enqueue(id: str, service: Service, version: Version = None):
        try:
            return service.enqueue(id, datetime.now(UTC), version=version)
        except Conflict:
            return _error(
                409,
                "conflict",
                "任務版本已變更、仍在執行，或出發日皆已過期，請重新整理並確認日期。",
            )

    @routes.post("/runs/{id}/cancel", response_model=dto.Run)
    def cancel(id: str, service: Service):
        return service.cancel(id, datetime.now(UTC))

    @routes.get("/runs", response_model=list[dto.Run])
    def runs(
        service: Service, task_id: Filter = None, limit: Limit = 50, offset: Offset = 0
    ):
        return service.list_runs(task_id, limit, offset)

    @routes.get("/runs/{id}", response_model=dto.Run)
    def run(id: str, service: Service):
        return service.get_run(id)

    @routes.get("/tasks/{id}/fare-scopes", response_model=dto.FareScopes)
    def fare_scopes(id: str, service: Service, version: Version = None):
        return service.fare_scopes(id, version=version)

    @routes.get("/tasks/{id}/calendar", response_model=list[dto.CalendarRow])
    def calendar(
        id: str, start: Day, end: Day, service: Service, version: Version = None,
        scope: FareScope | None = None,
    ):
        return service.calendar(id, start, end, version=version, scope=scope)

    @routes.get("/tasks/{id}/calendar-status", response_model=dto.CalendarStatus)
    def calendar_status(id: str, service: Service, version: Version = None):
        try:
            return service.calendar_status(id, version=version)
        except OSError:
            return _error(
                503, "calendar_unavailable", "日曆忙碌或無法讀取，請核對匯入檔後再試。"
            )

    @routes.get("/tasks/{id}/offers", response_model=dto.OfferComparison)
    def offers(
        id: str,
        service: Service,
        run_id: Annotated[str, Query(min_length=1, max_length=64)],
        departure_date: Day,
        version: Version = None,
        scope: FareScope | None = None,
    ):
        return service.offers(id, run_id, departure_date, version=version, scope=scope)

    @routes.get("/tasks/{id}/fare-catalog", response_model=dto.FareCatalogPage)
    def fare_catalog(
        id: str,
        service: Service,
        run_id: Annotated[str, Query(min_length=1, max_length=64)],
        departure_date: Day,
        version: Version = None,
        source: dto.Source | None = None,
        kind: dto.CatalogKind | None = None,
        scope: Annotated[
            FareScope | None,
            Query(
                description=(
                    "Optional history scope for compatible legacy runs and filtering multi-scope catalogs. "
                    "Read-only; does not relax expansion eligibility."
                ),
            ),
        ] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        offset: Annotated[
            int,
            Query(
                ge=0,
                le=2**63 - 1,
                description="Page offset. Any offset > 0 requires the snapshot returned from offset=0.",
            ),
        ] = 0,
        snapshot: Annotated[
            str | None,
            Query(
                pattern="^[0-9a-f]{64}$",
                description=(
                    "Snapshot token returned by offset=0. Required whenever offset > 0; "
                    "any supplied snapshot (including at offset=0) is validated and returns "
                    "409 catalog_snapshot_changed when stale or missing."
                ),
            ),
        ] = None,
    ):
        """Browse stored list candidates by price, source and ordinal. No comparison or enrichment."""
        try:
            return service.fare_catalog(
                id, run_id, departure_date, version=version, source=source,
                kind=kind, scope=scope, limit=limit, offset=offset, snapshot=snapshot,
            )
        except StaleCatalog:
            return _error(409, "catalog_snapshot_changed", "報價清單已變更，請重新讀取。")
        except OSError:
            return _error(503, "catalog_unavailable", "無法驗證已保存的報價清單。")

    def expansion_response(service, task_id, request, *, enqueue):
        try:
            return service.fare_expansion(task_id, request, enqueue=enqueue)
        except expansion_jobs.QueueFull:
            return _error(429, "expansion_queue_full", "票價展開佇列已滿，請稍候再試。")
        except Conflict:
            return _error(409, "expansion_conflict", "請確認任務版本、補查設定、票價完整性與時效。")
        except OSError:
            return _error(503, "expansion_unavailable", "票價展開佇列無法使用。")

    @routes.get("/tasks/{id}/fare-expansion", response_model=expansion_jobs.Job | None)
    def fare_expansion_status(id: str, service: Service, query: Annotated[dto.ExpansionQuery, Query()]):
        return expansion_response(service, id, query, enqueue=False)

    @routes.post("/tasks/{id}/fare-expansion", response_model=expansion_jobs.Job)
    def request_fare_expansion(id: str, service: Service, body: dto.ExpansionRequest):
        return expansion_response(service, id, body, enqueue=True)

    @routes.get("/tasks/{id}/enrichment", response_model=dto.EnrichmentJob | None)
    def enrichment_status(
        id: str,
        service: Service,
        run_id: Annotated[str, Query(pattern="^[0-9a-f]{32}$")],
        departure_date: Day,
        version: Annotated[int, Query(gt=0, lt=2**63)],
    ):
        try:
            return service.enrichment(id, run_id, departure_date, version)
        except OSError:
            return _error(503, "enrichment_unavailable", "無法讀取購票條件補查狀態。")

    @routes.post("/tasks/{id}/enrichment", response_model=dto.EnrichmentJob)
    def request_enrichment(
        id: str,
        service: Service,
        run_id: Annotated[str, Query(pattern="^[0-9a-f]{32}$")],
        departure_date: Day,
        version: Annotated[int, Query(gt=0, lt=2**63)],
    ):
        try:
            return service.enrichment(id, run_id, departure_date, version, enqueue=True)
        except enrichment_jobs.QueueFull:
            return _error(429, "enrichment_queue_full", "補查佇列已滿，請稍候再試。")
        except Conflict:
            return _error(409, "enrichment_conflict", "請確認任務版本、手動補查設定、票價完整性與時效後再試。")
        except OSError:
            return _error(503, "enrichment_unavailable", "購票條件補查佇列無法使用。")

    @routes.get("/tasks/{id}/reliability", response_model=dto.Reliability)
    def reliability(
        id: str,
        start: Since,
        end: Since,
        service: Service,
        departure_date: Day | None = None,
        source: dto.Source | None = None,
        retry_timeouts: bool | None = None,
        scope: FareScope | None = None,
        version: Version = None,
    ):
        """Detail list observations by run creation time [start, end), up to 31 days."""
        return service.reliability(
            id, start, end, departure_date, source, retry_timeouts, version=version, scope=scope
        )

    @routes.get("/tasks/{id}/prices", response_model=list[dto.Price])
    def prices(
        id: str,
        service: Service,
        start: Day | None = None,
        end: Day | None = None,
        observed_since: Since | None = None,
        source: dto.Source | None = None,
        limit: Limit = 50,
        offset: Offset = 0,
        version: Version = None,
        scope: FareScope | None = None,
    ):
        return service.prices(
            id,
            start,
            end,
            source,
            limit,
            offset,
            version=version,
            scope=scope,
            observed_since=observed_since,
        )

    @routes.get("/tasks/{id}/price-trend", response_model=list[dto.Price])
    def price_trend(
        id: str,
        departure_date: Day,
        service: Service,
        source: dto.Source | None = None,
        version: Version = None,
        scope: FareScope | None = None,
    ):
        return service.prices(
            id,
            departure_date,
            departure_date,
            source,
            _TREND_LIMIT,
            0,
            version=version,
            scope=scope,
            trend=True,
        )

    @routes.get("/events", response_model=list[dto.Event])
    def events(
        service: Service, task_id: Filter = None, limit: Limit = 50, offset: Offset = 0
    ):
        return service.list_events(task_id, limit, offset, include_deliveries=True)

    @routes.post("/deliveries/{id}/recover", response_model=dto.Delivery)
    def recover_delivery(id: str, body: dto.DeliveryRecovery, service: Service):
        try:
            return service.request_recovery(id)
        except Conflict:
            return _error(
                409, "conflict", "目前無法補送，請核對投遞狀態、時效與收件設定。"
            )

    @routes.get("/channels", response_model=list[dto.Channel])
    def channels(service: Service):
        return service.channel_summary()

    @routes.put("/channels/{channel}")
    def configure_channel(
        channel: dto.ChannelName, body: dto.ChannelUpdate, service: Service
    ) -> dto.OK:
        values = None
        if body.values is not None:
            values = {k: v.get_secret_value() for k, v in body.values.items()}
        service.configure_channel(channel, body.enabled, values)
        return dto.OK(ok=True)

    @routes.post("/channels/{channel}/test")
    def test_channel(channel: dto.ChannelName, service: Service) -> dto.OK:
        service.queue_channel_test(channel)
        return dto.OK(ok=True)

    app.include_router(routes)
    if dist is not None:
        app.mount("/", SPA(directory=dist, check_dir=False))
    return app


def main(argv=None):
    import uvicorn

    parser = argparse.ArgumentParser(description="機票監控管理服務")
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=8000, type=int)
    parser.add_argument("--public-origin")
    parser.add_argument(
        "--container-loopback",
        action="store_true",
        help="僅供隔離容器內使用，主機只可發布至 127.0.0.1。",
    )
    parser.add_argument("--dist", type=Path)
    args = parser.parse_args(argv)
    try:
        validate_bind(
            args.host, args.public_origin, container_loopback=args.container_loopback
        )
    except ValueError as exc:
        parser.error(str(exc))
    app = create_app(args.data_dir, public_origin=args.public_origin, dist=args.dist)
    uvicorn.run(
        app, host=args.host, port=args.port, proxy_headers=False, access_log=False
    )


if __name__ == "__main__":
    main()
