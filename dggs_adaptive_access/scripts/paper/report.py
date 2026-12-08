"""Rebuild the manuscript's tables and quantitative plot from archived trials."""
from __future__ import annotations

import argparse
import csv
import itertools
import json
from collections import defaultdict
from pathlib import Path
from statistics import median

METHODS = ("B3", "B4", "B11", "B6", "EXACT")
ASSETS = {256: "合成 256", 512: "合成 512"}
SCENARIOS = {"compact": "紧邻", "scattered": "散布", "repeated": "重复"}


def expected_groups(protocol: str):
    keys = set()
    if protocol == "main":
        assets = ("synthetic_b256", "synthetic_b512", "sentinel")
        scenarios, resolutions, sizes = tuple(SCENARIOS), (8, 9), (8, 32, 128)
        for block, scenario, draw, cache in itertools.product(
            (256, 512), ("contiguous", "separated"), range(3), ("1", "32")
        ):
            keys.add((f"synthetic_b{block}", f"controlled_{scenario}_b{block}_d{draw}", cache))
    elif protocol == "mock-worker":
        assets = ("mock_1", "mock_2")
        scenarios, resolutions, sizes = ("compact", "scattered"), (8,), (8, 32)
    else:
        raise ValueError(f"unknown study protocol: {protocol}")
    for aid, scenario, res, size, draw in itertools.product(assets, scenarios, resolutions, sizes, range(3)):
        keys.add((aid, f"h3_{scenario}_r{res}_n{size}_d{draw}", "32"))
    return keys


def load(path: Path):
    manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
    if manifest["status"] != "complete" or manifest["failures"]:
        raise ValueError("only complete, validated campaign data can be reported")
    groups = defaultdict(list)
    with (path / "trials.csv").open(encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    if len(rows) != manifest["trials"]:
        raise ValueError("trial count mismatch")
    for row in rows:
        key = tuple(row[k] for k in ("asset", "query_id", "cache_mib"))
        groups[key].append(row)
    if len({key[:2] for key in groups}) != manifest["cases"]:
        raise ValueError("query count mismatch")
    expected = expected_groups(manifest["protocol"])
    if groups.keys() != expected:
        raise ValueError(f"wrong study coverage: {len(expected - groups.keys())} missing, "
                         f"{len(groups.keys() - expected)} unexpected")
    if tuple(manifest["methods"]) != METHODS or manifest["repeats"] != 5:
        raise ValueError("unexpected methods or repeat count")
    pairs = []
    for key, group in sorted(groups.items()):
        obs = {(int(r["round"]), r["method"]): r for r in group}
        expect = set(itertools.product(range(manifest["repeats"]), METHODS))
        if obs.keys() != expect or len(obs) != len(group):
            raise ValueError(f"missing or duplicate paired trials: {key}")
        invariant = ("asset", "block_width", "block_height", "scenario", "resolution", "windows",
                     "unique_blocks", "block_touches", "bounding_blocks", "exact_rectangles", "itemsize",
                     "draw", "output_sha256")
        if any(len({row[k] for row in group}) != 1 for k in invariant):
            raise ValueError(f"different inputs or native outputs: {key}")
        first = group[0]
        if any(r["status"] != "ok" or len(r["output_sha256"]) != 64 for r in group):
            raise ValueError(f"incorrect output: {key}")
        n, u, k = (int(first[v]) for v in ("windows", "unique_blocks", "exact_rectangles"))
        if not (0 < k <= u <= int(first["bounding_blocks"]) and u <= int(first["block_touches"])):
            raise ValueError(f"inconsistent block topology: {key}")
        for rnd in range(manifest["repeats"]):
            if {int(obs[rnd, m]["order"]) for m in METHODS} != set(range(len(METHODS))):
                raise ValueError(f"invalid randomized order: {key}")
            for method, calls in zip(METHODS, (n, 1, (n + 7) // 8, u, k), strict=True):
                row = obs[rnd, method]
                if int(row["read_calls"]) != calls or int(row["opened_assets"]) != 1:
                    raise ValueError(f"unexpected plan call count: {key}/{method}")
            if obs[rnd, "B6"]["api_pixels"] != obs[rnd, "EXACT"]["api_pixels"]:
                raise ValueError(f"EXACT changed the API pixel volume of B6: {key}")
        times = {m: [int(obs[rnd, m]["total_ns"]) for rnd in range(manifest["repeats"])]
                 for m in METHODS}
        if any(x <= 0 for t in times.values() for x in t):
            raise ValueError(f"nonpositive time: {key}")
        block_width = int(first["block_width"])
        aid = first["asset"]
        asset = ({"sentinel": "Sentinel-2", "mock_1": "Albedo", "mock_2": "NDVI"}[aid]
                 if not aid.startswith("synthetic_") else ASSETS[block_width])
        pairs.append({
            "asset": asset, "scenario": first["scenario"], "resolution": int(first["resolution"]),
            "query_id": key[1], "cache": int(key[2]), "draw": int(first["draw"]), "n": n, "u": u, "k": k,
            "s": int(first["block_touches"]), "box": int(first["bounding_blocks"]),
            "times_ms": {m: median(times[m]) * 1e-6 for m in METHODS},
            "vs_b3": {m: median(b / t for b, t in zip(times["B3"], times[m], strict=True)) for m in METHODS},
            "b6_over_exact": median(b / t for b, t in zip(times["B6"], times["EXACT"], strict=True)),
            "exact_over_b3_pixels": int(obs[0, "EXACT"]["api_pixels"]) / int(obs[0, "B3"]["api_pixels"]),
        })
    return manifest, pairs


def emit_table(fh, name, rows):
    fh.write(f"#let {name} = (\n")
    for row in rows:
        fh.write("  (" + ", ".join(json.dumps(str(v), ensure_ascii=False) for v in row) + "),\n")
    fh.write(")\n")


def group_by(items, *fields):
    groups = defaultdict(list)
    for item in items:
        groups[tuple(item[k] for k in fields)].append(item)
    return groups


def plot(h3, dest):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    colors = {"B4": "#a8541c", "B11": "#745cac", "B6": "#6e7478", "EXACT": "#00767b"}
    markers = {"B4": "s", "B11": "^", "B6": "x", "EXACT": "o"}
    names = {"compact": "Compact", "scattered": "Scattered", "repeated": "Repeated"}
    fig, axes = plt.subplots(1, 3, figsize=(7.1, 2.45), sharey=True, layout="constrained")
    for ax, scenario in zip(axes, SCENARIOS, strict=True):
        instances = [r for r in h3 if r["scenario"] == scenario and r["asset"] == "Sentinel-2"]
        for offset, m in enumerate(colors):
            xs, ys = [], []
            for r in instances:
                nominal_n = int(r["query_id"].rsplit("_", 2)[1][1:])
                xs.append((8, 32, 128).index(nominal_n) + (offset - 1.5) * 0.1
                          + (r["resolution"] - 8.5) * 0.024 + (r["draw"] % 3 - 1) * 0.007)
                ys.append(r["vs_b3"][m])
            ax.scatter(xs, ys, marker=markers[m], s=18, linewidths=0.8,
                       color=colors[m], alpha=0.76, label=m)
        ax.axhline(1, ls="--", color="#1c252b", lw=0.8)
        ax.set(title=names[scenario], yscale="log", xticks=range(3), xticklabels=(8, 32, 128))
        ax.grid(axis="y", which="major", alpha=0.2)
        ax.spines[["right", "top"]].set_visible(False)
    axes[0].set_ylabel("B3 time / method time", fontsize=9)
    fig.supxlabel("Distinct H3 cells per query", fontsize=9)
    handles, labels = axes[-1].get_legend_handles_labels()
    fig.legend(handles, labels, loc="outside upper center", ncol=4, frameon=False, fontsize=8)
    fig.savefig(dest, dpi=240)
    plt.close(fig)


def report(source: Path, dest: Path, worker: Path | None):
    manifest, cases = load(source)
    worker_manifest, worker_cases = load(worker) if worker else ({}, [])
    dest.mkdir(parents=True, exist_ok=True)
    h3 = [r for r in cases if r["resolution"]]
    controlled = [r for r in cases if not r["resolution"]]
    h_groups = group_by(h3, "asset", "scenario")
    ctrl_groups = group_by(controlled, "asset", "scenario", "cache")
    h_rows = []
    for (a, s), rs in h_groups.items():
        values = [median(r["vs_b3"][m] for r in rs) for m in METHODS[1:]]
        wins = sum(r["vs_b3"]["EXACT"] > 1 for r in rs)
        direct = median(r["b6_over_exact"] for r in rs)
        h_rows.append((a, SCENARIOS[s], len(rs), *(f"{v:.2f}" for v in values),
                       f"{direct:.2f}", f"{wins}/{len(rs)}"))
    worker_rows = []
    for (a, s), rs in group_by(worker_cases, "asset", "scenario").items():
        worker_rows.append((a, SCENARIOS[s], len(rs), f"{median(r['vs_b3']['EXACT'] for r in rs):.2f}",
                            f"{median(r['b6_over_exact'] for r in rs):.2f}"))
    c_rows = []
    for (a, s, cache), rs in ctrl_groups.items():
        b6 = median(r["b6_over_exact"] for r in rs)
        b3 = median(r["vs_b3"]["EXACT"] for r in rs)
        name = {"contiguous": "连续", "separated": "隔离"}[s]
        c_rows.append((a, name, cache, int(median(r["u"] for r in rs)),
                       int(median(r["k"] for r in rs)), f"{b6:.2f}", f"{b3:.2f}"))
    with (dest / "results.typ").open("w", encoding="utf-8") as fh:
        emit_table(fh, "controlled", c_rows)
        emit_table(fh, "h3-results", h_rows)
        emit_table(fh, "worker-results", worker_rows)
        fh.write(f"#let worker-trials = \"{worker_manifest.get('trials', 0)}\"\n")
        for symbol, value in [("trial-count", manifest["trials"]), ("h3-count", len(h3)),
                              ("controlled-count", len(controlled)), ("case-count", manifest["cases"])]:
            fh.write(f"#let {symbol} = \"{value}\"\n")
    (source / "queries.json").write_text(json.dumps(cases, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if worker:
        (worker / "queries.json").write_text(json.dumps(worker_cases, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    plot(h3, dest / "sentinel.png")
    print(f"Validated {manifest['trials']} raw trials; {len(h3)} H3 and {len(controlled)} controlled query-cache pairs")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("dest", type=Path)
    parser.add_argument("--worker", type=Path)
    args = parser.parse_args()
    report(args.source, args.dest, args.worker)


if __name__ == "__main__":
    main()
