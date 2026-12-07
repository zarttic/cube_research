"""Compute-node worker: a tiny stdlib HTTP server over a local CubeEngine.

Only the endpoints needed by the coordinator are exposed. It deliberately
avoids FastAPI so a node can run with the research venv (numpy/rasterio/h3/
shapely/pyproj/pandas/pyarrow) without installing web extras.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from .engine import CubeEngine
from .errors import CubeError


def _layout_payload(engine: CubeEngine, layout_id: str) -> dict:
    layout = engine.catalog.get_layout(layout_id)
    if layout is None:
        raise CubeError("布局不存在。", status=404, code="CUBE_BAD_LAYOUT")
    return {
        "id": layout["id"], "crs": layout["crs"], "affine": list(layout["affine"]),
        "width": layout["width"], "height": layout["height"],
        "blockWidth": layout["blockWidth"], "blockHeight": layout["blockHeight"],
        "itemsize": layout["itemsize"], "bbox": list(layout["bbox"]),
        "footprintWkb": bytes(layout["footprintWkb"]).hex(),
    }


def create_server(root: str, host: str = "0.0.0.0", port: int = 8201,
                  token: str | None = None, node: str | None = None, *,
                  database_url: str | None = None) -> ThreadingHTTPServer:
    engine = CubeEngine(root, database_url=database_url)
    expected = token if token is not None else os.environ.get("SANDCUBE_TOKEN", "")
    node_name = node or os.environ.get("SANDCUBE_NODE") or socket.gethostname()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _send(self, status: int, body: dict) -> None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _authorized(self) -> bool:
            if not expected:
                return True
            scheme, _, supplied = self.headers.get("Authorization", "").partition(" ")
            return scheme.lower() == "bearer" and supplied.strip() == expected

        def _payload(self) -> dict:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b"{}"
            try:
                return json.loads(raw or b"{}")
            except ValueError as error:
                raise CubeError("请求体不是有效 JSON。", code="CUBE_BAD_JSON") from error

        def _handle(self, method: str) -> None:
            if not self._authorized():
                self._send(401, {"code": "UNAUTHORIZED", "message": "计算节点令牌无效。"})
                return
            path = self.path.split("?", 1)[0].rstrip("/")
            try:
                if method == "GET" and path in ("", "/health"):
                    data = engine.health()
                    data.update(node=node_name, host=socket.gethostname())
                    self._send(200, {"code": "OK", "data": data})
                    return
                payload = self._payload() if method == "POST" else {}
                if method == "POST" and path == "/v1/register/product":
                    data = engine.register_product(payload)
                elif method == "POST" and path == "/v1/register/slice":
                    data = engine.register_slice(payload)
                    slice_id = data["sliceId"]
                    row = engine.catalog.get_slice(slice_id)
                    if row is None:
                        raise CubeError("切片登记后不存在。", status=500, code="CUBE_INTERNAL")
                    data.update(sliceId=slice_id, period=row["period"],
                                bandMap=row["bandMap"], meta=row["meta"],
                                layout=_layout_payload(engine, row["layoutId"]))
                elif method == "POST" and path == "/v1/scopes":
                    data = engine.register_scope(payload)
                elif method == "POST" and path == "/v1/cells/stats":
                    data = engine.stats(payload)
                elif method == "POST" and path == "/v1/cells/series":
                    data = engine.series(payload)
                elif method == "POST" and path == "/v1/query/plan":
                    data = engine.plan(payload)
                elif method == "POST" and path == "/v1/zonal":
                    data = engine.zonal(payload)
                elif method == "POST" and path == "/v1/transitions":
                    data = engine.transition(payload)
                else:
                    self._send(404, {"code": "NOT_FOUND", "message": "接口不存在。"})
                    return
                self._send(200, {"code": "OK", "data": data})
            except CubeError as error:
                self._send(error.status, error.to_dict())
            except Exception as error:  # noqa: BLE001 - worker must not crash
                self._send(500, {"code": "CUBE_INTERNAL",
                                 "message": f"{type(error).__name__}: {error}"})

        def do_GET(self):
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

    class WorkerServer(ThreadingHTTPServer):
        def server_close(self):
            try:
                super().server_close()
            finally:
                engine.catalog.close()

    try:
        return WorkerServer((host, port), Handler)
    except BaseException:
        engine.catalog.close()
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sandcube-worker")
    parser.add_argument("--root", required=True)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8201)
    parser.add_argument("--token", default=None)
    parser.add_argument("--node", default=None)
    args = parser.parse_args(argv)
    server = create_server(args.root, args.host, args.port, args.token, args.node)
    print(f"sandcube worker node={args.node or socket.gethostname()} "
          f"root={args.root} on {args.host}:{args.port}", flush=True)
    with server:
        server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
