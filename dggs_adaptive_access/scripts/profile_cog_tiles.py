"""Verify and time native windows from two lossless COG tile layouts."""

import argparse
from hashlib import file_digest, sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns

import rasterio
from rasterio.shutil import copy
from rasterio.windows import Window

from benchmark_indexed_read import reference_rows
from dggs_aa.index_v15.adapters import make_adapter


DEFAULT_ASSETS = ("LC08_L2SP_119032_20180717_02_T1_Albedo", "LC08_L2SP_119032_20180802_02_T1_NDVI")


def fixtures(manifest, query_id, asset_ids):
    payload = json.loads(manifest)
    query = next(q for q in payload["queries"] if q["id"] == query_id)
    assets = reference_rows(Path(payload["dataset"]), make_adapter("h3"), query)
    for asset_id in asset_ids:
        asset, rows = assets[asset_id]
        yield asset, list(dict.fromkeys(row[2] for row in rows))


def native_read(path, windows):
    digest = sha256()
    read_ns = mask_ns = 0
    with rasterio.open(path) as src:
        meta = {"shape": src.shape, "dtype": src.dtypes[0], "transform": tuple(src.transform),
                "crs": str(src.crs), "nodata": str(src.nodata), "block": src.block_shapes[0],
                "compression": src.compression.value if src.compression else None,
                "mask_flags": [flag.name for flag in src.mask_flag_enums[0]],
                "overviews": src.overviews(1)}
        block_h, block_w = src.block_shapes[0]
        touched = set()
        valid_pixels = 0
        for r0, c0, r1, c1 in windows:
            window = Window(c0, r0, c1-c0, r1-r0)
            tick = perf_counter_ns()
            values = src.read(1, window=window)
            read_ns += perf_counter_ns() - tick
            tick = perf_counter_ns()
            mask = src.read_masks(1, window=window)
            mask_ns += perf_counter_ns() - tick
            valid_pixels += int((mask != 0).sum())
            digest.update(values.tobytes())
            digest.update(mask.tobytes())
            touched.update((r, c) for r in range(r0//block_h, (r1-1)//block_h+1)
                           for c in range(c0//block_w, (c1-1)//block_w+1))
    return {**meta, "bytes": path.stat().st_size, "read_ms": read_ns / 1e6, "mask_ms": mask_ns / 1e6,
            "unique_tiles": len(touched), "nominal_tile_pixels": len(touched)*block_w*block_h,
            "valid_pixels": valid_pixels, "sha256": digest.hexdigest()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--query", default="n10-1-0")
    parser.add_argument("--assets", nargs="+", default=DEFAULT_ASSETS)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    manifest = args.manifest.read_bytes()
    result = {"manifest_sha256": sha256(manifest).hexdigest(), "query": args.query,
              "rasterio": rasterio.__version__, "gdal": rasterio.__gdal_version__,
              "settings": {"driver": "COG", "compress": "DEFLATE", "level": 6,
                           "overviews": "NONE", "threads": 1}, "cases": []}
    for asset, windows in fixtures(manifest, args.query, args.assets):
        source = Path(asset.uri)
        with source.open("rb") as stream:
            input_sha256 = file_digest(stream, "sha256").hexdigest()
        reference = native_read(source, windows)
        case = {"variable": asset.variable, "asset": asset.asset_id, "input_sha256": input_sha256,
                "windows": windows, "reference": reference, "runs": []}
        with TemporaryDirectory(prefix="cube-cog-") as directory, rasterio.Env(GDAL_CACHEMAX=64*2**20):
            paths = [Path(directory) / f"tile-{size}.tif" for size in (256, 512)]
            for path, size in zip(paths, (256, 512), strict=True):
                copy(source, path, driver="COG", BLOCKSIZE=size, COMPRESS="DEFLATE", LEVEL=6,
                     OVERVIEWS="NONE", NUM_THREADS="1")
            for repeat in range(5):
                for path in (paths if repeat % 2 == 0 else paths[::-1]):
                    row = native_read(path, windows)
                    correct = all(row[key] == reference[key] for key in
                                  ("sha256", "shape", "dtype", "transform", "crs", "nodata", "valid_pixels"))
                    case["runs"].append({**row, "repeat": repeat, "correct": correct})
        result["cases"].append(case)
        print(asset.asset_id, len(windows), reference["valid_pixels"],
              all(row["correct"] for row in case["runs"]), flush=True)
    with args.out.open("x", encoding="utf-8") as file:
        json.dump(result, file, indent=2)
    if not all(row["correct"] for case in result["cases"] for row in case["runs"]):
        raise ValueError(f"Different windows after rewriting the COG. See {args.out}")
    if len({case["input_sha256"] for case in result["cases"]}) != len(args.assets):
        raise ValueError(f"Duplicate source content. See {args.out}")
    if not all(case["reference"]["valid_pixels"] for case in result["cases"]):
        raise ValueError(f"No valid pixels in at least one asset. See {args.out}")


if __name__ == "__main__":
    main()
