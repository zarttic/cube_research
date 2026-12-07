"""Command-line entry points for the sand cube service."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import uvicorn

from .api import create_app
from .engine import CubeEngine


def _read_payload(value: str | None) -> dict:
    if value is None:
        return json.load(sys.stdin)
    path = Path(value)
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return json.loads(value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sandcube", description="DGGS cell-fact storage/compute service")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="run the internal HTTP API")
    serve.add_argument("--root", default=None)
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8101)

    for name in ("product", "slice", "scope"):
        command = sub.add_parser(name, help=f"register a {name}")
        command.add_argument("--root", default=None)
        command.add_argument("--json", default=None, help="JSON string or path; stdin when omitted")

    worker = sub.add_parser("worker", help="run a compute-node worker")
    worker.add_argument("--root", required=True)
    worker.add_argument("--host", default="0.0.0.0")
    worker.add_argument("--port", type=int, default=8201)
    worker.add_argument("--token", default=None)
    worker.add_argument("--node", default=None)

    stats = sub.add_parser("stats", help="materialise cell facts")
    stats.add_argument("--root", default=None)
    stats.add_argument("--json", default=None)

    export = sub.add_parser("export", help="write a research-compatible cube dataset")
    export.add_argument("--root", default=None)
    export.add_argument("--out", required=True)
    export.add_argument("--resolution", type=int, default=8)

    health = sub.add_parser("health", help="print catalog counts")
    health.add_argument("--root", default=None)

    args = parser.parse_args(argv)
    if args.command == "serve":
        app = create_app(args.root)
        uvicorn.run(app, host=args.host, port=args.port, log_level="info")
        return 0
    if args.command == "worker":
        from .worker import create_server

        server = create_server(args.root, args.host, args.port, args.token, args.node)
        print(f"sandcube worker on {args.host}:{args.port} root={args.root}", flush=True)
        with server:
            server.serve_forever()
        return 0
    engine = CubeEngine(args.root or str(Path.cwd() / "data" / "cube"))
    if args.command == "product":
        print(json.dumps(engine.register_product(_read_payload(args.json)), ensure_ascii=False, indent=2))
    elif args.command == "slice":
        print(json.dumps(engine.register_slice(_read_payload(args.json)), ensure_ascii=False, indent=2))
    elif args.command == "scope":
        print(json.dumps(engine.register_scope(_read_payload(args.json)), ensure_ascii=False, indent=2))
    elif args.command == "stats":
        print(json.dumps(engine.stats(_read_payload(args.json)), ensure_ascii=False, indent=2))
    elif args.command == "export":
        print(json.dumps(engine.export_dataset(args.out, args.resolution), ensure_ascii=False, indent=2))
    elif args.command == "health":
        print(json.dumps(engine.health(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
