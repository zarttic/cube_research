"""E3: block-size sensitivity on a fixed 9-asset subset (NDVI, 2010).

Creates COG variants at 128/256/512/1024 blocks, one shared query manifest
(windows are identical across block sizes), and runs B3/B5/B6/Ours on each.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import numpy as np
import rasterio
import yaml

from dggs_aa.core import ensure_dir, load_config, load_assets_csv, read_json, save_assets_csv
from dggs_aa.grid import build_mapping, load_mapping, save_mapping
from dggs_aa.inventory import scan
from dggs_aa.queries import annotate_query_blocks, build_queries, save_queries


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    cfg = load_config(root / "configs/pilot.yaml")
    assets = load_assets_csv(root / "data/inventory/assets.csv")
    subset = [a for a in assets if a.variable == "NDVI" and a.year == 2010]
    assert len(subset) == 9, len(subset)
    base = root / "data/blocktest"
    ensure_dir(base)
    aoi = read_json(root / cfg["data"]["aoi_file"])

    for bs in (128, 256, 512, 1024):
        out = ensure_dir(base / f"bs{bs}" / "cog")
        for a in subset:
            dst = out / Path(a.uri).name
            if dst.exists():
                continue
            with rasterio.open(a.uri) as src:
                arr = src.read(1)
                prof = src.profile
                crs, tf, nodata = src.crs, src.transform, src.nodata
            with rasterio.open(
                dst, "w", driver="COG", width=arr.shape[1], height=arr.shape[0],
                count=1, dtype=arr.dtype, crs=crs, transform=tf, nodata=nodata,
                BLOCKSIZE=bs, COMPRESS="DEFLATE", OVERVIEWS="NONE", BIGTIFF="IF_SAFER",
            ) as ds:
                ds.write(arr, 1)

    # configs per block size
    for bs in (128, 256, 512, 1024):
        c = copy.deepcopy(cfg)
        c.pop("_root", None); c.pop("_config_path", None)
        c["data"]["cog_dir"] = f"data/blocktest/bs{bs}/cog"
        c["data"]["inventory_dir"] = f"data/blocktest/bs{bs}/inventory"
        c["data"]["grid_dir"] = "data/blocktest"
        c["data"]["queries_dir"] = "data/blocktest/queries"
        c["data"]["years"] = [2010]
        c["data"]["variables"] = ["NDVI"]
        c["query"]["scenarios"] = ["continuous", "clustered", "scattered"]
        c["query"]["sizes"] = [50, 100, 500]
        c["query"]["independent_batches"] = 2
        c["query"]["calibration_fraction"] = 0.5
        c["execution"]["methods"] = ["B3", "B5", "B6", "Ours"]
        c["execution"]["repeats"] = 2
        c["execution"]["calibration_repeats"] = 2
        c["output"]["root"] = f"results/e3/bs{bs}"
        with open(root / f"configs/e3_bs{bs}.yaml", "w", encoding="utf-8") as fh:
            yaml.safe_dump(c, fh, allow_unicode=True, sort_keys=False)
        scan(load_config(root / f"configs/e3_bs{bs}.yaml"))

    # one shared mapping + query manifest, built from the 512 variant
    c512 = load_config(root / "configs/e3_bs512.yaml")
    a512 = load_assets_csv(root / c512["data"]["inventory_dir"] / "assets.csv")
    rows = build_mapping(c512, a512, aoi=aoi, res=int(cfg["grid"]["resolution"]))
    save_mapping(root / "data/blocktest/mapping_r8.csv", rows)
    rows = load_mapping(root / "data/blocktest/mapping_r8.csv")
    qcfg = copy.deepcopy(c512)
    qcfg["query"]["scenarios"] = ["continuous", "clustered", "scattered"]
    qcfg["query"]["sizes"] = [50, 100, 500]
    qcfg["query"]["independent_batches"] = 2
    qcfg["query"]["calibration_fraction"] = 0.5
    qs = build_queries(qcfg, a512, rows)
    annotate_query_blocks(qs, a512)
    save_queries(qcfg, qs)
    print("assets", len(a512), "mapping rows", len(rows), "queries", len(qs))


if __name__ == "__main__":
    main()
