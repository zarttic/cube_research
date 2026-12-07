"""Compare appending the latest observed year with rebuilding temporal postings."""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path
from statistics import median
from time import perf_counter_ns

import numpy as np
import pandas as pd
from pyroaring import BitMap

from dggs_aa.index_v15.layout import load_catalog, load_dataset
from dggs_aa.index_v15.temporal import AssetIndex, normalize_assets


def load_case(name):
    if name == "fixed_M3":
        frame, layouts = load_catalog(3, "fixed")
    else:
        frame, layouts = load_dataset(name)
    frame = normalize_assets(frame)
    canonical = {}
    aliases = {}
    for layout in layouts:
        geometry = (layout.crs, layout.affine, layout.width, layout.height)
        aliases[layout.layout_id] = canonical.setdefault(geometry, layout.layout_id)
    frame["layout_id"] = frame["layout_id"].map(aliases)
    latest = int(frame["year"].max())
    existing = frame.loc[frame.year < latest].copy()
    incoming = frame.loc[frame.year == latest].copy()
    old_layouts = sorted(existing.layout_id.unique().tolist())
    new_layouts = sorted(set(incoming.layout_id) - set(old_layouts))
    return latest, existing, incoming, old_layouts, new_layouts


def validate(index, frame, queries):
    layout_ids = np.asarray(index.layout_ids)
    for years, variables, sensors, subset in queries:
        matching = np.ones(len(frame), dtype=bool)
        for column, values in (("year", years), ("variable", variables), ("sensor", sensors)):
            if values is not None:
                matching &= frame[column].isin(values).to_numpy()
        eligible = set(frame.loc[matching, "layout_id"])
        bitmap = index.layout_bitmap(years, variables, sensors)
        assert set(layout_ids[list(bitmap)]) == eligible
        allowed = BitMap(subset)
        matching &= frame["layout_id"].isin(layout_ids[list(allowed)]).to_numpy()
        assert index.expand(allowed, years, variables, sensors).tolist() == np.flatnonzero(matching).tolist()


def benchmark(name, repeats, seed):
    year, existing, incoming, old_layouts, new_layouts = load_case(name)
    frame = pd.concat([existing, incoming], ignore_index=True)
    all_layouts = old_layouts + new_layouts
    rng = np.random.default_rng(seed)
    subset = rng.choice(len(all_layouts), size=max(1, len(all_layouts)//3), replace=False).tolist()
    choices = sorted(frame.variable.unique().tolist())
    years = sorted(frame.year.unique().tolist())
    queries = [
        (query_years, variables, sensors, layouts)
        for query_years in (None, [year], [years[0], year], [max(years) + 1])
        for variables in (None, choices[:1], choices, ["UNREGISTERED"])
        for sensors in (None, ["unknown"])
        for layouts in (list(range(len(all_layouts))), subset)
    ]
    append_ms = []
    rebuild_ms = []
    for rep in range(repeats):
        index = AssetIndex(existing, old_layouts)
        for arm in (("append", "rebuild") if rep % 2 == 0 else ("rebuild", "append")):
            start = perf_counter_ns()
            if arm == "append":
                index.append_assets(incoming, new_layouts)
                append_ms.append((perf_counter_ns() - start) / 1e6)
            else:
                rebuilt = AssetIndex(frame, all_layouts)
                rebuild_ms.append((perf_counter_ns() - start) / 1e6)
        assert index.layout_ids == rebuilt.layout_ids
        assert np.array_equal(index.layout_idx, rebuilt.layout_idx)
        assert index.year_var_layout == rebuilt.year_var_layout and index.by_lvy == rebuilt.by_lvy
    validate(index, frame, queries)
    return {
        "dataset": name, "year": year, "prior_assets": len(existing), "heldout_assets": len(incoming),
        "prev_layouts": len(old_layouts), "new_layouts": len(new_layouts),
        "heldout_assets_on_existing_layouts": int(incoming.layout_id.isin(old_layouts).sum()),
        "independent_checks": len(queries), "append_ms": append_ms, "rebuild_ms": rebuild_ms,
        "median_append_ms": median(append_ms), "median_rebuild_ms": median(rebuild_ms),
        "query_manifest_sha256": sha256(json.dumps(queries, sort_keys=True).encode()).hexdigest(),
        "query_manifest": queries,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--datasets", nargs="+", default=["D0_M", "D0_L", "D2", "fixed_M3"])
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--seed", type=int, default=20261204)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    cases = []
    with args.out.open("x") as stream:
        for name in args.datasets:
            case = benchmark(name, args.repeats, args.seed)
            cases.append(case)
            print(name, case["heldout_assets"], case["new_layouts"],
                  round(case["median_append_ms"], 3), round(case["median_rebuild_ms"], 3), flush=True)
        json.dump({"seed": args.seed, "repeats": args.repeats, "cases": cases}, stream, indent=2)


if __name__ == "__main__":
    main()
