"""Measure real worker-to-coordinator TIFF transfers over tunneled HTTP Range."""

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
from hashlib import file_digest, sha256
import json
from pathlib import Path
import shlex
import socket
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, perf_counter, sleep

import httpx
import rasterio
from rasterio.windows import Window

from sandcube.errors import CubeError
from sandcube.geo import cell_polygon, conservative_window


SSH = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
       "-o", "ConnectTimeout=8"]
WORKER = Path(__file__).with_name("profile_cog_http_range_worker.py")


@contextmanager
def worker_range(node, fixture, local_copy, directory):
    host = node["host"]
    remote = shlex.join(["timeout", "170", "python3", "-u", "-c", WORKER.read_text(),
                         fixture["path"]])
    with ExitStack() as stack:
        errors = stack.enter_context((directory / f"{node['name']}.stderr.log").open("xb"))
        with local_copy.open("xb") as output:
            copy = shlex.join(["cat", "--", fixture["path"]])
            subprocess.run([*SSH, host, copy], stdout=output, stderr=errors, check=True, timeout=110)
        http_log = directory / f"{node['name']}.http.jsonl"
        with http_log.open("xb") as output:
            server = stack.enter_context(subprocess.Popen(
                [*SSH, host, remote], stdin=subprocess.PIPE, stdout=output, stderr=errors,
            ))
        stack.callback(server.stdin.close)
        with http_log.open() as logs:
            deadline = monotonic() + 30
            while not (line := logs.readline()):
                if server.poll() is not None or monotonic() >= deadline:
                    raise TimeoutError(f"{host}: missing HTTP server handshake")
                sleep(0.05)
            handshake = json.loads(line)
        with local_copy.open("rb") as source:
            if file_digest(source, "sha256").hexdigest() != handshake["sha256"]:
                raise ValueError(f"{host}: remote and local TIFF differ")
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        tunnel = stack.enter_context(subprocess.Popen(
            [*SSH, "-o", "ExitOnForwardFailure=yes",
             "-L", f"127.0.0.1:{port}:127.0.0.1:{handshake['port']}",
             host, "sleep", "180"], stdout=subprocess.DEVNULL, stderr=errors,
        ))
        stack.callback(tunnel.terminate)
        probe = f"http://127.0.0.1:{port}/probe/image.tif"
        with httpx.Client(timeout=2, trust_env=False) as client:
            for attempt in range(40):
                try:
                    response = client.head(probe)
                    response.raise_for_status()
                    break
                except httpx.ConnectError:
                    if tunnel.poll() is not None or attempt == 39:
                        raise
                    sleep(0.1)
        yield port, handshake, http_log


def windows_for(src, cells):
    windows = []
    for cell in cells:
        try:
            window = conservative_window(cell_polygon(cell), str(src.crs), src.transform,
                                         src.width, src.height)
        except CubeError as error:
            if error.code != "CUBE_OUTSIDE_ASSET":
                raise
            continue
        if window not in windows:
            windows.append(window)
    if len(windows) < 3:
        raise ValueError("Too few covered H3 windows")
    return windows


def measure(uri, windows):
    digest = sha256()
    valid = 0
    before = perf_counter()
    with rasterio.open(uri) as src:
        for r0, c0, r1, c1 in windows:
            window = Window(c0, r0, c1 - c0, r1 - r0)
            value = src.read(1, window=window)
            mask = src.read_masks(1, window=window)
            digest.update(value.tobytes())
            digest.update(mask.tobytes())
            valid += int((mask != 0).sum())
    return {"wall_ms": (perf_counter() - before) * 1000,
            "sha256": digest.hexdigest(), "valid_pixels": valid}


def run_worker(node, case_inputs, directory, repeats):
    period = {"w13": "2019", "w14": "2020"}[node["name"]]
    asset = next(row for row in node["assets"] if row["period"] == period)
    rows = []
    with TemporaryDirectory(dir=directory) as tmp:
        local = Path(tmp) / "image.tif"
        with worker_range(node, asset, local, directory) as (port, server, http_log):
            with rasterio.open(local) as src:
                cases = {name: windows_for(src, case_inputs[name]) for name in ("sparse", "dense")}
                blocks = src.block_shapes[0]
            with (directory / f"{node['name']}.jsonl").open("x") as output:
                def emit(row):
                    print(json.dumps(row), file=output, flush=True)

                emit({"type": "fixture", "asset": asset, "server": server, "bands": 1,
                      "blocks": blocks, "cases": cases})
                for case, windows in cases.items():
                    reference = measure(str(local), windows)
                    if not reference["valid_pixels"]:
                        raise ValueError(f"{node['name']} {case}: only invalid pixels")
                    for repeat in range(repeats):
                        trial = f"{case}-{repeat}"
                        url = f"/vsicurl/http://127.0.0.1:{port}/{trial}/image.tif"
                        order = ("local", "range") if repeat % 2 == 0 else ("range", "local")
                        for arm in order:
                            uri = str(local) if arm == "local" else url
                            result = measure(uri, windows)
                            row = {"type": "trial", "node": node["name"], "case": case,
                                   "trial": trial, "arm": arm, "repeat": repeat, **result,
                                   "correct": result["sha256"] == reference["sha256"]}
                            emit(row)
                            rows.append(row)
                httpx.head(f"http://127.0.0.1:{port}/done/image.tif", trust_env=False, timeout=4).raise_for_status()
                deadline = monotonic() + 5
                with http_log.open() as events:
                    next(events)
                    while monotonic() < deadline:
                        line = events.readline()
                        if not line:
                            sleep(0.05)
                            continue
                        event = json.loads(line)
                        if event["trial"] == "done":
                            break
                        if event["trial"] != "probe":
                            rows.append(event)
                    else:
                        raise TimeoutError("HTTP log did not complete")
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    raw = args.manifest.read_bytes()
    manifest = json.loads(raw)
    cases = {row["name"]: row["cells"] for row in manifest["cases"]}
    args.out.mkdir()
    def run(node):
        with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR", GDAL_HTTP_MULTIRANGE="SERIAL",
                          VSI_CACHE="FALSE", GDAL_HTTP_TIMEOUT="10", GDAL_HTTP_PROXY=""):
            return run_worker(node, cases, args.out, args.repeats)

    with ThreadPoolExecutor(max_workers=2) as pool:
        node_rows = list(pool.map(run, manifest["nodes"]))
    summary = []
    for node, rows in zip(manifest["nodes"], node_rows, strict=True):
        metrics = defaultdict(list)
        for case in ("sparse", "dense"):
            trials = [r for r in rows if r["type"] == "trial" and r["case"] == case]
            for r in trials:
                if not r["correct"]:
                    raise ValueError(f"Image hash changed: {node['name']} {r['trial']}")
                metrics[case, r["arm"]].append(r["wall_ms"])
            transfers = [[r for r in rows if r["type"] == "http" and r["trial"] == t["trial"]
                          and r["method"] == "GET"] for t in trials if t["arm"] == "range"]
            if not all(group and all(r["status"] == 206 and r["payload_bytes"] == r["content_length"]
                                     for r in group) for group in transfers):
                raise ValueError(f"Missing, incomplete, or non-Range data: {node['name']} {case}")
            summary.append({"node": node["name"], "case": case, "pairs": len(transfers),
                            "local_ms_p50": median(metrics[case, "local"]),
                            "range_ms_p50": median(metrics[case, "range"]),
                            "range_gets_p50": median(len(group) for group in transfers),
                            "payload_bytes_p50": median(sum(r["payload_bytes"] for r in group)
                                                        for group in transfers)})
    with (args.out / "summary.json").open("x") as output:
        json.dump({"manifest_sha256": sha256(raw).hexdigest(),
                   "worker_sha256": sha256(WORKER.read_bytes()).hexdigest(),
                   "source_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
                   "gdal": rasterio.__gdal_version__, "python": sys.version.split()[0],
                   "summary": summary}, output, indent=2)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
