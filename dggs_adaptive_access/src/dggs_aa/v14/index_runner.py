"""Runner for V1.4 E1.2 / E1.3 catalog index experiments."""
from __future__ import annotations

import hashlib
import json
import os
import random
import signal
import socket
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import shapely
from shapely.geometry import shape

from ..core import ensure_dir, proc_io, peak_rss_bytes, sha256_json, write_json
from . import catalog as cat
from . import workloads as wl
from .indexes import CatalogIndex


class Timeout(Exception):
    pass


def _alarm(signum, frame):
    raise Timeout("query timeout")


def _t(msg: str):
    return f"[{time.strftime('%H:%M:%S')}] {msg}"


def _run_one(fn, timeout_s: float):
    old = signal.signal(signal.SIGALRM, _alarm)
    signal.setitimer(signal.ITIMER_REAL, timeout_s)
    t0 = time.perf_counter()
    try:
        out = fn()
        return out, (time.perf_counter() - t0) * 1e3, "ok", ""
    except Timeout:
        return None, (time.perf_counter() - t0) * 1e3, "timeout", "timeout"
    except Exception as exc:  # keep failures in the table
        return None, (time.perf_counter() - t0) * 1e3, "error", f"{type(exc).__name__}: {exc}"
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def env_info() -> dict[str, Any]:
    import h3
    import pyproj
    import rasterio
    import shapely as shp

    return {
        "hostname": socket.gethostname(),
        "cpu_count": os.cpu_count(),
        "memory_gib": round(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2**30, 1),
        "python": os.sys.version.split()[0],
        "rasterio": rasterio.__version__, "gdal": rasterio.__gdal_version__,
        "h3": h3.__version__, "shapely": shp.__version__, "pyproj": pyproj.__version__,
        "numpy": np.__version__, "pandas": pd.__version__,
        "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def _cell_geom(cell: str):
    from .oracle import cell_polygon_ll

    return cell_polygon_ll(cell)


METHODS = ["I0", "I1", "I2", "I3", "I5", "Ours-I", "Ours-I1", "Ours-I2"]


def run_index_experiment(mode: str, tiers: list[int], suites: list[str],
                         reps: int = 2, timeout_s: float = 120.0,
                         query_limit: int | None = None,
                         methods: list[str] | None = None,
                         out_root: str = "results/v14") -> Path:
    root = Path(__file__).resolve().parents[3]
    methods = methods or list(METHODS)
    queries_all = wl.load_index_queries()
    keep = []
    for q in queries_all:
        if not any(q["query_id"].startswith(s) or q["suite"] == s for s in suites):
            continue
        keep.append(q)
    if query_limit:
        keep = keep[:query_limit]

    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    out_dir = ensure_dir(root / out_root / "raw")
    env = env_info()
    write_json(root / out_root / "environment" / f"index_{stamp}.json", env)

    rows: list[dict[str, Any]] = []
    builds: list[dict[str, Any]] = []

    for mode_ in (mode,) if mode != "both" else ("fixed", "density"):
        for tier in tiers:
            print(_t(f"build {mode_} M{tier}"), flush=True)
            idx = CatalogIndex(mode_, tier)
            b = idx.build(methods)
            for k, v in b.items():
                builds.append({"mode": mode_, "tier": tier, "method": k,
                               "build_ms": v.build_ms, "index_bytes": v.payload_bytes,
                               "detail": v.detail})
            builds_path = root / out_root / "summaries" / f"index_builds_{stamp}.csv"
            pd.DataFrame(builds).to_csv(builds_path, index=False)

            for q in keep:
                q = dict(q)
                q["mode"] = mode_
                years = [int(y) for y in q["years"]]
                variables = list(q["variables"])
                res = int(q.get("resolution", 8))
                acq_limit = int(q.get("acq_limit", 1))
                for iface in ("S1", "S2"):
                    # Interface conversion happens once per (query, interface) and
                    # its cost is added to every method's total.
                    t0 = time.perf_counter()
                    prepared = []
                    cell_list = []
                    for a in q["aois"]:
                        g = shape(a["geom"])
                        cells = (a["cells_s1"] if iface == "S1"
                                 else wl.cells_for_geom(g, res))
                        if not cells:
                            continue
                        gq = (shapely.union_all([_cell_geom(c) for c in cells])
                              if iface == "S1" else g)
                        prepared.append((gq, cells))
                        cell_list.extend(cells)
                    interface_ms = (time.perf_counter() - t0) * 1e3
                    if not cell_list:
                        continue
                    geom = shapely.union_all([p[0] for p in prepared])
                    logical = len(cell_list) * len(years) * len(variables)
                    for task in ("T_asset", "T_plan"):
                        for rep in range(reps):
                            order = list(methods)
                            random.Random(20261202 + rep + len(q["query_id"])).shuffle(order)
                            for method in order:
                                if task == "T_asset":
                                    def fn(m=method):
                                        return idx.assets(m, geom, years, variables,
                                                          cell_list, res, aoi_mode=(iface == "S2"))
                                else:
                                    def fn(m=method):
                                        # multi-AOI batch: aggregate per AOI
                                        cnt = 0
                                        digs = hashlib.blake2b(digest_size=16)
                                        uniq = 0
                                        structures = []
                                        for gq, cells in prepared:
                                            c, d, u, st, _ = idx.plan(
                                                m, cells, years, variables, gq,
                                                acq_limit=acq_limit, resolution=res,
                                                aoi_mode=(iface == "S2"))
                                            cnt += c
                                            digs.update(d.encode())
                                            uniq += u
                                            structures.extend(st)
                                        return cnt, digs.hexdigest(), uniq, structures
                                out, ms, status, err = _run_one(fn, timeout_s)
                                row = {
                                    "run_id": stamp, "experiment_id": q["suite"],
                                    "config_id": f"{mode_}_M{tier}", "dataset": f"catalog_{mode_}",
                                    "mode": mode_, "tier": tier, "method": method,
                                    "version": "v14", "query_id": q["query_id"],
                                    "Q": q["Q"], "interface": iface, "task": task,
                                    "seed": 20261202, "repetition": rep, "order": order.index(method),
                                    "cache_mode": "warm-inmemory-index",
                                    "aois": len(q["aois"]), "cells": len(cell_list),
                                    "years": len(years), "variables": len(variables),
                                    "logical_requests": logical,
                                    "interface_ms": interface_ms,
                                    "status": status, "error": err,
                                    "peak_rss_bytes": peak_rss_bytes(),
                                }
                                if out is not None:
                                    if task == "T_asset":
                                        n, h = idx.asset_set_hash(out)
                                        row.update({"matched_assets": n, "asset_windows": None,
                                                    "candidate_count": idx.last_candidates,
                                                    "result_hash": h, "plan_hash": None})
                                    else:
                                        cnt, dig, uniq, st = out
                                        row.update({"matched_assets": uniq if uniq else None,
                                                    "asset_windows": cnt,
                                                    "candidate_count": idx.last_candidates,
                                                    "result_hash": None, "plan_hash": dig,
                                                    "plan_structure_rows": len(st)})
                                    row["total_ms"] = ms + interface_ms
                                    row["method_ms"] = ms
                                    row["search_ms"] = ms if task == "T_asset" else None
                                    row["manifest_ms"] = ms if task == "T_plan" else None
                                rows.append(row)
                        # checkpoint after each task
                        pd.DataFrame(rows).to_csv(
                            out_dir / f"index_{stamp}.csv", index=False)
                        print(_t(f"{mode_} M{tier} {q['query_id']} {iface} {task} "
                                 f"rows={len(rows)}"), flush=True)
    df = pd.DataFrame(rows)
    df.to_csv(out_dir / f"index_{stamp}.csv", index=False)
    try:
        df.to_parquet(out_dir / f"index_{stamp}.parquet", index=False)
    except Exception:
        pass
    return out_dir / f"index_{stamp}.csv"


# --------------------------------------------------------------------------- #
# summaries
# --------------------------------------------------------------------------- #
def summarize_index(raw_glob: str = "results/v14/raw/index_*.csv",
                    out_root: str = "results/v14") -> tuple[Path, Path]:
    root = Path(__file__).resolve().parents[3]
    files = sorted(root.glob(raw_glob))
    if not files:
        raise FileNotFoundError(raw_glob)
    df = pd.concat([pd.read_csv(f) for f in files], ignore_index=True)
    ok = df[(df["status"] == "ok") & (df["total_ms"].notna())].copy()
    # per (config, query, interface, task, method) median over repetitions
    key = ["mode", "tier", "query_id", "Q", "interface", "task", "method"]
    med = ok.groupby(key, dropna=False)["method_ms"].median().reset_index()
    med_total = ok.groupby(key, dropna=False)["total_ms"].median().reset_index()
    med = med.merge(med_total, on=key, suffixes=("", "_total"))
    piv = med.pivot_table(index=["mode", "tier", "query_id", "Q", "interface", "task"],
                          columns="method", values="method_ms")
    pair_rows = []
    for base in ("I2", "I5", "I3", "I1"):
        for m in (x for x in ("Ours-I", "Ours-I1") if x in piv):
            if base not in piv:
                continue
            sp = (piv[base] / piv[m]).replace([np.inf, -np.inf], np.nan).dropna()
            if not len(sp):
                continue
            pair_rows.append({"baseline": base, "method": m, "pairs": len(sp),
                              "speedup_median": float(sp.median()),
                              "speedup_p05": float(sp.quantile(0.05)),
                              "speedup_p95": float(sp.quantile(0.95)),
                              "win_rate": float((sp > 1).mean())})
    pairs = pd.DataFrame(pair_rows)
    # condition table
    cond = ok.groupby(["mode", "tier", "experiment_id", "Q", "interface", "task", "method"],
                      dropna=False).agg(
        runs=("method_ms", "size"),
        method_ms_median=("method_ms", "median"),
        method_ms_p95=("method_ms", lambda s: float(s.quantile(0.95))),
        total_ms_median=("total_ms", "median"),
        total_ms_p95=("total_ms", lambda s: float(s.quantile(0.95))),
        interface_ms_median=("interface_ms", "median"),
        matched_assets_median=("matched_assets", "median"),
        asset_windows_median=("asset_windows", "median"),
        candidate_count_median=("candidate_count", "median"),
        logical_requests=("logical_requests", "median"),
    ).reset_index()
    cond["throughput_logical_per_s"] = cond["logical_requests"] / (cond["method_ms_median"] / 1e3)
    out = ensure_dir(root / out_root / "summaries")
    cond.to_csv(out / "index_conditions.csv", index=False)
    pairs.to_csv(out / "index_pairwise.csv", index=False)
    status = df.groupby(["mode", "tier", "status"]).size().reset_index(name="runs")
    status.to_csv(out / "index_status.csv", index=False)
    return out / "index_conditions.csv", out / "index_pairwise.csv"
