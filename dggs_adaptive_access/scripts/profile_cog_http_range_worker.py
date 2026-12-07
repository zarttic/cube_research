"""Serve one frozen TIFF over loopback and report HTTP payload bytes."""

from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import sys
from threading import Thread
from time import perf_counter


path = Path(sys.argv[1])
size = path.stat().st_size


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def respond(self, send_body):
        requested = re.fullmatch(r"/([a-z0-9-]+)/image\.tif", self.path)
        if not requested:
            self.send_error(404)
            return
        start, end = 0, size - 1
        header = self.headers.get("Range")
        if header:
            match = re.fullmatch(r"bytes=(\d+)-(\d*)", header)
            if not match:
                self.send_error(416)
                return
            start = int(match[1])
            end = min(int(match[2]), end) if match[2] else end
            if start > end:
                self.send_error(416)
                return
        status = 206 if header else 200
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", "image/tiff")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if header:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        sent = 0
        started = perf_counter()
        if send_body:
            try:
                with path.open("rb") as source:
                    source.seek(start)
                    while sent < length:
                        chunk = source.read(min(length - sent, 64 * 1024))
                        if not chunk:
                            break
                        sent += self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
        print(json.dumps({
            "type": "http", "trial": requested[1], "method": self.command, "status": status,
            "offset": start, "payload_bytes": sent, "content_length": length,
            "body_send_ms": (perf_counter() - started) * 1000,
        }), flush=True)

    def do_GET(self):
        self.respond(True)

    def do_HEAD(self):
        self.respond(False)


with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
    digest = sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    def wait_for_stop():
        sys.stdin.buffer.read(1)
        server.shutdown()

    print(json.dumps({"type": "server", "port": server.server_port, "size": size,
                      "sha256": digest.hexdigest()}), flush=True)
    Thread(target=wait_for_stop, daemon=True).start()
    server.serve_forever()
