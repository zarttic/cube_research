"""Two-node distributed execution: partitioned asset store + coordinator/worker.

Architecture
------------
* assets are physically partitioned by scene across the two nodes;
* the coordinator (node13) keeps the catalog and plans every query;
* owned assets are read from the local partition; non-owned assets are read by
  the remote worker over HTTP (one batched RPC per asset/plan);
* Ours' planner receives a network term (per-RPC latency + bytes) for remote
  groups, so block de-dup vs window merging is decided with transfer cost.

This is deliberately a small, reproducible coordinator/worker, not Ray/Dask:
the research object is block/network-aware access planning, and a framework
would add scheduling noise to the measurements.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import struct
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .blocks import block_window, window_blocks
from .core import Asset, Request, WindowT, ensure_dir, load_assets_csv, read_json, sha256_json, win_area, write_json
from .methods import _grp_plans
from .planner import ClassModels, CostModel, Plan, plan_group, plan_group_v2
from .reader import Reader


# --------------------------------------------------------------------------- #
# catalog & partitioning
# --------------------------------------------------------------------------- #
def dist_dir(cfg: dict[str, Any]) -> Path:
    return Path(cfg["_root"]) / cfg["distributed"]["dir"]


def assign_owners(assets: list[Asset], nodes: list[str]) -> dict[str, str]:
    """Assign whole scenes to nodes (keeps block/asset locality, avoids split files)."""
    scenes = sorted({a.scene or a.asset_id.split("_")[0] for a in assets})
    owner_by_scene = {s: nodes[i % len(nodes)] for i, s in enumerate(scenes)}
    return {a.asset_id: owner_by_scene[a.scene or a.asset_id.split("_")[0]] for a in assets}


def prepare(cfg: dict[str, Any]) -> dict[str, Any]:
    root = Path(cfg["_root"])
    assets = load_assets_csv(root / cfg["data"]["inventory_dir"] / "assets.csv")
    nodes = list(cfg["distributed"]["node_names"])
    owners = assign_owners(assets, nodes)
    out = ensure_dir(dist_dir(cfg))
    catalog: dict[str, Any] = {
        "nodes": nodes,
        "ownership": {n: sorted(a for a, o in owners.items() if o == n) for n in nodes},
        "assets": {},
    }
    by_id = {a.asset_id: a for a in assets}
    for aid, owner in sorted(owners.items()):
        a = by_id[aid]
        catalog["assets"][aid] = {
            "owner": owner,
            "rel": Path(a.uri).name,
            "size": a.file_size,
            "dtype": a.dtype,
            "width": a.width,
            "height": a.height,
            "block": [a.block_height, a.block_width],
            "crs": a.crs,
        }
    write_json(out / "catalog.json", catalog)
    # local partition: hardlink (same filesystem) or copy owned assets
    local = socket.gethostname()
    part = ensure_dir(out / local / "cog")
    owned = []
    for aid in catalog["ownership"].get(local, []):
        a = by_id[aid]
        dst = part / Path(a.uri).name
        if not dst.exists():
            try:
                os.link(a.uri, dst)
            except OSError:
                shutil.copy2(a.uri, dst)
        owned.append(a)
    # metadata subset for this node (URIs point at the partition)
    rows = []
    for a in owned:
        d = a.to_row()
        d["uri"] = str(part / Path(a.uri).name)
        rows.append(d)
    if rows:
        save = Path(out / local / "assets.csv")
        save.parent.mkdir(parents=True, exist_ok=True)
        import csv
        with open(save, "w", newline="", encoding="utf-8") as fh:
            wr = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            wr.writeheader()
            wr.writerows(rows)
    summary = {
        "local_node": local,
        "nodes": nodes,
        "assets_per_node": {n: len(catalog["ownership"].get(n, [])) for n in nodes},
        "catalog_sha256": sha256_json(catalog),
        "partition_dir": str(part),
    }
    write_json(out / "prepare_summary.json", summary)
    return summary


# --------------------------------------------------------------------------- #
# worker protocol
# --------------------------------------------------------------------------- #
def _pack_response(header: dict[str, Any], arrays: list[np.ndarray]) -> bytes:
    hb = json.dumps(header).encode()
    return struct.pack(">I", len(hb)) + hb + b"".join(a.tobytes() for a in arrays)


def _unpack_response(raw: bytes) -> tuple[dict[str, Any], dict[int, np.ndarray]]:
    n = struct.unpack(">I", raw[:4])[0]
    header = json.loads(raw[4:4 + n])
    body = raw[4 + n:]
    dtype = np.dtype(header["dtype"])
    out: dict[int, np.ndarray] = {}
    for it in header["items"]:
        arr = np.frombuffer(body, dtype=dtype, count=int(np.prod(it["shape"])), offset=it["offset"])
        out[int(it["id"])] = arr.reshape(it["shape"])
    return header, out


class _WorkerHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "DGGSAAWorker/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:  # keep worker log clean
        return

    def _assets(self) -> dict[str, Asset]:
        return self.server.assets  # type: ignore[attr-defined]

    def _reader(self) -> Reader:
        return self.server.reader  # type: ignore[attr-defined]

    def do_GET(self) -> None:  # health
        if self.path.rstrip("/") in ("/health", "/"):
            body = json.dumps({
                "ok": True,
                "node": socket.gethostname(),
                "assets": len(self._assets()),
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_error(404)

    def do_POST(self) -> None:
        path = self.path.rstrip("/")
        if path not in ("/read", "/read_b6r"):
            self.send_error(404)
            return
        n = int(self.headers.get("Content-Length", "0"))
        req = json.loads(self.rfile.read(n).decode())
        aid = req["asset_id"]
        asset = self._assets().get(aid)
        if asset is None:
            body = json.dumps({"error": f"asset not owned by this worker: {aid}"}).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        band = int(req.get("band", 1))
        units = req.get("units", [])
        requests = req.get("requests", [])
        t0 = time.perf_counter()
        arrays: list[np.ndarray] = []
        items = []
        offset = 0
        with self.server.lock:  # type: ignore[attr-defined]
            reader = self._reader()
            before = (reader.stats.read_calls, reader.stats.pixels_read, reader.stats.bytes_read,
                      reader.stats.open_ms, reader.stats.read_ms)
            if path == "/read_b6r":
                block_arrays = {}
                for u in units:
                    block = tuple(u["block"])
                    block_arrays[block] = self._reader().read(asset, tuple(u["window"]), band)
                dtype = (next(iter(block_arrays.values())).dtype
                         if block_arrays else np.dtype(asset.dtype))
                for r in requests:
                    w = tuple(r["window"])
                    shape = (w[2] - w[0], w[3] - w[1])
                    dst = np.zeros(shape, dtype=dtype)
                    for b in window_blocks(w, asset.block_width, asset.block_height):
                        arr = block_arrays.get(b)
                        if arr is None:
                            continue
                        bw = block_window(b, asset)
                        r0 = max(w[0], bw[0]); c0 = max(w[1], bw[1])
                        r1 = min(w[2], bw[2]); c1 = min(w[3], bw[3])
                        if r1 <= r0 or c1 <= c0:
                            continue
                        dst[r0 - w[0]:r1 - w[0], c0 - w[1]:c1 - w[1]] = \
                            arr[r0 - bw[0]:r1 - bw[0], c0 - bw[1]:c1 - bw[1]]
                    arr = np.ascontiguousarray(dst)
                    arrays.append(arr)
                    nb = int(arr.nbytes)
                    items.append({"id": int(r["id"]), "shape": list(arr.shape),
                                  "offset": offset, "nbytes": nb})
                    offset += nb
            else:
                for u in units:
                    arr = reader.read(asset, tuple(u["window"]), band)
                    arr = np.ascontiguousarray(arr)
                    arrays.append(arr)
                    nb = int(arr.nbytes)
                    items.append({"id": int(u["id"]), "shape": list(arr.shape),
                                  "offset": offset, "nbytes": nb})
                    offset += nb
            after = (reader.stats.read_calls, reader.stats.pixels_read, reader.stats.bytes_read,
                     reader.stats.open_ms, reader.stats.read_ms)
        header = {
            "dtype": str(arrays[0].dtype) if arrays else asset.dtype,
            "items": items,
            "read_calls": after[0] - before[0],
            "pixels": after[1] - before[1],
            "bytes": after[2] - before[2],
            "open_ms": after[3] - before[3],
            "read_ms": after[4] - before[4],
            "wall_ms": (time.perf_counter() - t0) * 1e3,
            "node": socket.gethostname(),
        }
        raw = _pack_response(header, arrays)
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def serve_worker(cfg: dict[str, Any], port: int | None = None) -> None:
    assets_path = dist_dir(cfg) / socket.gethostname() / "assets.csv"
    if not assets_path.exists():
        raise FileNotFoundError(f"{assets_path} missing; run dist-prepare on this node first")
    assets_list = load_assets_csv(assets_path)
    assets = {a.asset_id: a for a in assets_list}
    cache_mib = int(cfg["distributed"].get("cache_mib", 32))
    reader = Reader(assets, cache_mib=cache_mib, threads=int(cfg["distributed"].get("threads", 1)))
    reader.__enter__()
    # warm handles/block cache so the first measured method does not pay all opens
    for _a in assets.values():
        try:
            reader.read(_a, (0, 0, 1, 1))
        except Exception:
            pass
    port = int(port or cfg["distributed"]["port"])
    httpd = ThreadingHTTPServer(("0.0.0.0", port), _WorkerHandler)
    httpd.assets = assets  # type: ignore[attr-defined]
    httpd.reader = reader  # type: ignore[attr-defined]
    httpd.lock = threading.Lock()  # type: ignore[attr-defined]
    print(f"worker {socket.gethostname()} serving {len(assets)} assets on :{port}", flush=True)
    try:
        httpd.serve_forever()
    finally:
        reader.__exit__(None, None, None)


# --------------------------------------------------------------------------- #
# coordinator
# --------------------------------------------------------------------------- #
@dataclass
class DistStats:
    local_read_calls: int = 0
    local_pixels: int = 0
    local_read_ms: float = 0.0
    local_open_ms: float = 0.0
    remote_calls: int = 0
    remote_units: int = 0
    remote_bytes: int = 0
    remote_rpc_ms: float = 0.0
    worker_read_ms: float = 0.0
    worker_pixels: int = 0


class DistExecutor:
    def __init__(self, cfg: dict[str, Any], assets: list[Asset], catalog: dict[str, Any],
                 model: CostModel | ClassModels) -> None:
        self.cfg = cfg
        self.assets = {a.asset_id: a for a in assets}
        self.catalog = catalog
        self.model = model
        self.local_node = socket.gethostname()
        root = Path(cfg["_root"])
        local_ids = set(catalog["ownership"].get(self.local_node, []))
        local_assets = {}
        part = dist_dir(cfg) / self.local_node / "cog"
        for aid in local_ids:
            a = self.assets[aid]
            d = a.to_row()
            d["uri"] = str(part / Path(a.uri).name)
            local_assets[aid] = Asset.from_row(d)
        self.local_assets = local_assets
        self.reader = Reader(local_assets,
                             cache_mib=int(cfg["distributed"].get("cache_mib", 32)),
                             threads=int(cfg["distributed"].get("threads", 1)))
        self.reader.__enter__()
        for _a in local_assets.values():
            try:
                self.reader.read(_a, (0, 0, 1, 1))
            except Exception:
                pass
        self.url = cfg["distributed"].get("worker_url", "").rstrip("/")
        self.worker_urls = {k: v.rstrip("/") for k, v in
                            cfg["distributed"].get("worker_urls", {}).items()}
        self.stats = DistStats()
        self.budget = int(cfg["execution"].get("memory_budget_mib", 256)) * 2**20
        self.net_rtt_ms = float(cfg["distributed"].get("net_rtt_ms", 0.3))
        mbps = float(cfg["distributed"].get("net_mb_per_s", 100.0))
        self.net_ms_per_byte = (1e-3 / mbps) if mbps > 0 else 0.0
        self.net_call_ms = float(cfg["distributed"].get("net_call_ms", 0.0))

    def close(self) -> None:
        self.reader.__exit__(None, None, None)

    # ------------------------------------------------------------------ read
    def _read_local(self, aid: str, windows: list[WindowT], band: int) -> dict[int, np.ndarray]:
        a = self.local_assets[aid]
        out = {}
        for i, w in enumerate(windows):
            out[i] = self.reader.read(a, w, band)
        return out

    def _worker_url(self, owner: str) -> str:
        url = self.worker_urls.get(owner, self.url)
        if not url:
            raise RuntimeError(f"no worker URL for owner {owner}; set distributed.worker_urls")
        return url

    def _read_remote(self, aid: str, windows: list[WindowT], band: int) -> dict[int, np.ndarray]:
        owner = self.catalog["assets"][aid]["owner"]
        url = self._worker_url(owner)
        payload = json.dumps({
            "asset_id": aid,
            "band": band,
            "units": [{"id": i, "window": list(w)} for i, w in enumerate(windows)],
        }).encode()
        req = urllib.request.Request(url + "/read", data=payload,
                                     headers={"Content-Type": "application/json"})
        t0 = time.perf_counter()
        with urllib.request.urlopen(req, timeout=300) as resp:
            raw = resp.read()
        rpc_ms = (time.perf_counter() - t0) * 1e3
        header, arrays = _unpack_response(raw)
        self.stats.remote_calls += 1
        self.stats.remote_units += len(windows)
        self.stats.remote_bytes += len(raw)
        self.stats.remote_rpc_ms += rpc_ms
        self.stats.worker_read_ms += float(header.get("read_ms", 0.0))
        self.stats.worker_pixels += int(header.get("pixels", 0))
        return arrays

    def _read_remote_b6r(self, aid: str, blocks: list[tuple], reqs: list[Request],
                         band: int) -> dict[int, np.ndarray]:
        owner = self.catalog["assets"][aid]["owner"]
        url = self._worker_url(owner)
        payload = json.dumps({
            "asset_id": aid,
            "band": band,
            "units": [{"block": list(b), "window": list(block_window(b, self.assets[aid]))}
                      for b in blocks],
            "requests": [{"id": r.req_id, "window": list(r.window)} for r in reqs],
        }).encode()
        req = urllib.request.Request(url + "/read_b6r", data=payload,
                                     headers={"Content-Type": "application/json"})
        t0 = time.perf_counter()
        with urllib.request.urlopen(req, timeout=300) as resp:
            raw = resp.read()
        rpc_ms = (time.perf_counter() - t0) * 1e3
        header, arrays = _unpack_response(raw)
        self.stats.remote_calls += 1
        self.stats.remote_units += len(reqs)
        self.stats.remote_bytes += len(raw)
        self.stats.remote_rpc_ms += rpc_ms
        self.stats.worker_read_ms += float(header.get("read_ms", 0.0))
        self.stats.worker_pixels += int(header.get("pixels", 0))
        return arrays

    @staticmethod
    def _reconstruct(blocks: dict[tuple, np.ndarray], reqs: list[Request],
                     asset: Asset, dtype) -> dict[int, np.ndarray]:
        out = {}
        for req in reqs:
            shape = (req.window[2] - req.window[0], req.window[3] - req.window[1])
            dst = np.zeros(shape, dtype=dtype)
            for b in window_blocks(req.window, asset.block_width, asset.block_height):
                arr = blocks.get(b)
                if arr is None:
                    continue
                bw = block_window(b, asset)
                r0 = max(req.window[0], bw[0]); c0 = max(req.window[1], bw[1])
                r1 = min(req.window[2], bw[2]); c1 = min(req.window[3], bw[3])
                if r1 <= r0 or c1 <= c0:
                    continue
                dst[r0 - req.window[0]:r1 - req.window[0],
                    c0 - req.window[1]:c1 - req.window[1]] = \
                    arr[r0 - bw[0]:r1 - bw[0], c0 - bw[1]:c1 - bw[1]]
            out[req.req_id] = dst
        return out

    def read_units(self, aid: str, windows: list[WindowT], band: int) -> dict[int, np.ndarray]:
        owner = self.catalog["assets"][aid]["owner"]
        if owner == self.local_node and aid in self.local_assets:
            before = (self.reader.stats.read_calls, self.reader.stats.pixels_read,
                      self.reader.stats.read_ms, self.reader.stats.open_ms)
            out = self._read_local(aid, windows, band)
            after = (self.reader.stats.read_calls, self.reader.stats.pixels_read,
                     self.reader.stats.read_ms, self.reader.stats.open_ms)
            self.stats.local_read_calls += after[0] - before[0]
            self.stats.local_pixels += after[1] - before[1]
            self.stats.local_read_ms += after[2] - before[2]
            self.stats.local_open_ms += after[3] - before[3]
            return out
        return self._read_remote(aid, windows, band)

    # ------------------------------------------------------------------ plan
    def build_plan(self, method: str, reqs: list[Request], asset: Asset) -> Plan:
        owner = self.catalog["assets"][asset.asset_id]["owner"]
        remote = owner != self.local_node
        if method in ("OursV2", "OursV2A", "OursV2B", "OursV2C", "OursV2R"):
            net_rtt = self.net_rtt_ms if remote else 0.0
            net_b = self.net_ms_per_byte if remote else 0.0
            net_call = self.net_call_ms if remote else 0.0
            relaxed = method == "OursV2R"
            p = plan_group_v2(reqs, asset, self.model, self.budget,
                              stage={"OursV2A":"A","OursV2B":"B","OursV2C":"C"}.get(method,"B"),
                              net_rtt_ms=net_rtt, net_ms_per_byte=net_b, net_call_ms=net_call,
                              max_block_amp=99.0 if relaxed else 1.5,
                              max_pixel_amp=99.0 if relaxed else 2.0,
                              max_span_blocks=9999 if relaxed else 16,
                              min_gain_ms=float(self.cfg["execution"].get("ours_margin_ms", 1.0)))
        elif method in ("Ours", "OursA3", "OursA5", "OursP", "OursA4"):
            net_rtt = self.net_rtt_ms if remote and method != "OursA5" else 0.0
            net_b = self.net_ms_per_byte if remote and method != "OursA5" else 0.0
            net_call = self.net_call_ms if remote and method != "OursA5" else 0.0
            model = (CostModel(a=1.0, b=1e-6, c=0.0, source="fixed-A3")
                     if method == "OursA3" else self.model)
            p = plan_group(reqs, asset, model, self.budget, strategy="adaptive",
                           net_rtt_ms=net_rtt, net_ms_per_byte=net_b, net_call_ms=net_call,
                           selection_margin_ms=float(self.cfg["execution"].get("ours_margin_ms", 1.0)),
                           basic_only=(method == "OursA4"),
                           max_read_amplification=float(self.cfg["execution"].get("ours_max_read_amp", 2.0)))
        else:
            strategy = {
                "B3": ("independent", {}),
                "B4": ("mbr", {}),
                "B11": ("batch_mbr", {"k": self.cfg["execution"].get("b11_k", 8)}),
                "B5": ("threshold", {"ratio": self.cfg["execution"].get("b5_ratio", 1.25)}),
                "B6": ("block", {}),
                "B6R": ("block", {}),
            }[method]
            p = _grp_plans(reqs, {asset.asset_id: asset}, strategy[0], self.model,
                           self.budget, **strategy[1])[0]
        # Network guard: a remote plan above 8 MiB should be executed as B6R
        # (worker reconstructs target windows) instead of shipping whole blocks
        # or huge merged windows.  The plan itself stays block-dedup.
        if remote:
            pbytes = sum(win_area(u.window) for u in p.units) * asset.itemsize
            if pbytes > 8 * 2**20:
                p = _grp_plans(reqs, {asset.asset_id: asset}, "block",
                               self.model, self.budget)[0]
                p.notes["use_b6r"] = True
                p.notes["net_guard"] = f"remote-plan->B6R ({pbytes/2**20:.1f} MiB)"
        p.notes["asset_id"] = asset.asset_id
        p.notes["remote"] = remote
        return p

    # ------------------------------------------------------------- execution
    def execute(self, plans: list[Plan], groups: dict[tuple[str, int], list[Request]],
                out: dict[int, np.ndarray]) -> None:
        for p in plans:
            aid = p.notes["asset_id"]
            band = p.notes.get("band", 1)
            reqs = groups[(aid, band)]
            if p.notes.get("use_b6r"):
                blocks = [u.block for u in p.units]
                out.update(self._read_remote_b6r(aid, blocks, reqs, band))
                continue
            windows = [u.window for u in p.units]
            arrays = self.read_units(aid, windows, band)
            t0 = time.perf_counter()
            if p.kind == "block":
                cache = {u.block: arrays[i] for i, u in enumerate(p.units)}
                for req in reqs:
                    shape = (req.window[2] - req.window[0], req.window[3] - req.window[1])
                    dst = np.zeros(shape, dtype=arrays[0].dtype if arrays else np.int32)
                    for b in window_blocks(req.window, self.assets[aid].block_width,
                                           self.assets[aid].block_height):
                        arr = cache.get(b)
                        if arr is None:
                            continue
                        bw = block_window(b, self.assets[aid])
                        r0, c0 = max(req.window[0], bw[0]), max(req.window[1], bw[1])
                        r1, c1 = min(req.window[2], bw[2]), min(req.window[3], bw[3])
                        if r1 <= r0 or c1 <= c0:
                            continue
                        dst[r0 - req.window[0]:r1 - req.window[0],
                            c0 - req.window[1]:c1 - req.window[1]] = \
                            arr[r0 - bw[0]:r1 - bw[0], c0 - bw[1]:c1 - bw[1]]
                    out[req.req_id] = dst
            else:
                for i, u in enumerate(p.units):
                    arr = arrays[i]
                    for idx in u.req_indices:
                        req = reqs[idx]
                        r0 = req.window[0] - u.window[0]
                        c0 = req.window[1] - u.window[1]
                        h = req.window[2] - req.window[0]
                        w = req.window[3] - req.window[1]
                        out[req.req_id] = np.array(arr[r0:r0 + h, c0:c0 + w], copy=True)

    def _run_b6r(self, requests: list[Request]) -> tuple[dict[int, np.ndarray], dict[str, Any]]:
        t0 = time.perf_counter()
        groups: dict[tuple[str, int], list[Request]] = {}
        for r in requests:
            groups.setdefault((r.asset_id, r.band), []).append(r)
        plan_t0 = time.perf_counter()
        plans = []
        for (aid, band), reqs in groups.items():
            p = _grp_plans(reqs, {aid: self.assets[aid]}, "block", self.model, self.budget)[0]
            p.notes["asset_id"] = aid
            p.notes["band"] = band
            p.notes["remote"] = self.catalog["assets"][aid]["owner"] != self.local_node
            plans.append(p)
        plan_ms = (time.perf_counter() - plan_t0) * 1e3
        out: dict[int, np.ndarray] = {}
        for p in plans:
            aid = p.notes["asset_id"]
            band = p.notes["band"]
            reqs = groups[(aid, band)]
            blocks = [u.block for u in p.units]
            if p.notes["remote"]:
                arrs = self._read_remote_b6r(aid, blocks, reqs, band)
                out.update(arrs)
            else:
                a = self.local_assets[aid]
                before = (self.reader.stats.read_calls, self.reader.stats.pixels_read,
                          self.reader.stats.read_ms, self.reader.stats.open_ms)
                block_arr = {b: self.reader.read(a, block_window(b, a), band) for b in blocks}
                after = (self.reader.stats.read_calls, self.reader.stats.pixels_read,
                         self.reader.stats.read_ms, self.reader.stats.open_ms)
                self.stats.local_read_calls += after[0] - before[0]
                self.stats.local_pixels += after[1] - before[1]
                self.stats.local_read_ms += after[2] - before[2]
                self.stats.local_open_ms += after[3] - before[3]
                out.update(self._reconstruct(block_arr, reqs, a,
                                             next(iter(block_arr.values())).dtype
                                             if block_arr else np.dtype(a.dtype)))
        total_ms = (time.perf_counter() - t0) * 1e3
        info = {
            "plan_ms": plan_ms,
            "total_ms": total_ms,
            "chosen": [p.notes.get("chosen", p.notes.get("strategy")) for p in plans],
            "remote_assets": sum(1 for p in plans if p.notes.get("remote")),
            "plan_predicted_ms": sum(p.predicted_ms for p in plans),
        }
        return out, info

    def run(self, method: str, requests: list[Request]) -> tuple[dict[int, np.ndarray], dict[str, Any]]:
        if method == "B6R":
            return self._run_b6r(requests)
        t0 = time.perf_counter()
        groups: dict[tuple[str, int], list[Request]] = {}
        for r in requests:
            groups.setdefault((r.asset_id, r.band), []).append(r)
        plan_t0 = time.perf_counter()
        plans = []
        for (aid, band), reqs in groups.items():
            p = self.build_plan(method, reqs, self.assets[aid])
            p.notes["band"] = band
            plans.append(p)
        plan_ms = (time.perf_counter() - plan_t0) * 1e3
        out: dict[int, np.ndarray] = {}
        self.execute(plans, groups, out)
        total_ms = (time.perf_counter() - t0) * 1e3
        info = {
            "plan_ms": plan_ms,
            "total_ms": total_ms,
            "chosen": [p.notes.get("chosen", p.notes.get("strategy")) for p in plans],
            "remote_assets": sum(1 for p in plans if p.notes.get("remote")),
            "plan_predicted_ms": sum(p.predicted_ms for p in plans),
        }
        return out, info
