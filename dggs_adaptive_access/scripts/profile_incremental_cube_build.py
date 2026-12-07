"""Compare incremental construction with a full rebuild on frozen D2 metadata."""

import argparse
from collections import defaultdict
import csv
from hashlib import sha256
from importlib.metadata import version
import io
import json
from pathlib import Path
import shlex
from statistics import median
import subprocess
import sys
import tarfile
from time import perf_counter

import h3
import pandas as pd
from pyroaring import BitMap
import shapely
from shapely.geometry import shape

from dggs_aa.core import Asset, Stopwatch, sha256_file, sha256_json
from dggs_aa.grid import (
    asset_footprint_4326, cell_polygon_lonlat, cell_polygon_projected, polygon_window,
)
from dggs_aa.index_v15.temporal import AssetIndex


WORKER = Path(__file__).with_name("profile_incremental_cube_build_worker.py")
WORKER_HOST = "10.136.1.13"
WORKER_ROOT = "/home/liyajun/projects/cube_research/dggs_adaptive_access"
ARMS = ("incremental", "rebuild")
GROUPS = ("prior", "existing_layout", "new_layout")


def layout_id(asset):
    return sha256_json((asset.crs, asset.transform, asset.width, asset.height))


def layout_footprint(asset):
    return shape(asset_footprint_4326(asset))


def interior_cell(asset):
    point = layout_footprint(asset).representative_point()
    return h3.latlng_to_cell(point.y, point.x, 8)


def read_assets(archive):
    with tarfile.open(archive, "r:gz") as snapshot:
        with snapshot.extractfile("data/real_v14/D2/assets.csv") as source:
            assets = [Asset.from_row(row) for row in csv.DictReader(io.TextIOWrapper(source))]
    result = {asset.asset_id: asset for asset in assets}
    if len(result) != len(assets):
        raise ValueError("D2 asset IDs are not unique")
    return result


def write_json(path, value):
    with path.open("x", encoding="utf-8") as output:
        json.dump(value, output, indent=2)
        output.write("\n")


def worker_call(task, inputs, logs):
    remote = shlex.join([
        "env", "OPENBLAS_NUM_THREADS=1", "OMP_NUM_THREADS=1",
        f"PYTHONPATH={WORKER_ROOT}/src",
        f"{WORKER_ROOT}/.venv/bin/python", "-B", "-c", WORKER.read_text(), task,
    ])
    with logs.open("x", encoding="utf-8") as errors:
        process = subprocess.run(
            ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
             "-o", "ConnectTimeout=8", WORKER_HOST, remote],
            input=json.dumps(inputs), stdout=subprocess.PIPE, stderr=errors,
            text=True, timeout=180,
        )
    if process.returncode:
        raise RuntimeError(f"{WORKER_HOST} {task} exited {process.returncode}; see {logs}")
    return json.loads(process.stdout)


def freeze(args, assets):
    last_year = max(asset.year for asset in assets.values())
    old_layouts = {layout_id(asset) for asset in assets.values() if asset.year < last_year}
    groups = {name: [] for name in GROUPS}
    for asset in assets.values():
        if asset.year < last_year:
            group = "prior"
        else:
            group = "existing_layout" if layout_id(asset) in old_layouts else "new_layout"
        groups[group].append(asset.asset_id)
    if not all(groups.values()):
        raise ValueError("Both incoming layout groups and a prior catalog are required")
    same = {layout_id(assets[key]) for key in groups["existing_layout"]}
    representatives = {layout_id(asset): asset for asset in assets.values()}
    variables = sorted({asset.variable for asset in assets.values()})
    query = {
        "years": sorted({asset.year for asset in assets.values()}),
        "variables": variables,
    }
    selections = []
    for group, keys in groups.items():
        candidates = [assets[key] for key in keys
                      if group != "prior" or layout_id(assets[key]) in same]
        for variable in variables:
            matching = sorted((asset for asset in candidates if asset.variable == variable),
                              key=lambda asset: (asset.year, asset.asset_id))
            selections.append([
                {"group": group, "cell": interior_cell(asset), "asset": asset.to_row(), "band": 1}
                for asset in matching
            ])
    source = worker_call("freeze", selections, args.freeze_log)
    samples = source["raster_samples"]
    query["cells"] = sorted({interior_cell(asset) for asset in representatives.values()} |
                            {sample["cell"] for sample in samples} |
                            {h3.latlng_to_cell(0, 0, 8)})
    manifest = {
        "archive_sha256": sha256_file(args.archive),
        "script_sha256": sha256_file(Path(__file__)),
        "worker_sha256": sha256_file(WORKER),
        "packages": {name: version(name) for name in ("h3", "pandas", "pyroaring", "shapely",
                                                     "rasterio", "numpy", "pyproj")},
        "python": sys.version.split()[0], "worker": source["versions"], "repeats": args.repeats,
        "last_year": last_year, "groups": groups, "query": query, "raster_samples": samples,
        "cache": "Grid boundaries are prepared once. Each build arm constructs its own catalog. "
                 "Worker page cache is not cleared and source hashes are checked before timing.",
        "sample_selection": "For each group and variable, consider assets in year and ID order. "
                            "Verify valid pixels at the representative cell or near the scene "
                            "centre using a coarse mask. Skip assets with no valid sample found.",
        "correctness": "Strict layout, sampled coverage, window and plan equality. "
                       "Independent per-asset plan scan and sampled native pixels, masks and statistics.",
    }
    write_json(args.manifest, manifest)
    print(f"Frozen {len(assets)} assets, {len(query['cells'])} cells and {len(samples)} COG samples")


class Cube:
    """A research catalog for the frozen H3 query cells."""

    def __init__(self, cells):
        self.cells = cells
        self.layouts = {}
        self.coverage = {}
        self.windows = defaultdict(dict)
        self.index = None

    def build(self, assets):
        clock = Stopwatch()
        new_layouts = {}
        rows = []
        for asset in assets:
            lid = layout_id(asset)
            if lid not in self.layouts:
                self.layouts[lid] = asset
                new_layouts[lid] = asset
            rows.append({"asset_id": asset.asset_id, "year": asset.year,
                         "variable": asset.variable, "layout_id": lid})
        frame = pd.DataFrame(rows)
        registration_ms = clock.lap_ms()
        if self.index is None:
            self.index = AssetIndex(frame, list(new_layouts))
        else:
            self.index.append_assets(frame, new_layouts)
        postings_ms = clock.lap_ms()
        for lid, asset in new_layouts.items():
            footprint = layout_footprint(asset)
            self.coverage[lid] = [cell for cell, polygon in self.cells.items() if footprint.intersects(polygon)]
        coverage_ms = clock.lap_ms()
        window_rows = 0
        for lid, asset in new_layouts.items():
            for cell in self.coverage[lid]:
                window = polygon_window(cell_polygon_projected(cell, asset), asset)
                if window is not None:
                    self.windows[cell][lid] = window
                    window_rows += 1
        return {
            "registered_assets": len(rows), "built_layouts": len(new_layouts),
            "coverage_pairs_tested": len(new_layouts) * len(self.cells),
            "built_windows": window_rows, "registration_ms": registration_ms,
            "postings_ms": postings_ms, "coverage_ms": coverage_ms,
            "windows_ms": clock.lap_ms(), "build_ms": clock.ms(),
        }

    def plan(self, query):
        plan = []
        for cell in self.cells:
            windows = self.windows.get(cell, {})
            available = BitMap(self.index.layout_pos[lid] for lid in windows)
            rows = self.index.expand(available, query["years"], query["variables"])
            for row, key in zip(rows, self.index.asset_ids(rows)):
                lid = self.index.layout_ids[self.index.layout_idx[row]]
                plan.append((cell, key, windows[lid]))
        return sorted(plan)

    def directory(self):
        return {"layout_ids": sorted(self.layouts), "coverage": self.coverage, "windows": self.windows}


def independent_plan(assets, cells, query):
    plan = []
    for asset in assets:
        if asset.year not in query["years"] or asset.variable not in query["variables"]:
            continue
        footprint = layout_footprint(asset)
        for cell, polygon in cells.items():
            if footprint.intersects(polygon):
                window = polygon_window(cell_polygon_projected(cell, asset), asset)
                if window is not None:
                    plan.append((cell, asset.asset_id, window))
    return sorted(plan)


def compare_group(case, prior, incoming, cells, query, repeats, raw):
    stages = ("registration_ms", "postings_ms", "coverage_ms", "windows_ms", "build_ms", "plan_ms")
    reference = independent_plan(prior + incoming, cells, query)
    rows = {arm: [] for arm in ARMS}
    ratios = []
    for trial in range(repeats):
        existing = Cube(cells)
        existing.build(prior)
        existing_bytes = len(json.dumps(existing.directory(), separators=(",", ":"), sort_keys=True))
        for arm in ARMS[::1 if trial % 2 == 0 else -1]:
            incremental = arm == "incremental"
            cube = existing if incremental else Cube(cells)
            record = cube.build(incoming if incremental else prior + incoming)
            start = perf_counter()
            plan = cube.plan(query)
            record["plan_ms"] = (perf_counter() - start) * 1000
            directory = json.dumps(cube.directory(), separators=(",", ":"), sort_keys=True)
            record.update(
                case=case, arm=arm, trial=trial + 1, plan_records=len(plan),
                directory_bytes=len(directory), initial_directory_bytes=existing_bytes,
                directory_sha256=sha256(directory.encode()).hexdigest(),
                plan_sha256=sha256_json(plan), correct=plan == reference,
            )
            print(json.dumps(record), file=raw, flush=True)
            rows[arm].append(record)
        pair = [rows[arm][-1] for arm in ARMS]
        if not all(row["correct"] for row in pair) or pair[0]["directory_sha256"] != pair[1]["directory_sha256"]:
            raise RuntimeError(f"{case} trial {trial + 1}: inconsistent plan or directory")
        ratios.append(pair[1]["build_ms"] / pair[0]["build_ms"])
    summary = {arm: {**{field: median(row[field] for row in rows[arm]) for field in stages},
                     **{field: rows[arm][0][field] for field in (
                         "built_layouts", "built_windows", "registered_assets",
                         "coverage_pairs_tested", "directory_bytes", "initial_directory_bytes",
                         "plan_records", "plan_sha256",
                     )}} for arm in ARMS}
    summary["paired_build_speedup"] = median(ratios)
    return summary, plan


def run(args, assets):
    manifest = json.loads(args.manifest.read_text())
    if (sha256_file(args.archive) != manifest["archive_sha256"] or
            sha256_file(Path(__file__)) != manifest["script_sha256"] or
            sha256_file(WORKER) != manifest["worker_sha256"]):
        raise ValueError("Archived input or a script differs from the frozen manifest")
    actual_packages = {name: version(name) for name in manifest["packages"]}
    if actual_packages != manifest["packages"] or sys.version.split()[0] != manifest["python"]:
        raise ValueError("Local runtime differs from the frozen manifest")
    query = manifest["query"]
    cells = {cell: cell_polygon_lonlat(cell) for cell in query["cells"]}
    groups = {key: [assets[name] for name in names] for key, names in manifest["groups"].items()}
    prior = groups["prior"]
    args.out.mkdir()
    comparisons = {}
    with (args.out / "build.jsonl").open("x", encoding="utf-8") as raw:
        for case in GROUPS[1:]:
            summary, plan = compare_group(case, prior, groups[case], cells, query, manifest["repeats"], raw)
            comparisons[case] = summary
            plan_path = args.out / f"{case}.plan.json"
            write_json(plan_path, plan)

    worker_windows = {}
    for case in GROUPS[1:]:
        plan = json.loads((args.out / f"{case}.plan.json").read_text())
        by_key = {(cell, asset_id): window for cell, asset_id, window in plan}
        worker_windows[case] = [dict(sample, window=by_key[sample["cell"], sample["asset"]["asset_id"]])
                                for sample in manifest["raster_samples"] if sample["group"] in ("prior", case)]
    worker = worker_call(
        "compare", {"cases": worker_windows, "frozen": manifest["worker"]},
        args.out / "worker.stderr.log",
    )
    write_json(args.out / "worker.json", worker)
    write_json(args.out / "summary.json", {
        "manifest_sha256": sha256_file(args.manifest),
        "comparisons": comparisons, "worker": worker["summary"],
    })
    if not all(result["correct"] and result["incoming_valid_pixels"] for result in worker["summary"].values()):
        raise RuntimeError("The sampled worker results did not match or had no valid pixels")
    for case, summary in comparisons.items():
        print(case, f"{summary['paired_build_speedup']:.2f}x", worker["summary"][case], flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", required=True, type=Path)
    parser.add_argument("--manifest", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--freeze-log", type=Path)
    mode.add_argument("--out", type=Path)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    assets = read_assets(args.archive)
    if args.freeze_log is not None:
        freeze(args, assets)
    else:
        run(args, assets)


if __name__ == "__main__":
    main()
