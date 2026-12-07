"""Compare matched native-grid COG and sharded Zarr time-variable stacks."""

import argparse
from contextlib import ExitStack
from hashlib import file_digest, sha256
import json
from pathlib import Path
import shlex
from statistics import median
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter

import h3
import numpy as np
import rasterio
from rasterio.shutil import copy
from rasterio.windows import Window
import zarr
from zarr.codecs import GzipCodec

from sandcube.errors import CubeError
from sandcube.geo import cell_polygon, conservative_window


HOST = "10.136.1.13"
SOURCE = Path("/home/liyajun/projects/cube_research/dggs_adaptive_access/data/real_v14/D2/cog")
SCENES = ("LC08_L2SP_119032_20200722_02_T1", "LC08_L2SP_119032_20210810_02_T1")
VARIABLES = ("NDVI", "Albedo")
CHUNKS = (1, 1, 256, 256)
SHARDS = (1, 2, 1024, 1024)
ARMS = ("original_cog", "cog_256", "zarr_sharded")


def fetch(directory):
    assets = []
    for scene in SCENES:
        versions = []
        for variable in VARIABLES:
            name = f"{scene}_{variable}.tif"
            remote = shlex.join(["cat", "--", str(SOURCE / name)])
            path = directory / name
            with path.open("xb") as file:
                subprocess.run(["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                                "-o", "ConnectTimeout=8", f"liyajun@{HOST}", remote],
                               stdout=file, check=True)
            with path.open("rb") as file:
                versions.append({"file": name, "sha256": file_digest(file, "sha256").hexdigest(),
                                 "bytes": path.stat().st_size})
        assets.append(versions)
    return assets


def layout(src):
    return {"shape": src.shape, "dtype": src.dtypes[0], "transform": tuple(src.transform),
            "crs": str(src.crs), "nodata": src.nodata, "scales": src.scales, "offsets": src.offsets}


def files_report(path):
    files = [p for p in path.rglob("*") if p.is_file()]
    return {"files": len(files), "bytes": sum(p.stat().st_size for p in files)}


def cases_for(src, manifest):
    frozen = next(query for query in manifest["queries"] if query["id"] == "n10-1-0")
    all_cells = list(dict.fromkeys(frozen["cells"]))
    windows = []
    for cell in all_cells:
        try:
            windows.append(conservative_window(cell_polygon(cell), str(src.crs), src.transform,
                                               src.width, src.height))
        except CubeError as error:
            if error.code != "CUBE_OUTSIDE_ASSET":
                raise
    windows = list(dict.fromkeys(windows))
    if len(windows) < 12:
        raise ValueError(f"Only {len(windows)} windows intersect the selected shared layout")
    return {"single_slice_sparse": (1, 1, windows[::max(1, len(windows) // 3)][:3]),
            "time_variable_dense": (2, 2, windows)}


def stage_formats(original, output, native, array_store):
    output.mkdir()
    stages = []
    for j in range(len(original)):
        started = perf_counter()
        destination = output / str(j)
        destination.mkdir()
        for path in original[j]:
            copy(path, destination / path.name, driver="COG", BLOCKSIZE=256, OVERVIEWS="NONE",
                 COMPRESS="DEFLATE", LEVEL=6, NUM_THREADS=1)
        cog_ms = (perf_counter() - started) * 1000
        started = perf_counter()
        cube = zarr.open_group(str(array_store), mode="a")
        dims = (j + 1, len(VARIABLES), *native["shape"])
        if j == 0:
            cube.attrs.update({"layout": native, "variables": VARIABLES, "scenes": SCENES[:1]})
            cube.create_array("value", shape=dims, chunks=CHUNKS, shards=SHARDS,
                              dtype=native["dtype"], compressors=[GzipCodec(level=6)],
                              fill_value=native["nodata"])
            cube.create_array("mask", shape=dims, chunks=CHUNKS, shards=SHARDS,
                              dtype="uint8", compressors=[GzipCodec(level=6)], fill_value=0)
        else:
            for name in ("value", "mask"):
                cube[name].resize(dims)
        values, masks = cube["value"], cube["mask"]
        with ExitStack() as stack:
            sources = [stack.enter_context(rasterio.open(path)) for path in original[j]]
            if any(layout(src) != native for src in sources):
                raise ValueError("The selected source assets no longer share the frozen spatial layout")
            for row in range(0, native["shape"][0], SHARDS[-2]):
                for col in range(0, native["shape"][1], SHARDS[-1]):
                    r1 = min(row + SHARDS[-2], native["shape"][0])
                    c1 = min(col + SHARDS[-1], native["shape"][1])
                    window = Window(col, row, c1 - col, r1 - row)
                    values[j, :, row:r1, col:c1] = np.stack([src.read(1, window=window) for src in sources])
                    masks[j, :, row:r1, col:c1] = np.stack([src.read_masks(1, window=window) for src in sources])
        cube.attrs["scenes"] = SCENES[:j + 1]
        zarr_ms = (perf_counter() - started) * 1000
        stages.append({"phase": "initial" if j == 0 else "append", "cog_256_ms": cog_ms,
                       "zarr_sharded_ms": zarr_ms, "cog_256": files_report(output),
                       "zarr_sharded": files_report(array_store)})
        print(stages[-1]["phase"], round(cog_ms), round(zarr_ms), flush=True)
    return stages


def read(arm, source, derived, store, case):
    times, variables, windows = case
    started = perf_counter()
    digest = sha256()
    valid = read_ms = 0
    with ExitStack() as stack:
        if arm == "zarr_sharded":
            cube = zarr.open_group(str(store), mode="r")
            data, mask = cube["value"], cube["mask"]
        else:
            paths = source if arm == "original_cog" else derived
            handles = [[stack.enter_context(rasterio.open(paths[t][v])) for v in range(variables)]
                       for t in range(times)]
        for r0, c0, r1, c1 in windows:
            tick = perf_counter()
            if arm == "zarr_sharded":
                values = data[:times, :variables, r0:r1, c0:c1]
                masks = mask[:times, :variables, r0:r1, c0:c1]
            else:
                window = Window(c0, r0, c1 - c0, r1 - r0)
                values = np.asarray([[src.read(1, window=window) for src in row] for row in handles])
                masks = np.asarray([[src.read_masks(1, window=window) for src in row] for row in handles])
            read_ms += (perf_counter() - tick) * 1000
            digest.update(values.tobytes())
            digest.update(masks.tobytes())
            valid += np.count_nonzero(masks)
    return {"wall_ms": (perf_counter() - started) * 1000, "read_ms": read_ms, "valid": int(valid),
            "sha256": digest.hexdigest()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("Use positive repetitions.")
    manifest = args.manifest.read_bytes()
    runs = []
    with TemporaryDirectory(prefix="cube-temporal-storage-") as tmp, rasterio.Env(
        GDAL_CACHEMAX=64 * 2**20, GDAL_NUM_THREADS="1"
    ), zarr.config.set({"async.concurrency": 1}):
        work = Path(tmp)
        assets = fetch(work)
        original = [[work / asset["file"] for asset in row] for row in assets]
        with rasterio.open(original[0][0]) as src:
            native = layout(src)
            cases = cases_for(src, json.loads(manifest))
        store, output = work / "stack.zarr", work / "cog"
        stages = stage_formats(original, output, native, store)
        derived = [[output / str(i) / p.name for p in row] for i, row in enumerate(original)]
        for name, case in cases.items():
            reference = read("original_cog", original, derived, store, case)
            if not reference["valid"]:
                raise ValueError(f"{name} has no valid pixels in the sources")
            for repeat in range(args.repeats):
                off = repeat % len(ARMS)
                for arm in ARMS[off:] + ARMS[:off]:
                    result = read(arm, original, derived, store, case)
                    ok = all(result[key] == reference[key] for key in ("sha256", "valid"))
                    runs.append({"case": name, "arm": arm, "repeat": repeat, "correct": ok, **result})
            print(name, len(case[2]), reference["valid"], flush=True)
    report = {"source_manifest_sha256": sha256(manifest).hexdigest(),
              "source": assets, "layout": native, "windows": cases, "gdal": rasterio.__gdal_version__,
              "zarr": zarr.__version__, "chunks": CHUNKS, "shards": SHARDS, "runs": runs, "stages": stages,
              "medians": [{"case": name, "arm": arm, "wall_ms": median(r["wall_ms"] for r in runs
                                                                      if r["case"] == name and r["arm"] == arm)}
                          for name in cases for arm in ARMS]}
    with args.out.open("x", encoding="utf-8") as file:
        json.dump(report, file, indent=2)
    if not all(row["correct"] for row in runs):
        raise SystemExit(f"Storage correctness mismatch. See {args.out}")


if __name__ == "__main__":
    main()
