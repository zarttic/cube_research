"""Run platform HTTP code on three nodes without touching deployed catalogs.

Workers read existing COGs in place. All three PostgreSQL databases live in
one private cluster on the coordinator; worker DB sockets and loopback HTTP
ports are forwarded over SSH. Startup, tunnels, and resets are not timed.
"""

from contextlib import ExitStack, contextmanager
from hashlib import sha256
import inspect
import json
from pathlib import Path
import secrets
import shlex
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, perf_counter, sleep

import httpx
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
import uvicorn

from sandcube.api import create_app
from sandcube.distributed import DistributedCubeEngine
from sandcube.worker_client import WorkerClient


WORKER_ROOT = "/home/liyajun/projects/sandcube_worker"
PYTHON = {
    "10.136.1.13": "/home/liyajun/projects/cube_research/dggs_adaptive_access/.venv/bin/python",
    "10.136.1.14": WORKER_ROOT + "/.venv/bin/python",
}
SSH = ("ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
       "-o", "ConnectTimeout=8", "-o", "LogLevel=ERROR")
PLATFORM_MODULES = ("api", "catalog", "distributed", "engine", "geo", "storage", "worker", "worker_client")


def write_json(path, value):
    with path.open("x", encoding="utf-8") as output:
        json.dump(value, output, ensure_ascii=False, indent=2, allow_nan=False)
        output.write("\n")


def source_hashes():
    package = Path(inspect.getfile(DistributedCubeEngine)).parent
    return {f"{name}.py": sha256((package / f"{name}.py").read_bytes()).hexdigest()
            for name in PLATFORM_MODULES}


def remote_cmd(host, *command):
    return [*SSH, f"liyajun@{host}", shlex.join(command)]


def remote_python(host, source):
    return ("env", f"PYTHONPATH={WORKER_ROOT}/packages/sandcube/src:{WORKER_ROOT}/run/postgresql-python",
            "OPENBLAS_NUM_THREADS=1", "OMP_NUM_THREADS=1", PYTHON[host], "-B", "-c", source)


def call(client, path, payload):
    start = perf_counter()
    response = client.post(path, json=payload)
    elapsed = (perf_counter() - start) * 1000
    body = response.json()
    if response.is_error or body.get("code") != "OK":
        raise RuntimeError(f"{path} HTTP {response.status_code}: {body.get('code')} {body.get('message')}")
    return body["data"], elapsed, response.headers.get("x-request-id")


def asset_payload(asset, workers, product_id, slice_id=None, replace=False):
    return {"productId": product_id, "sliceId": slice_id or asset["id"],
            "period": asset["period"], "uri": asset["path"], "worker": workers[asset["host"]],
            "digest": "fast", "replace": replace}


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def stop_process(process):
    if process.stdin is not None and not process.stdin.closed:
        process.stdin.close()
    try:
        process.wait(timeout=8)
    except subprocess.TimeoutExpired:
        process.terminate()
        try:
            process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


WORKER_BOOT = '''
import json
from pathlib import Path
import sys
from threading import Thread
from sandcube.worker import create_server

settings = json.loads(sys.stdin.readline())
root = Path(settings.pop("root"))
try:
    with create_server(str(root), host="127.0.0.1", **settings) as service:
        thread = Thread(target=service.serve_forever)
        thread.start()
        try:
            print("READY", flush=True)
            sys.stdin.read()
        finally:
            service.shutdown()
            thread.join()
finally:
    if root.is_dir():
        root.rmdir()
'''


class Cluster:
    """Private PostgreSQL cluster and disposable workers using the deployed source."""

    def __init__(self, out, pg_bin):
        self.out = out
        self.pg_bin = pg_bin
        self.token = secrets.token_urlsafe(24)
        self.workers = {}

    def __enter__(self):
        with ExitStack() as stack:
            self.root = Path(stack.enter_context(TemporaryDirectory(prefix="cube-lab-", dir="/tmp")))
            self.data = self.root / "db"
            self.version = self.pg("initdb", "--version", capture=True).strip()
            self.pg("initdb", "-D", self.data, "-A", "trust", "--no-locale", "-E", "UTF8")
            self.start_pg()
            stack.callback(self.stop_pg)
            self.dsn = make_conninfo(host=self.root, dbname="postgres", connect_timeout=5)
            self.worker_dsn = {}
            with psycopg.connect(self.dsn, autocommit=True) as db:
                for index, host in enumerate(PYTHON, 1):
                    name = f"worker_{index}"
                    db.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
                    self.worker_dsn[host] = make_conninfo(self.dsn, dbname=name)
                    stack.enter_context(self.start_worker(host, index, name))
            self._cleanup = stack.pop_all()
        return self

    def __exit__(self, *exc):
        return self._cleanup.__exit__(*exc)

    def pg(self, command, *args, capture=False):
        if capture:
            return subprocess.check_output([self.pg_bin / command, *args], text=True, timeout=30)
        with (self.out / "postgres.log").open("a", encoding="utf-8") as log:
            subprocess.run([self.pg_bin / command, *args], stdout=log, stderr=log,
                           check=True, timeout=30)

    def start_pg(self):
        self.pg("pg_ctl", "-D", self.data, "-l", (self.out / "postgres.server.log").resolve(),
                "-o", f"-h '' -k {self.root}", "-w", "start")

    def stop_pg(self, mode="fast"):
        self.pg("pg_ctl", "-D", self.data, "-m", mode, "-w", "stop")

    @contextmanager
    def start_worker(self, host, index, name):
        with (self.out / f"worker-{index}.log").open("a+", encoding="utf-8") as log:
            remote_dir = subprocess.run(remote_cmd(host, "mktemp", "-d", "/tmp/cube-lab-XXXXXXXX"),
                                        check=True, timeout=20, text=True, capture_output=True).stdout.strip()
            socket_name = ".s.PGSQL.5432"
            try:
                remote_port, local_port = free_port(), free_port()
                forward = f"{remote_dir}/{socket_name}:{self.root}/{socket_name}"
                cmd = [*SSH, "-o", "ExitOnForwardFailure=yes",
                       "-R", forward, "-L", f"127.0.0.1:{local_port}:127.0.0.1:{remote_port}",
                       f"liyajun@{host}", shlex.join(remote_python(host, WORKER_BOOT))]
                process = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=log,
                                           stderr=subprocess.STDOUT, text=True)
                url = f"http://127.0.0.1:{local_port}"
                try:
                    settings = {"root": f"{remote_dir}/cube", "port": remote_port,
                                "token": self.token, "node": host,
                                "database_url": make_conninfo(host=remote_dir, dbname=name,
                                                              user=psycopg.conninfo.conninfo_to_dict(self.dsn).get("user", "liyajun"),
                                                              connect_timeout=5)}
                    process.stdin.write(json.dumps(settings) + "\n")
                    process.stdin.flush()
                    worker = WorkerClient(url, token=self.token, timeout=1)
                    try:
                        deadline = monotonic() + 20
                        while True:
                            try:
                                health = worker.health()
                                break
                            except Exception:
                                if process.poll() is not None or monotonic() >= deadline:
                                    raise RuntimeError(f"Isolated worker {host} failed; see {log.name}") from None
                                sleep(0.1)
                    finally:
                        worker.close()
                    if health["node"] != host or any(health["counts"].values()):
                        raise RuntimeError(f"Worker {host} did not start with an empty isolated catalog")
                    self.workers[host] = url
                    yield
                finally:
                    stop_process(process)
            finally:
                subprocess.run(remote_cmd(host, "rm", "-f", f"{remote_dir}/{socket_name}"), check=True,
                               timeout=15, stdout=log, stderr=log)
                subprocess.run(remote_cmd(host, "rmdir", remote_dir), check=True, timeout=15,
                               stdout=log, stderr=log)

    def reset(self):
        for dsn in (self.dsn, *self.worker_dsn.values()):
            with psycopg.connect(dsn) as db:
                for table in ("facts", "windows", "slices", "layouts", "scopes", "products", "runs"):
                    if db.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0] is not None:
                        db.execute(sql.SQL("DELETE FROM {}").format(sql.Identifier(table)))

    @contextmanager
    def coordinator(self, out, *, engine_factory=None):
        factory = engine_factory or (lambda root, dsn, token: DistributedCubeEngine(
            root, database_url=dsn, worker_token=token))
        with socket.socket() as sock, ExitStack() as stack:
            sock.bind(("127.0.0.1", 0))
            engine = factory(self.root / "cube", self.dsn, self.token)
            stack.callback(engine.catalog.close)
            app = create_app(engine=engine, token=self.token)
            server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="warning"))
            thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            try:
                deadline = monotonic() + 15
                while not server.started:
                    if not thread.is_alive() or monotonic() >= deadline:
                        raise RuntimeError(f"Isolated coordinator failed to start: {out}")
                    sleep(0.025)
                client = stack.enter_context(httpx.Client(
                    base_url=f"http://127.0.0.1:{sock.getsockname()[1]}", timeout=120, trust_env=False,
                    headers={"Authorization": f"Bearer {self.token}"}))
                client.get("/health").raise_for_status()
                yield client
            finally:
                server.should_exit = True
                thread.join(timeout=15)
                if thread.is_alive():
                    raise RuntimeError("Isolated coordinator did not stop")


def runtime():
    import h3
    import rasterio
    import shapely

    return {"python": sys.version.split()[0], "gdal": rasterio.__gdal_version__,
            "h3": h3.__version__, "shapely": shapely.__version__}
