"""Replay annual and matched-layout additions on the existing D0 mock COGs."""

import argparse
from collections import defaultdict
import csv
from dataclasses import replace
import gzip
from hashlib import sha256
from importlib.metadata import version
import io
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tarfile

import h3
import pandas as pd

from dggs_aa.core import Asset, sha256_file
from dggs_aa.grid import cell_polygon_lonlat
from profile_incremental_cube_build import (
    WORKER, WORKER_HOST, WORKER_ROOT, compare_group, interior_cell, layout_id,
    worker_call, write_json,
)


DATASETS = ("D0_M", "D0_L")
CASES = {
    "annual_existing": ("existing_layout", "new_layout"),
    "matched_existing": ("existing_layout",),
    "matched_new": ("new_layout",),
}
LOCAL_SOURCES = tuple(Path(name) for name in (
    "src/dggs_aa/core.py", "src/dggs_aa/grid.py", "src/dggs_aa/index_v15/temporal.py",
))


def load_catalogs(archive):
    catalogs = {}
    hashes = {}
    with tarfile.open(archive, "r:gz") as snapshot:
        for dataset in DATASETS:
            base = f"data/cog_v14/{dataset}"
            tables = {}
            for name in ("assets.csv", "layouts.parquet"):
                key = f"{base}/{name}"
                with snapshot.extractfile(key) as source:
                    tables[name] = source.read()
                hashes[key] = sha256(tables[name]).hexdigest()
            layouts = pd.read_parquet(io.BytesIO(tables["layouts.parquet"])).set_index("layout_id")
            asset_rows = csv.DictReader(io.StringIO(tables["assets.csv"].decode("utf-8")))
            assets = []
            used = set()
            for row in asset_rows:
                asset = Asset.from_row(row)
                layout = layouts.loc[asset.scene]
                if (asset.crs, asset.width, asset.height) != (layout.crs, layout.width, layout.height):
                    raise ValueError(f"{asset.asset_id}: asset catalog and layout table differ")
                if asset.asset_id in used:
                    raise ValueError(f"{dataset}: duplicate asset {asset.asset_id}")
                used.add(asset.asset_id)
                assets.append(replace(asset, transform=tuple(float(val) for val in layout.affine)))
            catalogs[dataset] = assets
    return catalogs, hashes


def worker_metadata(expected, assets):
    paths = [f"{WORKER_ROOT}/{key}" for key in expected]
    script = (
        "import json, os, sys\n"
        "for path, size in json.load(sys.stdin).items():\n"
        "    if os.stat(path).st_size != size:\n"
        "        raise ValueError(f'{path}: wrong COG size')\n"
    )
    command = shlex.join(["sha256sum", *paths])
    checksums = remote_read(command).splitlines()
    actual = {Path(path).relative_to(WORKER_ROOT).as_posix(): digest
              for digest, path in (line.split(None, 1) for line in checksums)}
    if actual != expected:
        raise ValueError("Worker catalog differs from the frozen metadata snapshot")
    all_files = {asset.uri: asset.file_size for catalog in assets.values() for asset in catalog}
    remote_read(shlex.join(["python3", "-B", "-c", script]), json.dumps(all_files))
    return {"metadata_sha256": actual, "verified_cog_sizes": len(all_files)}


def remote_read(command, inputs=None):
    return subprocess.run(
        ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
         "-o", "ConnectTimeout=8", WORKER_HOST, command],
        input=inputs, stdout=subprocess.PIPE, text=True, timeout=180, check=True,
    ).stdout


def choose_cases(assets, repeats, freeze_log):
    years = sorted({asset.year for asset in assets})
    last_year = years[-1]
    variables = sorted({asset.variable for asset in assets})
    representatives = {asset.scene: asset for asset in assets}
    if len({layout_id(asset) for asset in representatives.values()}) != len(representatives):
        raise ValueError("Mock scene IDs must represent distinct strict layouts")
    regions = defaultdict(list)
    centers = {}
    for scene, asset in sorted(representatives.items()):
        regions[scene.split("_", 1)[0]].append(scene)
        centers[scene] = interior_cell(asset)
    existing = {scenes[0] for scenes in regions.values()}
    heldout = {scenes[-1] for scenes in regions.values()}
    if existing & heldout:
        raise ValueError("Each region needs two distinct layouts for matched additions")

    sample_candidates = []
    for asset in assets:
        if asset.scene in existing and asset.year in (years[0], years[-2]):
            group = "prior"
        elif asset.year == last_year and asset.scene in existing:
            group = "existing_layout"
        elif asset.year == last_year and asset.scene in heldout:
            group = "new_layout"
        else:
            continue
        row = asset.to_row()
        row["transform"] = ",".join(repr(coordinate) for coordinate in asset.transform)
        sample_candidates.append([{
            "group": group, "cell": centers[asset.scene], "asset": row, "band": 1,
        }])
    frozen = worker_call("freeze", sample_candidates, freeze_log)
    cells = {h3.latlng_to_cell(0, 0, 8)}
    for center in centers.values():
        cells.add(center)
        cells.update(sorted(set(h3.grid_disk(center, 1)) - {center})[:3])
    cells.update(sample["cell"] for sample in frozen["raster_samples"])
    return {
        "assets": len(assets), "layouts": len(centers), "repeats": repeats,
        "existing_scenes": sorted(existing), "heldout_scenes": sorted(heldout),
        "last_year": last_year, "worker": frozen["versions"], "samples": frozen["raster_samples"],
        "query": {"cells": sorted(cells), "years": [years[0], 2012, years[-2], last_year],
                  "variables": variables},
    }


def sources():
    entry = Path(__file__)
    root = entry.resolve().parent.parent
    paths = (entry, WORKER, entry.with_name("profile_incremental_cube_build.py"),
             *(root / path for path in LOCAL_SOURCES))
    return {path.resolve().relative_to(root).as_posix(): sha256_file(path) for path in paths}


def runtime():
    return {"python": sys.version.split()[0], **{
        name: version(name) for name in ("numpy", "pandas", "h3", "pyproj", "shapely", "rasterio", "pyroaring", "pyarrow")
    }}


def freeze(args, catalogs, hashes):
    args.freeze_dir.mkdir()
    inventory = worker_metadata(hashes, catalogs)
    datasets = {}
    for dataset, assets in catalogs.items():
        spec = choose_cases(assets, args.repeats, args.freeze_dir / f"{dataset}.freeze.worker.log")
        datasets[dataset] = spec
        print(f"{dataset}: {spec['assets']} assets, {spec['layouts']} layouts, "
              f"{len(spec['query']['cells'])} cells, {len(spec['samples'])} COG windows", flush=True)
    write_json(args.manifest, {
        "archive_sha256": sha256_file(args.archive), "sources": sources(), "runtime": runtime(),
        "worker_host": WORKER_HOST, "source_catalogs": inventory, "datasets": datasets,
        "cases": CASES,
        "cache": "Worker page cache stays as found. File hashes are checked outside measurements. "
                 "A fresh prior catalog for each pair and precomputed H3 boundaries.",
        "correctness": "Both plans match a per-asset scan. Coverage and windows match the rebuild. "
                       "COG samples compare native pixel and valid mask hashes, count and sum.",
    })


def run_dataset(dataset, spec, assets, out):
    existing, heldout = set(spec["existing_scenes"]), set(spec["heldout_scenes"])
    query = spec["query"]
    cells = {cell: cell_polygon_lonlat(cell) for cell in query["cells"]}
    prior = [asset for asset in assets if asset.year < spec["last_year"]]
    annual = [asset for asset in assets if asset.year == spec["last_year"]]
    matched_prior = [asset for asset in prior if asset.scene not in heldout]
    inputs = {
        "annual_existing": (prior, annual),
        "matched_existing": (matched_prior, [asset for asset in annual if asset.scene in existing]),
        "matched_new": (matched_prior, [asset for asset in annual if asset.scene in heldout]),
    }
    results, worker_windows = {}, {}
    with (out / f"{dataset}.build.jsonl").open("x", encoding="utf-8") as raw:
        for case, (base, incoming) in inputs.items():
            print(f"{dataset}/{case}: {len(base)} + {len(incoming)} assets", flush=True)
            result, plan = compare_group(case, base, incoming, cells, query, spec["repeats"], raw)
            results[case] = {"base_assets": len(base), "incoming_assets": len(incoming), **result}
            with gzip.open(out / f"{dataset}.{case}.plan.json.gz", "xt", encoding="utf-8") as output:
                json.dump(plan, output, separators=(",", ":"))
            by_key = {(cell, asset): window for cell, asset, window in plan}
            wanted = ("prior", *CASES[case])
            worker_windows[case] = [
                dict(sample, window=by_key[sample["cell"], sample["asset"]["asset_id"]])
                for sample in spec["samples"] if sample["group"] in wanted
            ]
            print(f"{dataset}/{case}: {result['paired_build_speedup']:.2f}x", flush=True)
    worker = worker_call("compare", {"cases": worker_windows, "frozen": spec["worker"]},
                         out / f"{dataset}.worker.stderr.log")
    write_json(out / f"{dataset}.worker.json", worker)
    if not all(row["correct"] and row["incoming_valid_pixels"] for row in worker["summary"].values()):
        raise RuntimeError(f"{dataset}: COG sample verification failed")
    result = {"cells": len(cells), "comparisons": results, "worker": worker["summary"]}
    write_json(out / f"{dataset}.summary.json", result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", required=True, type=Path)
    parser.add_argument("--manifest", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--freeze-dir", type=Path)
    mode.add_argument("--out", type=Path)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    catalogs, hashes = load_catalogs(args.archive)
    if args.freeze_dir:
        freeze(args, catalogs, hashes)
    else:
        manifest = json.loads(args.manifest.read_text())
        if (manifest["archive_sha256"] != sha256_file(args.archive) or
                manifest["sources"] != sources() or manifest["runtime"] != runtime()):
            raise ValueError("Archive, source files or local runtime differ from the frozen manifest")
        if manifest["source_catalogs"] != worker_metadata(hashes, catalogs):
            raise ValueError("Worker inventory differs from the frozen manifest")
        args.out.mkdir()
        datasets = {dataset: run_dataset(dataset, spec, catalogs[dataset], args.out)
                    for dataset, spec in manifest["datasets"].items()}
        write_json(args.out / "summary.json", {
            "manifest_sha256": sha256_file(args.manifest), "datasets": datasets,
        })


if __name__ == "__main__":
    main()
