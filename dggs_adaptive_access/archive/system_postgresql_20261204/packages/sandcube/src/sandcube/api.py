"""Internal HTTP API for the sand cube service.

The platform API is the public gateway (auth, RBAC, dataset visibility); this
service is an internal compute/storage endpoint. Set ``SANDCUBE_TOKEN`` to
require a shared bearer token.
"""

from __future__ import annotations

import os
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .distributed import DistributedCubeEngine
from .engine import CubeEngine
from .errors import CubeError


def _envelope(data: Any, status: int = 200) -> JSONResponse:
    return JSONResponse({"code": "OK", "data": data}, status_code=status)


def _request_id(request: Request) -> str:
    return getattr(request.state, "request_id", None) or f"req_{uuid.uuid4().hex[:16]}"


def create_app(root: str | Path | None = None, *, token: str | None = None,
               engine: CubeEngine | None = None) -> FastAPI:
    root = root or os.environ.get("SANDCUBE_ROOT") or str(Path.cwd() / "data" / "cube")
    owns_engine = engine is None

    @asynccontextmanager
    async def lifespan(application):
        nonlocal engine
        if owns_engine:
            engine = DistributedCubeEngine(root)
            application.state.engine = engine
        try:
            yield
        finally:
            if owns_engine:
                engine.catalog.close()
                engine = None
                application.state.engine = None

    app = FastAPI(title="sandcube", version="0.1.0", lifespan=lifespan)
    app.state.engine = engine
    expected = token if token is not None else os.environ.get("SANDCUBE_TOKEN", "")

    @app.middleware("http")
    async def authenticate(request: Request, call_next):
        request.state.request_id = f"req_{uuid.uuid4().hex[:16]}"
        if expected and request.url.path != "/health":
            header = request.headers.get("authorization", "")
            scheme, _, supplied = header.partition(" ")
            if scheme.lower() != "bearer" or supplied.strip() != expected:
                return JSONResponse({"code": "UNAUTHORIZED", "message": "格网底座令牌无效。",
                                     "requestId": _request_id(request)}, status_code=401)
        response = await call_next(request)
        response.headers["x-request-id"] = _request_id(request)
        return response

    @app.exception_handler(CubeError)
    async def cube_error(request: Request, error: CubeError):
        return JSONResponse({**error.to_dict(), "requestId": _request_id(request)},
                            status_code=error.status)

    @app.exception_handler(Exception)
    async def unexpected(request: Request, error: Exception):
        return JSONResponse({"code": "CUBE_INTERNAL", "message": f"{type(error).__name__}: {error}",
                             "requestId": _request_id(request)}, status_code=500)

    @app.get("/health")
    def health():
        return _envelope({**engine.health(), "root": str(engine.root)})

    @app.get("/v1/products")
    def products():
        return _envelope({"items": engine.catalog.list_products()})

    @app.post("/v1/products")
    def put_product(payload: dict):
        return _envelope(engine.register_product(payload), 201)

    @app.post("/v1/slices")
    def put_slice(payload: dict):
        return _envelope(engine.register_slice(payload), 201)

    @app.post("/v1/scopes")
    def put_scope(payload: dict):
        return _envelope(engine.register_scope(payload), 201)

    @app.post("/v1/query/plan")
    def plan(payload: dict):
        return _envelope(engine.plan(payload))

    @app.post("/v1/coverage/series")
    def coverage(payload: dict):
        return _envelope(engine.coverage_series(payload))

    @app.post("/v1/cells/stats")
    def stats(payload: dict):
        return _envelope(engine.stats(payload))

    @app.post("/v1/cells/series")
    def series(payload: dict):
        return _envelope(engine.series(payload))

    @app.post("/v1/zonal")
    def zonal(payload: dict):
        return _envelope(engine.zonal(payload))

    @app.post("/v1/transitions")
    def transitions(payload: dict):
        return _envelope(engine.transition(payload))

    @app.post("/v1/export")
    def export(payload: dict):
        directory = payload.get("directory")
        if not isinstance(directory, str) or not directory:
            raise CubeError("必须提供导出目录。", code="CUBE_BAD_EXPORT")
        return _envelope(engine.export_dataset(directory, int(payload.get("resolution", 8))))

    return app


app = create_app()
