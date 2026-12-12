import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError, OperationalError

from .cloud import auth, delivery, enrollment, events, jobs, repertoire, reports, team
from .cloud.providers import Providers
from .cloud.staging import clean_inputs
from .cloud.worker import Worker
from .common import Problem, require, token, uid
from .config import Settings
from .db import database, schema_head, tx
from .media import Objects
from .station import catalog, driver, install, player, queue, sync

log = logging.getLogger(__name__)


async def repeat(stop, callback, interval):
    while not stop.is_set():
        try:
            await asyncio.to_thread(callback)
        except Exception as exc:
            log.error("%s: %s", callback.__name__, type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            pass


def check_schema(state):
    for target in ("station", "cloud"):
        engine = getattr(state, target)
        if engine is not None:
            table = "alembic_" + target
            with tx(engine, read=True) as db:
                require(
                    inspect(db.conn).has_table(table)
                    and db.value("SELECT version_num FROM " + table) == schema_head(target),
                    "MIGRATIONS_REQUIRED",
                    503,
                )


@asynccontextmanager
async def lifespan(app):
    state = app.state
    cfg = state.cfg
    await asyncio.to_thread(check_schema, state)
    stop = asyncio.Event()
    tasks = []
    if cfg.demo:
        from .demo import seed_cloud, seed_shift

        await asyncio.to_thread(seed_cloud, app)
        if not await asyncio.to_thread(state.sync.sync, True):
            raise RuntimeError("Demo station bootstrap failed")
        await asyncio.to_thread(seed_shift, app)
        await asyncio.to_thread(state.sync.sync, True)
    if state.sync:
        tasks.append(asyncio.create_task(repeat(stop, state.sync.sync, cfg.sync_seconds)))
        tasks.append(
            asyncio.create_task(repeat(stop, state.sync.refresh_if_busy, cfg.sync_seconds / 2))
        )
    if state.worker and cfg.worker:
        tasks.append(asyncio.create_task(repeat(stop, state.worker.tick, 0.5)))
        tasks.append(
            asyncio.create_task(repeat(stop, lambda: clean_inputs(state.cloud, state.objects), 15))
        )
    try:
        yield
    finally:
        stop.set()
        await asyncio.gather(*tasks)
        if state.cloud is not None:
            state.providers.client.close()
            state.cloud.dispose()
        if state.station is not None:
            state.station.dispose()


def create_app(cfg: Settings | None = None):
    cfg = cfg or Settings(demo=False)
    if (
        cfg.mode != "cloud"
        and not cfg.demo
        and (len(cfg.station_key) < 32 or len(cfg.driver_key) < 16)
    ):
        raise ValueError("Configure BIS_STATION_KEY and BIS_DRIVER_KEY before starting the station")
    if cfg.mode == "station" and not cfg.upstream:
        raise ValueError("BIS_UPSTREAM required")
    app = FastAPI(title="БИС · Караоке", version="1.0", lifespan=lifespan)
    state = app.state
    state.cfg = cfg
    state.cloud = state.station = state.worker = state.sync = None
    if cfg.mode != "station":
        state.cloud = database(cfg, "cloud")
        state.objects = Objects(cfg)
        state.providers = Providers(cfg)
        state.worker = Worker(app)
        state.dummy_hash = auth.hash_password.hash(token())
        for module in (auth, team, enrollment, repertoire, jobs, delivery, events, reports):
            app.include_router(
                module.router, prefix="/cloud/v1", tags=[module.__name__.split(".")[-1]]
            )
    if cfg.mode != "cloud":
        state.station = database(cfg, "station")
        state.sync = sync.Replicator(app)
        for module in (sync, queue, catalog, player, driver, install):
            app.include_router(
                module.router, prefix="/local/v1", tags=[module.__name__.split(".")[-1]]
            )

    @app.middleware("http")
    async def guard(request: Request, call_next):
        request.state.trace = uid("C-")
        path = request.url.path
        if (
            request.method not in ("GET", "HEAD", "OPTIONS")
            and request.headers.get("sec-fetch-site") == "cross-site"
        ):
            return Problem(403, "ACCESS_DENIED").response(request)
        if path.startswith(("/cloud/", "/local/")) and request.method in ("POST", "PUT", "PATCH"):
            size = request.headers.get("content-length", "0")
            limit = (
                cfg.max_upload_mb
                if path == "/cloud/v1/jobs"
                else cfg.audio_limit_mb + 3
                if path.endswith(("/supply", "/direct"))
                else 3
            )
            if "content-length" not in request.headers and request.headers.get("transfer-encoding"):
                return Problem(411, "LENGTH_REQUIRED").response(request)
            if not size.isdecimal() or len(size) > 12 or int(size) > limit * 1024 * 1024 + 16384:
                return Problem(413, "FILE_TOO_LARGE").response(request)
        response = await call_next(request)
        response.headers["X-Correlation-ID"] = request.state.trace
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        if not path.startswith("/assets/"):
            response.headers["Cache-Control"] = "private, no-store"
        return response

    @app.exception_handler(Problem)
    async def problem(request, exc):
        return exc.response(request)

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        path = request.url.path
        if "/catalog/" in path:
            error = Problem(400, "INVALID_QUERY")
        elif "/local/v1/" in path:
            error = Problem(
                400,
                "TABLE_REQUIRED"
                if any(item["loc"][-1] == "table_ref" for item in exc.errors() if item["loc"])
                else "INVALID_INPUT",
            )
        else:
            error = Problem(422, "INVALID_INPUT")
        return error.response(request)

    @app.exception_handler(IntegrityError)
    async def conflict(request, exc):
        return Problem(409, "DATA_CONFLICT").response(request)

    @app.exception_handler(OperationalError)
    async def unavailable(request, exc):
        return Problem(
            503,
            "WRITE_UNAVAILABLE"
            if request.url.path.startswith("/local/")
            else "SERVICE_UNAVAILABLE",
        ).response(request)

    @app.get("/health")
    def health():
        check_schema(state)
        return {"ok": True, "mode": cfg.mode, "demo": cfg.demo}

    @app.get("/cloud/v1/demo/sample")
    def sample(request: Request):
        require(cfg.demo and state.cloud is not None)
        with auth.cloud(request, *auth.PREP):
            return FileResponse(
                cfg.data / "sample.mp3", media_type="audio/mpeg", filename="bis-sample.mp3"
            )

    if cfg.static:
        root = cfg.static.resolve()
        app.mount("/assets", StaticFiles(directory=root / "assets"), name="assets")

        @app.get("/{path:path}", include_in_schema=False)
        def spa(path: str):
            require(not path.startswith(("local/", "cloud/")))
            if path in ("favicon.svg", "sw.js", "manifest.webmanifest") and (root / path).is_file():
                return FileResponse(root / path)
            return FileResponse(root / "index.html")

    return app
