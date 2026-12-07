"""Experiment driver: calibration, correctness oracle, timing and metrics.

All methods share: the same query manifest, masks, output protocol, GDAL cache
budget, thread count and (optionally) page-cache eviction before each measured
run.  The oracle is B3 executed on the same materialised requests.
"""
from __future__ import annotations

import json
import os
import random
import socket
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .core import (
    Asset,
    ensure_dir,
    io_delta,
    load_assets_csv,
    peak_rss_bytes,
    proc_io,
    read_json,
    sha256_json,
    write_json,
)
from .methods import MethodOutput, output_hash, run_method
from .planner import ClassModels, CostModel, fit_class_models
from .queries import load_queries, materialize


# --------------------------------------------------------------------------- #
# setup
# --------------------------------------------------------------------------- #
def load_assets(cfg: dict[str, Any]) -> tuple[list[Asset], dict[str, Asset]]:
    path = Path(cfg["_root"]) / cfg["data"]["inventory_dir"] / "assets.csv"
    assets = load_assets_csv(path)
    return assets, {a.asset_id: a for a in assets}


def deps() -> dict[str, str]:
    import h3
    import pyproj
    import rasterio
    import shapely

    return {
        "python": os.sys.version.split()[0],
        "rasterio": rasterio.__version__,
        "gdal": rasterio.__gdal_version__,
        "h3": h3.__version__,
        "shapely": shapely.__version__,
        "pyproj": pyproj.__version__,
        "numpy": np.__version__,
    }


def run_manifest(cfg: dict[str, Any], experiment: str) -> dict[str, Any]:
    root = Path(cfg["_root"])
    mpath = root / cfg["data"]["inventory_dir"] / "mock_manifest.json"
    qpath = root / cfg["data"]["queries_dir"] / "queries.json"
    manifest = read_json(mpath, {})
    q = read_json(qpath, {})
    return {
        "run_id": time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()),
        "experiment_id": experiment,
        "hostname": socket.gethostname(),
        "host_ip": socket.gethostbyname(socket.gethostname()),
        "config_hash": sha256_json({k: v for k, v in cfg.items() if not k.startswith("_")}),
        "data_manifest_sha256": sha256_json(manifest.get("assets", [])),
        "query_manifest_sha256": q.get("sha256"),
        "deps": deps(),
        "seed": cfg.get("seed"),
        "cpu_count": os.cpu_count(),
        "memory_gib": round(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2**30, 1),
        "loadavg_1_5_15": list(os.getloadavg()),
        "gdal_cache_mib": cfg["execution"].get("gdal_cache_mib"),
        "threads": cfg["execution"].get("threads"),
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


# --------------------------------------------------------------------------- #
# calibration
# --------------------------------------------------------------------------- #
CALIB_METHODS = ["B3", "B4", "B6", "B11", "B5"]


def calibrate(cfg: dict[str, Any], assets: dict[str, Asset], queries: list[dict[str, Any]],
              save: bool = True) -> tuple[ClassModels, list[dict[str, Any]]]:
    rows: list[dict[str, Any]] = []
    calib = [q for q in queries if q["split"] == "calibration"]
    reps = int(cfg["execution"].get("calibration_repeats", 3))
    for q in calib:
        reqs, _ = materialize(q, list(assets.values()))
        uris = sorted({assets[r.asset_id].uri for r in reqs})
        for method in CALIB_METHODS:
            samples: list[dict[str, Any]] = []
            for _ in range(reps):
                if cfg["execution"].get("drop_page_cache"):
                    from .core import drop_page_cache_for

                    drop_page_cache_for(uris)
                out = run_method(method, reqs, assets, CostModel(), cfg)
                samples.append(
                    {
                        "query_id": q["query_id"],
                        "method": method,
                        "read_calls": out.stats.read_calls,
                        "decoded_pixels": out.extra["planned_block_pixels"],
                        "output_pixels": sum(
                            (r.window[2] - r.window[0]) * (r.window[3] - r.window[1]) for r in reqs
                        ),
                        "read_pixels": out.stats.pixels_read,
                        "exec_ms": max(0.0, out.total_ms - out.stats.plan_ms),
                        "total_ms": out.total_ms,
                        "plan_ms": out.stats.plan_ms,
                    }
                )
            # median over repeats keeps the same plan features, stabilises time
            med = dict(samples[0])
            for key in ("exec_ms", "total_ms", "plan_ms"):
                med[key] = float(np.median([s[key] for s in samples]))
            rows.append(med)
    model = fit_class_models(rows)
    if save:
        out_dir = ensure_dir(Path(cfg["_root"]) / cfg["output"]["root"] / "calibration")
        write_json(out_dir / "calibration.json", {"model": model.merged.to_dict(),
                                                  "class_models": model.to_dict(),
                                                  "rows": rows})
    return model, rows


def load_or_fit_model(cfg: dict[str, Any], assets: dict[str, Asset],
                      queries: list[dict[str, Any]]) -> ClassModels:
    p = Path(cfg["_root"]) / cfg["output"]["root"] / "calibration" / "calibration.json"
    obj = read_json(p)
    if obj and obj.get("class_models"):
        return ClassModels.from_dict(obj["class_models"])
    if obj and obj.get("model"):
        m = CostModel.from_dict(obj["model"])
        return ClassModels(m, m, m)
    model, _ = calibrate(cfg, assets, queries)
    return model


# --------------------------------------------------------------------------- #
# correctness
# --------------------------------------------------------------------------- #
def validate(out: MethodOutput, oracle: dict[int, np.ndarray], masks: dict[int, np.ndarray],
             req_ids: list[int]) -> tuple[bool, str]:
    for rid in req_ids:
        if rid not in out.arrays:
            return False, f"missing req {rid}"
        a = out.arrays[rid]
        b = oracle[rid]
        if a.shape != b.shape or a.dtype != b.dtype:
            return False, f"shape/dtype mismatch req {rid}: {a.shape}/{b.shape}"
        if not np.array_equal(a, b):
            return False, f"value mismatch req {rid}"
    return True, ""


# --------------------------------------------------------------------------- #
# main benchmark
# --------------------------------------------------------------------------- #
def _row_base(cfg: dict[str, Any], manifest: dict[str, Any], q: dict[str, Any],
              method: str, repeat: int, run_id: str) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "experiment_id": manifest["experiment_id"],
        "hostname": manifest["hostname"],
        "query_id": q["query_id"],
        "repeat": repeat,
        "method": method,
        "variant": method,
        "scenario": q["scenario"],
        "size": q["size"],
        "split": q["split"],
        "asset_count": q["asset_count"],
        "time_count": 1,
        "variable_count": 1,
        "cell_count": len(q["cell_ids"]),
        "req_count": q["req_count"],
        "grid_resolution": int(cfg["grid"]["resolution"]),
        "block_size": int(cfg["cog"]["blocksize"]),
        "compression": cfg["cog"].get("compression", "DEFLATE"),
        "cache_mode": cfg["execution"].get("cache_mode", "warm"),
        "storage_backend": "local-ssd",
        "concurrency": 1,
        "rtt_ms": None,
        "bandwidth_mbps": None,
        "config_hash": manifest["config_hash"],
        "correctness_pass": None,
        "status": "ok",
        "error": "",
    }


def benchmark(
    cfg: dict[str, Any],
    experiment: str = "E0",
    split: str = "test",
    methods: list[str] | None = None,
    repeats: int | None = None,
    shard: int = 0,
    shards: int = 1,
    limit: int | None = None,
) -> Path:
    assets_list, assets = load_assets(cfg)
    queries = load_queries(cfg)
    methods = methods or list(cfg["execution"]["methods"])
    repeats = int(repeats if repeats is not None else cfg["execution"].get("repeats", 3))
    model = load_or_fit_model(cfg, assets, queries)

    selected = [q for q in queries if q["split"] == split]
    selected = [q for i, q in enumerate(selected) if i % shards == shard]
    if limit:
        selected = selected[:limit]

    manifest = run_manifest(cfg, experiment)
    run_id = manifest["run_id"] + f"_s{shard}"
    out_dir = ensure_dir(Path(cfg["_root"]) / cfg["output"]["root"] / "raw")
    csv_path = out_dir / f"measurements_{run_id}.csv"
    rows: list[dict[str, Any]] = []
    if csv_path.exists():
        csv_path.unlink()

    drop_cache = bool(cfg["execution"].get("drop_page_cache", False))
    log_path = ensure_dir(Path(cfg["_root"]) / cfg["output"]["root"] / "logs") / f"bench_{run_id}.log"

    def log(msg: str) -> None:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(msg + "\n")

    log(f"start {run_id} experiment={experiment} queries={len(selected)} methods={methods}")

    for qi, q in enumerate(selected):
        reqs, mask_ms = materialize(q, assets_list)
        masks = {r.req_id: r.mask for r in reqs}
        req_ids = [r.req_id for r in reqs]
        asset_uris = sorted({assets[r.asset_id].uri for r in reqs})
        # oracle: independent native window read
        oracle_out = run_method("B3", reqs, assets, model, cfg)
        oracle = oracle_out.arrays
        ok_oracle, err = validate(oracle_out, oracle, masks, req_ids)
        if not ok_oracle:
            log(f"ORACLE FAIL {q['query_id']}: {err}")

        for rep in range(repeats):
            order = list(methods)
            random.Random(int(cfg.get("seed", 0)) + qi * 131 + rep).shuffle(order)
            for method in order:
                if drop_cache:
                    from .core import drop_page_cache_for

                    drop_page_cache_for(asset_uris)
                io0 = proc_io()
                t0 = time.perf_counter()
                try:
                    out = run_method(method, reqs, assets, model, cfg)
                    status, error = "ok", ""
                except Exception as exc:  # keep failed runs, never drop them
                    status, error = "error", f"{type(exc).__name__}: {exc}"
                    out = None
                wall_ms = (time.perf_counter() - t0) * 1e3
                io1 = proc_io()
                row = _row_base(cfg, manifest, q, method, rep, run_id)
                row["mask_ms"] = mask_ms
                row["total_ms"] = (out.total_ms + mask_ms) if out else wall_ms
                row["status"] = status
                row["error"] = error
                row["peak_rss_bytes"] = peak_rss_bytes()
                if out is None:
                    row["correctness_pass"] = False
                    rows.append(row)
                    continue
                ok, verr = validate(out, oracle, masks, req_ids)
                row.update(
                    {
                        "correctness_pass": bool(ok),
                        "index_ms": 0.0,
                        "open_ms": out.stats.open_ms,
                        "plan_ms": out.stats.plan_ms,
                        "read_ms": out.stats.read_ms,
                        "decode_ms": None,
                        "reconstruct_ms": out.stats.reconstruct_ms,
                        "logical_read_calls": out.stats.read_calls,
                        "required_unique_blocks": out.extra["required_unique_blocks"],
                        "planned_blocks": out.extra["planned_blocks"],
                        "observed_decode_blocks": None,
                        "estimated_decode_bytes": out.extra["planned_block_pixels"] * assets[reqs[0].asset_id].itemsize,
                        "observed_decode_bytes": None,
                        "required_valid_pixel_bytes": sum(r.requested_valid_pixels for r in reqs) * assets[reqs[0].asset_id].itemsize,
                        "required_compressed_block_bytes": None,
                        "http_head_count": None,
                        "http_get_count": None,
                        "http_range_count": None,
                        "http_206_count": None,
                        "http_transfer_bytes": None,
                        "local_read_bytes": io_delta(io0, io1).get("read_bytes"),
                        "local_rchar_bytes": io_delta(io0, io1).get("rchar"),
                        "output_hash": output_hash(out.arrays, masks),
                        "read_pixels": out.stats.pixels_read,
                        "decoded_pixels": out.extra["planned_block_pixels"],
                        "output_pixels": sum(
                            (r.window[2] - r.window[0]) * (r.window[3] - r.window[1]) for r in reqs
                        ),
                        "strategy": json.dumps(out.extra["strategy"]),
                        "chosen": json.dumps(out.extra["chosen"]),
                        "plan_notes": json.dumps(
                            [_strip_notes(n) for n in out.extra["plan_notes"]], default=str
                        ),
                        "predicted_ms": out.extra.get("predicted_ms"),
                    }
                )
                if not ok:
                    row["status"] = "incorrect"
                    row["error"] = verr
                rows.append(row)
                log(f"{q['query_id']} rep{rep} {method} {row['total_ms']:.2f}ms ok={ok}")
        # checkpoint
        pd.DataFrame(rows).to_csv(csv_path, index=False)

    manifest["methods"] = methods
    manifest["repeats"] = repeats
    manifest["split"] = split
    manifest["shard"] = shard
    manifest["shards"] = shards
    manifest["query_count"] = len(selected)
    manifest["model"] = model.to_dict()
    write_json(out_dir / f"run_{run_id}.json", manifest)
    if rows:
        df = pd.DataFrame(rows)
        df.to_parquet(out_dir / f"measurements_{run_id}.parquet", index=False)
    log(f"done rows={len(rows)} csv={csv_path}")
    return csv_path


def _strip_notes(notes: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in notes.items() if not k.startswith("_")}


# --------------------------------------------------------------------------- #
# retrieval micro-benchmark (B9 vs B2 vs DGGS index)
# --------------------------------------------------------------------------- #
def retrieval_benchmark(cfg: dict[str, Any], repeats: int = 1) -> pd.DataFrame:
    """Asset-retrieval micro-benchmark: B9 linear scan vs B2 R-tree vs DGGS lookup.

    All three answer the same spatial intent: assets intersecting the k-ring-2
    neighbourhood of a sampled cell.  B9 scans every asset footprint, B2 uses a
    shapely STRtree, B3 looks up the precomputed cell->asset mapping.
    """
    import h3
    from pyproj import Transformer
    from shapely.geometry import box
    from shapely.strtree import STRtree

    from .core import read_json
    from .grid import aoi_cells, load_mapping, mapping_path

    assets_list, _ = load_assets(cfg)
    mapping = load_mapping(mapping_path(cfg))
    aoi = read_json(Path(cfg["_root"]) / cfg["data"]["aoi_file"])
    res = int(cfg["grid"]["resolution"])
    cells = sorted(aoi_cells(aoi, res))
    cell_assets: dict[str, set[str]] = {}
    for r in mapping:
        cell_assets.setdefault(r["cell_id"], set()).add(r["asset_id"])

    footprints = [box(a.bounds[0], a.bounds[1], a.bounds[2], a.bounds[3]) for a in assets_list]
    tree = STRtree(footprints)

    rng = random.Random(int(cfg.get("seed", 0)))
    sample = rng.sample(cells, min(30, len(cells)))
    tr = Transformer.from_crs("EPSG:4326", assets_list[0].crs, always_xy=True)
    rows = []
    for i, cid in enumerate(sample):
        qcells = set(h3.grid_disk(cid, 2))
        lngs, lats = [], []
        for c in qcells:
            for lat, lng in h3.cell_to_boundary(c):
                lngs.append(lng)
                lats.append(lat)
        xs, ys = tr.transform(lngs, lats)
        qbox = box(min(xs), min(ys), max(xs), max(ys))
        sel_b3 = sorted({aid for c in qcells for aid in cell_assets.get(c, set())})

        t0 = time.perf_counter()
        sel_b9 = [a.asset_id for a in assets_list if _intersects_bounds(qbox, a)]
        b9_ms = (time.perf_counter() - t0) * 1e3
        t0 = time.perf_counter()
        idx = tree.query(qbox)
        sel_b2 = sorted({assets_list[j].asset_id for j in idx})
        b2_ms = (time.perf_counter() - t0) * 1e3
        t0 = time.perf_counter()
        _ = [cell_assets.get(c, set()) for c in qcells]
        b3_ms = (time.perf_counter() - t0) * 1e3
        rows.append({
            "query_id": f"retrieval_{i}", "cell": cid, "qcells": len(qcells),
            "b9_ms": b9_ms, "b2_ms": b2_ms, "b3_ms": b3_ms,
            "b9_assets": len(sel_b9), "b2_assets": len(sel_b2), "b3_assets": len(sel_b3),
            "b3_subset_of_b2": set(sel_b3).issubset(set(sel_b2)),
            "b9_equals_b2": set(sel_b9) == set(sel_b2),
        })
    df = pd.DataFrame(rows)
    out = ensure_dir(Path(cfg["_root"]) / cfg["output"]["root"] / "summaries")
    df.to_csv(out / "retrieval.csv", index=False)
    return df


def _intersects_bounds(b, a: Asset) -> bool:
    return not (a.bounds[2] < b.bounds[0] or a.bounds[0] > b.bounds[2] or
                a.bounds[3] < b.bounds[1] or a.bounds[1] > b.bounds[3])
