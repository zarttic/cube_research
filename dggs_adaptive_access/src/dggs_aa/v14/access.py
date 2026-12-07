"""V1.4 main-line B access experiments on D0-M / D0-L.

Queries are standard access manifests: every method receives the same
``Request`` list (asset, native window) and the same execution protocol.  Masks
are not materialised for timing runs (they are identical across methods and are
verified separately); correctness compares every method's pixel output against
B3 executed on the same manifest.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ..core import Asset, Request, drop_page_cache_for, ensure_dir, io_delta, load_assets_csv, peak_rss_bytes, proc_io, write_json
from ..methods import output_hash, run_method
from ..planner import ClassModels, CostModel, fit_class_models
from . import cog

VARS = list(cog.VARIABLES)
YEARS = list(cog.YEARS)
MAIN_METHODS = ["B3", "B5", "B6", "OursV2"]
WEAK_METHODS = ["B0", "B4", "B10", "B11"]


class _Timeout(Exception):
    pass


def _alarm(signum, frame):
    raise _Timeout()


def _timed_call(fn, seconds: float):
    import signal

    old = signal.signal(signal.SIGALRM, _alarm)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        return fn(), "ok", ""
    except _Timeout:
        return None, "timeout", "timeout"
    except Exception as exc:
        return None, "error", f"{type(exc).__name__}: {exc}"
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def _root() -> Path:
    return Path(__file__).resolve().parents[3]


def load_dataset(dataset: str = "D0_M") -> dict[str, Any]:
    out = cog.dataset_dir(dataset)
    assets = load_assets_csv(out / "assets.csv")
    by_id = {a.asset_id: a for a in assets}
    by_key: dict[tuple[str, int, str], str] = {}
    for a in assets:
        by_key[(a.scene, a.year, a.variable)] = a.asset_id
    cell_rows = pd.read_parquet(out / "cell_layout_r8.parquet")
    windows: dict[tuple[str, str], tuple[int, int, int, int]] = {}
    cell_layouts: dict[str, list[str]] = {}
    for r in cell_rows.itertuples(index=False):
        w = (int(r.r0), int(r.c0), int(r.r1), int(r.c1))
        windows[(r.cell_id, r.layout_id)] = w
        cell_layouts.setdefault(r.cell_id, []).append(r.layout_id)
    cells = json.loads((out / "cells_r8.json").read_text(encoding="utf-8"))
    aois = {p.stem: json.loads(p.read_text(encoding="utf-8"))
            for p in (out / "aoi").glob("*.geojson")}
    return {"dataset": dataset, "dir": out, "assets": assets, "by_id": by_id,
            "by_key": by_key, "windows": windows, "cell_layouts": cell_layouts,
            "cells": cells, "aois": aois,
            "regions": sorted(cells)}


# --------------------------------------------------------------------------- #
# cell selection
# --------------------------------------------------------------------------- #
def _near(cell: str, pool: set[str], n: int) -> list[str]:
    import h3

    chosen: list[str] = []
    seen: set[str] = set()
    radius = 1
    while len(chosen) < n and radius <= 60:
        ring = [c for c in h3.grid_disk(cell, radius) if c in pool and c not in seen]
        ring.sort(key=lambda c: (h3.grid_distance(cell, c), c))
        for c in ring:
            seen.add(c)
            chosen.append(c)
            if len(chosen) >= n:
                break
        radius += 1
    return chosen[:n]


def select_cells(pool: list[str], n: int, scenario: str, rng: random.Random) -> list[str]:
    pool_set = set(pool)
    if n >= len(pool):
        return list(pool)
    if scenario == "scattered":
        return sorted(rng.sample(pool, n))
    if scenario == "continuous":
        out = _near(rng.choice(pool), pool_set, n)
        if len(out) < n:
            out += rng.sample([c for c in pool if c not in set(out)], n - len(out))
        return out[:n]
    if scenario == "clustered":
        centers = rng.sample(pool, min(4, max(2, n // 20)))
        out, seen = [], set()
        per = n // len(centers) + 1
        for c in centers:
            for x in _near(c, pool_set, per):
                if x not in seen:
                    seen.add(x)
                    out.append(x)
        if len(out) < n:
            out += rng.sample([c for c in pool if c not in seen], min(n - len(out), len(pool) - len(out)))
        return out[:n]
    if scenario == "mixed":
        n_c = int(n * 0.5)
        n_k = int(n * 0.3)
        n_s = n - n_c - n_k
        out = select_cells(pool, n_c, "continuous", rng)
        seen = set(out)
        rest = [c for c in pool if c not in seen]
        out += _near(rng.choice(rest), set(rest), n_k)
        seen = set(out)
        rest = [c for c in pool if c not in seen]
        out += sorted(rng.sample(rest, min(n_s, len(rest))))
        return out[:n]
    raise ValueError(scenario)


# --------------------------------------------------------------------------- #
# request construction
# --------------------------------------------------------------------------- #
def build_requests(ds: dict[str, Any], cell_sets: list[list[str]], years: list[int],
                   variables: list[str]) -> tuple[list[Request], dict[str, Any]]:
    by_key = ds["by_key"]
    windows = ds["windows"]
    layouts_of = ds["cell_layouts"]
    reqs: list[Request] = []
    rid = 0
    missing = 0
    for cells in cell_sets:
        for cell in cells:
            for lid in sorted(layouts_of.get(cell, ())):
                w = windows[(cell, lid)]
                for year in years:
                    for var in variables:
                        aid = by_key.get((lid, year, var))
                        if aid is None:
                            missing += 1
                            continue
                        reqs.append(Request(req_id=rid, query_id="", cell_id=cell,
                                            asset_id=aid, band=1, window=w))
                        rid += 1
    meta = {
        "logical_requests": sum(len(c) for c in cell_sets) * len(years) * len(variables),
        "asset_window_requests": len(reqs),
        "cells": sum(len(c) for c in cell_sets),
        "missing": missing,
    }
    return reqs, meta


# --------------------------------------------------------------------------- #
# calibration
# --------------------------------------------------------------------------- #
def calibrate(ds: dict[str, Any], cfg: dict[str, Any], out_dir: Path,
              drop_cache: bool = False) -> ClassModels:
    rng = random.Random(int(cfg.get("seed", 20261202)) + 5)
    region = ds["regions"][0]
    cells = select_cells(ds["cells"][region], 20, "continuous", rng)
    rows = []
    for year in (2010, 2020):
        reqs, _ = build_requests(ds, [cells], [year], ["NDVI", "TGSI"])
        for method in ["B3", "B4", "B6", "B11", "B5"]:
            for _ in range(2):
                if drop_cache:
                    drop_page_cache_for(sorted({ds["by_id"][r.asset_id].uri for r in reqs}))
                out = run_method(method, reqs, ds["by_id"], CostModel(), cfg)
                rows.append({
                    "query_id": f"cal_{year}", "method": method,
                    "read_calls": out.stats.read_calls,
                    "decoded_pixels": out.extra["planned_block_pixels"],
                    "output_pixels": sum((r.window[2] - r.window[0]) * (r.window[3] - r.window[1])
                                         for r in reqs),
                    "read_pixels": out.stats.pixels_read,
                    "exec_ms": max(0.0, out.total_ms - out.stats.plan_ms),
                    "total_ms": out.total_ms,
                    "plan_ms": out.stats.plan_ms,
                })
    model = fit_class_models(rows)
    write_json(out_dir / "calibration.json", {"model": model.merged.to_dict(),
                                              "class_models": model.to_dict(),
                                              "rows": rows})
    return model


def load_model(out_dir: Path) -> ClassModels:
    p = out_dir / "calibration.json"
    if p.exists():
        obj = json.loads(p.read_text(encoding="utf-8"))
        return ClassModels.from_dict(obj["class_models"])
    raise FileNotFoundError(p)


# --------------------------------------------------------------------------- #
# workload definitions
# --------------------------------------------------------------------------- #
def workload_specs(exp: str, n_regions: int) -> list[dict[str, Any]]:
    regions = [f"r{r}{c}" for r in range(4) for c in range(4)]
    regions = regions[:n_regions]
    out = []
    if exp == "E2.2":
        for cells in (100, 500):
            for span in (1, 6, 13, 26):
                years = list(range(2000, 2000 + span))
                for scen in ("continuous", "clustered"):
                    for b in range(10):
                        out.append({"wid": f"E22_c{cells}_y{span}_{scen[0]}{b}",
                                    "regions": regions[:1], "cells_per_region": cells,
                                    "years": years, "variables": VARS,
                                    "scenario": scen, "batch": b})
    elif exp == "E2.3":
        for n in (1, 4, 8, 16):
            if n > n_regions and n != 1:
                continue
            for mode in ("A_fixed_total", "B_fixed_each"):
                cells = (800 // n) if mode.startswith("A") else 100
                for layout in ("far", "near"):
                    if layout == "near" and n == 1:
                        continue
                    nreg = 1 if layout == "near" else n
                    for b in range(10):
                        out.append({"wid": f"E23_{mode}_{layout}_n{n}_{b}",
                                    "regions": regions[:nreg], "cells_per_region": cells,
                                    "years": list(range(2013, 2026)), "variables": VARS,
                                    "scenario": "mixed", "batch": b,
                                    "near": layout == "near", "n_aoi": n})
    elif exp == "E2.4":
        for nv in (1, 2, 3, 4):
            for b in range(10):
                out.append({"wid": f"E24_v{nv}_{b}",
                            "regions": regions[:4], "cells_per_region": 100,
                            "years": YEARS, "variables": VARS[:nv],
                            "scenario": "mixed", "batch": b})
    elif exp == "E2.5":
        base = [
            ("W1", 1, 100, 1, 1), ("W2", 1, 100, 26, 4),
            ("W3", min(4, n_regions), 100, 26, 4),
            ("W4", min(8, n_regions), 200, 26, 4),
            ("W5", min(16, n_regions), 200, 26, 4),
            ("W6", min(16, n_regions), 500, 26, 4),
        ]
        for wid, nr, cpr, span, nv in base:
            batches = 3 if wid == "W6" else 10
            for b in range(batches):
                out.append({"wid": f"{wid}_{b}", "W": wid,
                            "regions": regions[:nr], "cells_per_region": cpr,
                            "years": list(range(2000, 2000 + span)),
                            "variables": VARS[:nv], "scenario": "mixed", "batch": b})
    return out


def scenario_cells(ds: dict[str, Any], spec: dict[str, Any], rng: random.Random) -> list[list[str]]:
    """Return one cell list per AOI/region."""
    n_aoi = int(spec.get("n_aoi", len(spec["regions"])))
    per = int(spec["cells_per_region"])
    if spec.get("near"):
        # many AOIs inside one region: contiguous clusters at different seeds
        pool = ds["cells"][spec["regions"][0]]
        out = []
        for i in range(n_aoi):
            r = random.Random(rng.randrange(1 << 30))
            out.append(select_cells(pool, per, "continuous", r))
        return out
    return [select_cells(ds["cells"][reg], per, spec["scenario"], rng)
            for reg in spec["regions"]]


# --------------------------------------------------------------------------- #
# experiment runner
# --------------------------------------------------------------------------- #
def _row_base(exp, spec, ds, method, rep, cfg, run_id):
    return {
        "run_id": run_id, "experiment_id": exp, "config_id": spec["wid"],
        "dataset": ds["dataset"], "method": method, "version": "v14",
        "query_id": spec["wid"], "seed": int(cfg.get("seed", 20261202)),
        "repetition": rep, "cache_mode": cfg["execution"].get("cache_mode", "controlled"),
        "regions": len(spec["regions"]), "cells": spec["cells_per_region"] * int(spec.get("n_aoi", len(spec["regions"]))),
        "years": len(spec["years"]), "variables": len(spec["variables"]),
        "batch": spec.get("batch"), "status": "ok", "error": "",
    }


def run_access(cfg: dict[str, Any], dataset: str, exp: str,
               reps: int = 3, batches: int | None = None,
               methods: list[str] | None = None,
               timeout_s: float = 1800.0,
               drop_cache: bool | None = None,
               max_configs: int | None = None,
               only_w: list[str] | None = None,
               only_cells: list[int] | None = None,
               cell_scale: float | None = None) -> Path:
    root = _root()
    ds = load_dataset(dataset)
    out_dir = ensure_dir(root / "results/v14" / dataset)
    methods = methods or list(MAIN_METHODS)
    drop_cache = bool(cfg["execution"].get("drop_page_cache", False)) if drop_cache is None else drop_cache
    model = load_model(out_dir) if (out_dir / "calibration.json").exists() else calibrate(
        ds, cfg, out_dir, drop_cache=drop_cache)
    specs = workload_specs(exp, len(ds["regions"]))
    if only_w:
        specs = [s for s in specs if s.get("W") in only_w]
    if only_cells:
        specs = [s for s in specs if int(s.get("cells_per_region", 0)) in only_cells]
    if cell_scale:
        for s in specs:
            s["cells_per_region"] = max(1, int(s["cells_per_region"] * cell_scale))
    if batches is not None:
        specs = [s for s in specs if int(s.get("batch", 0)) < batches]
    if max_configs:
        specs = specs[:max_configs]
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    run_id = f"{exp}_{dataset}_{stamp}"
    rows: list[dict[str, Any]] = []
    csv_path = ensure_dir(root / "results/v14/raw") / f"{run_id}.csv"
    log_path = ensure_dir(root / "results/v14/logs") / f"{run_id}.log"

    def log(msg):
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(msg + "\n")

    log(f"start {run_id} exp={exp} dataset={dataset} methods={methods} specs={len(specs)}")
    for si, spec in enumerate(specs):
        rng = random.Random(int(cfg.get("seed", 20261202)) + si * 97)
        cell_sets = scenario_cells(ds, spec, rng)
        reqs, meta = build_requests(ds, cell_sets, spec["years"], spec["variables"])
        if not reqs:
            continue
        uris = sorted({ds["by_id"][r.asset_id].uri for r in reqs})
        # oracle
        oracle = run_method("B3", reqs, ds["by_id"], model, cfg)
        oracle_hash = output_hash(oracle.arrays, {})
        for rep in range(reps):
            order = list(methods)
            random.Random(int(cfg.get("seed", 0)) + si * 131 + rep).shuffle(order)
            for method in order:
                if drop_cache:
                    drop_page_cache_for(uris)
                io0 = proc_io()
                t0 = time.perf_counter()
                out, status, err = _timed_call(
                    lambda m=method: run_method(m, reqs, ds["by_id"], model, cfg),
                    timeout_s)
                wall_ms = (time.perf_counter() - t0) * 1e3
                io1 = proc_io()
                row = _row_base(exp, spec, ds, method, rep, cfg, run_id)
                row.update(meta)
                row["logical_requests"] = meta["logical_requests"]
                row["status"] = status
                row["error"] = err
                row["wall_ms"] = wall_ms
                row["peak_rss_bytes"] = peak_rss_bytes()
                if out is None:
                    row["correctness_pass"] = False
                    row["total_ms"] = wall_ms
                    rows.append(row)
                    continue
                h = output_hash(out.arrays, {})
                row.update({
                    "correctness_pass": bool(h == oracle_hash),
                    "total_ms": out.total_ms,
                    "plan_ms": out.stats.plan_ms,
                    "open_ms": out.stats.open_ms,
                    "read_ms": out.stats.read_ms,
                    "reconstruct_ms": out.stats.reconstruct_ms,
                    "logical_read_calls": out.stats.read_calls,
                    "required_unique_blocks": out.extra["required_unique_blocks"],
                    "planned_blocks": out.extra["planned_blocks"],
                    "planned_block_pixels": out.extra["planned_block_pixels"],
                    "required_block_pixels": out.extra["required_block_pixels"],
                    "output_pixels": sum((r.window[2] - r.window[0]) * (r.window[3] - r.window[1])
                                         for r in reqs),
                    "output_hash": h,
                    "os_read_bytes": io_delta(io0, io1).get("read_bytes"),
                    "strategy": json.dumps(out.extra["strategy"]),
                    "chosen": json.dumps(out.extra["chosen"]),
                    "predicted_ms": out.extra.get("predicted_ms"),
                    "max_span_blocks": max((u for p in out.extra["plan_notes"]
                                            for u in [p.get("group_stats", {}).get("span_blocks", 0)]),
                                           default=0),
                })
                # extra fields the V1.4 schema wants
                row["block_amplification"] = (row["planned_blocks"] / row["required_unique_blocks"]
                                              if row["required_unique_blocks"] else None)
                row["pixel_amplification"] = (row["planned_block_pixels"] / row["output_pixels"]
                                              if row["output_pixels"] else None)
                rows.append(row)
                log(f"{spec['wid']} rep{rep} {method} {row['total_ms']:.1f}ms "
                    f"req={len(reqs)} ok={row['correctness_pass']}")
        pd.DataFrame(rows).to_csv(csv_path, index=False)
        print(f"[{time.strftime('%H:%M:%S')}] {si+1}/{len(specs)} {spec['wid']} "
              f"req={len(reqs)} rows={len(rows)}", flush=True)
    df = pd.DataFrame(rows)
    df.to_csv(csv_path, index=False)
    try:
        df.to_parquet(csv_path.with_suffix(".parquet"), index=False)
    except Exception:
        pass
    write_json(ensure_dir(root / "results/v14/raw") / f"{run_id}.json",
               {"run_id": run_id, "experiment": exp, "dataset": dataset,
                "methods": methods, "reps": reps, "specs": len(specs),
                "model": model.to_dict(), "host": os.uname().nodename})
    return csv_path


# --------------------------------------------------------------------------- #
# summaries
# --------------------------------------------------------------------------- #
def summarize_access(experiment: str, out_root: str = "results/v14") -> Path:
    root = _root()
    files = sorted(root.glob(f"{out_root}/raw/{experiment}_*.csv"))
    if not files:
        raise FileNotFoundError(experiment)
    df = pd.concat([pd.read_csv(f) for f in files], ignore_index=True)
    ok = df[(df["status"] == "ok") & (df["correctness_pass"] == True)].copy()
    if not len(ok):
        raise RuntimeError("no correct runs")
    per = ok.groupby(["config_id", "cells", "method"])["total_ms"].median().reset_index()
    piv = per.pivot(index=["config_id", "cells"], columns="method", values="total_ms")
    rows = []
    for base in ("B3", "B5", "B6"):
        if base not in piv:
            continue
        for m in [c for c in piv.columns if c.startswith("Ours")]:
            sp = (piv[base] / piv[m]).replace([np.inf, -np.inf], np.nan).dropna()
            if not len(sp):
                continue
            rng = np.random.default_rng(20261202)
            boots = [np.median(rng.choice(sp.values, len(sp), replace=True))
                     for _ in range(2000)]
            rows.append({"experiment": experiment, "baseline": base, "method": m,
                         "configs": len(sp), "speedup_median": float(sp.median()),
                         "ci_lo": float(np.percentile(boots, 2.5)),
                         "ci_hi": float(np.percentile(boots, 97.5)),
                         "win_rate": float((sp > 1).mean())})
    pairs = pd.DataFrame(rows)
    # per-condition, per-method summary
    cond = ok.groupby(["experiment_id", "config_id", "cells", "method"]).agg(
        runs=("total_ms", "size"),
        total_ms_median=("total_ms", "median"),
        total_ms_p95=("total_ms", lambda s: float(s.quantile(0.95))),
        plan_ms_median=("plan_ms", "median"),
        read_ms_median=("read_ms", "median"),
        reconstruct_ms_median=("reconstruct_ms", "median"),
        logical_read_calls_median=("logical_read_calls", "median"),
        required_blocks_median=("required_unique_blocks", "median"),
        planned_blocks_median=("planned_blocks", "median"),
        block_amp_median=("block_amplification", "median"),
        pixel_amp_median=("pixel_amplification", "median"),
        asset_windows_median=("asset_window_requests", "median"),
        output_pixels_median=("output_pixels", "median"),
    ).reset_index()
    cond["output_mib_per_s"] = (cond["output_pixels_median"] * 4 / 2**20) / (cond["total_ms_median"] / 1e3)
    out = ensure_dir(root / out_root / "summaries")
    pairs.to_csv(out / f"{experiment}_pairwise.csv", index=False)
    cond.to_csv(out / f"{experiment}_conditions.csv", index=False)
    df.groupby(["status"]).size().reset_index(name="runs").to_csv(
        out / f"{experiment}_status.csv", index=False)
    return out / f"{experiment}_conditions.csv"
