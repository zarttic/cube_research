"""Screen matched local COG and Zarr layouts using assets already on the workers."""

import argparse
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import shlex
from statistics import median
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter

import rasterio
from rasterio.shutil import copy
from rasterio.windows import Window

from sandcube.errors import CubeError
from sandcube.geo import cell_polygon, conservative_window


ARMS = ("original", "cog_256", "zarr_256")


def collect_windows(path, cases):
    with rasterio.open(path) as src:
        info = {"shape": src.shape, "dtype": src.dtypes[0], "transform": tuple(src.transform),
                "crs": str(src.crs), "nodata": str(src.nodata)}
        windows = {}
        for case in cases:
            found = []
            for cell in case["cells"]:
                try:
                    found.append(conservative_window(cell_polygon(cell), info["crs"], src.transform,
                                                     src.width, src.height))
                except CubeError as error:
                    if error.code != "CUBE_OUTSIDE_ASSET":
                        raise
            windows[case["name"]] = found
    return info, windows


def read(path, windows):
    digest = sha256()
    elapsed = 0.
    pixels = 0
    valid_pixels = 0
    start = perf_counter()
    with rasterio.open(path) as source:
        open_ms = (perf_counter() - start) * 1000
        meta = {"shape": source.shape, "dtype": source.dtypes[0], "transform": tuple(source.transform),
                "crs": str(source.crs), "nodata": str(source.nodata)}
        for r0, c0, r1, c1 in windows:
            window = Window(c0, r0, c1 - c0, r1 - r0)
            tick = perf_counter()
            values = source.read(1, window=window)
            mask = source.read_masks(1, window=window)
            elapsed += (perf_counter() - tick) * 1000
            digest.update(values.tobytes())
            digest.update(mask.tobytes())
            pixels += values.size
            valid_pixels += int((mask != 0).sum())
        return {"sha256": digest.hexdigest(), "open_ms": open_ms, "read_ms": elapsed,
                "pixels": pixels, "valid_pixels": valid_pixels, "metadata": meta, "block": source.block_shapes[0],
                "mask_flags": [member.name for member in source.mask_flag_enums[0]]}


def build_formats(directory, asset, host, cases, repeats):
    source = directory / "source.tif"
    with source.open("xb") as file:
        subprocess.run(["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                        "-o", "ConnectTimeout=8", f"liyajun@{host}",
                        shlex.join(["cat", "--", asset["path"]])], stdout=file, check=True)
    with source.open("rb") as file:
        source_hash = file_digest(file, "sha256").hexdigest()
    if source_hash != asset["sha256"]:
        raise ValueError(f"{asset['id']} differs from the frozen execution fixture")
    meta, windows = collect_windows(source, cases)
    copies = {"original": source, "cog_256": directory / "candidate.tif",
              "zarr_256": directory / "candidate.zarr"}
    encoding = {"original": 0.}
    for arm, driver, options in (
        ("cog_256", "COG", {"BLOCKSIZE": 256, "OVERVIEWS": "NONE", "COMPRESS": "DEFLATE",
                            "LEVEL": 6, "NUM_THREADS": "1"}),
        ("zarr_256", "Zarr", {"FORMAT": "ZARR_V3", "BLOCKSIZE": "256,256", "COMPRESS": "GZIP",
                              "GZIP_LEVEL": 6}),
    ):
        start = perf_counter()
        try:
            copy(source, copies[arm], driver=driver, **options)
        except Exception as error:
            raise RuntimeError(f"{asset['id']} {arm} failed") from error
        encoding[arm] = (perf_counter() - start) * 1000
    zarr_metadata = json.loads((copies["zarr_256"] / "candidate" / "zarr.json").read_text())
    codec = [{"name": c["name"], "configuration": c.get("configuration", {})}
             for c in zarr_metadata["codecs"]]
    sizes = {}
    for arm, path in copies.items():
        files = [path] if path.is_file() else [p for p in path.rglob("*") if p.is_file()]
        sizes[arm] = {"files": len(files), "bytes": sum(p.stat().st_size for p in files),
                      "encoding_ms": encoding[arm]}
    rows = []
    for case_name, selected in windows.items():
        reference = read(source, selected)
        if not reference["pixels"]:
            raise ValueError(f"{asset['id']} {case_name} has no selected pixels")
        for repeat in range(repeats):
            offset = repeat % len(ARMS)
            for arm in ARMS[offset:] + ARMS[:offset]:
                row = read(copies[arm], selected)
                rows.append({**row, "arm": arm, "repeat": repeat, "case": case_name,
                             "correct": row["metadata"] == meta and row["sha256"] == reference["sha256"]})
    return {"asset": asset["id"], "source_sha256": source_hash, "windows": windows, "sizes": sizes,
            "zarr_codecs": codec, "rows": rows,
            "medians": [{"case": name, "arm": arm,
                         "effective_ms": median(r["read_ms"] + r["open_ms"] for r in rows
                                                if r["case"] == name and r["arm"] == arm)}
                        for name in windows for arm in ARMS]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--execution", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    raw = args.manifest.read_bytes()
    manifest = json.loads(raw)
    cases = [case for case in manifest["cases"] if case["name"] in ("sparse", "dense")]
    results = []
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.Env(GDAL_CACHEMAX=64 * 2**20, GDAL_NUM_THREADS="1"):
        for node in manifest["nodes"]:
            with (args.execution / f"{node['name']}.jsonl").open(encoding="utf-8") as file:
                worker = json.loads(next(file))
                reference = next(row for row in map(json.loads, file)
                                 if row["type"] == "reference" and row["case"] == "dense")
            valid_counts = {}
            for key, (count, _, _) in reference["facts"].items():
                asset_id = key.split("|", 1)[0]
                valid_counts[asset_id] = valid_counts.get(asset_id, 0) + count
            fixture = max(worker["assets"], key=lambda asset: valid_counts.get(asset["id"], 0))
            if not valid_counts.get(fixture["id"], 0):
                raise ValueError(f"{node['name']} has no fixture with valid pixels in the dense case")
            with TemporaryDirectory(prefix="cube-storage-", dir=args.out.parent) as tmp:
                result = build_formats(Path(tmp), fixture, node["host"], cases, args.repeats)
            results.append(result)
            print(fixture["id"], sum(r["correct"] for r in result["rows"]), flush=True)
    summary = {"case_manifest_sha256": sha256(raw).hexdigest(),
               "gdal_version": rasterio.__gdal_version__, "source_cache": "as-is",
               "host": os.uname().nodename, "results": results}
    with args.out.open("x", encoding="utf-8") as file:
        json.dump(summary, file, indent=2)
    if not all(row["correct"] for case in results for row in case["rows"]):
        raise SystemExit(f"Storage correctness mismatch. See {args.out}")


if __name__ == "__main__":
    main()
