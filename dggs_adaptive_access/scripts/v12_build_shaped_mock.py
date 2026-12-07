"""Build mock COGs with the exact geometry of the 4 real D1 Landsat scenes.

Values are synthetic (float32 ramp + NoData patch); CRS/transform/shape/overlap
are copied from the real scenes, so access/geometry experiments are realistic.
"""
from __future__ import annotations
import csv, json, shutil
from pathlib import Path
import numpy as np, rasterio
from dggs_aa.core import ensure_dir, save_assets_csv
from dggs_aa.inventory import describe

BASE = Path('/home/sanddev/sandification_system_data/inner_mongolia_naiman_2018_2021/raw/10.136.1.13')
SCENES = [
    ('LC08_L2SP_119031_20200722_02_T1', '119031_20200722'),
    ('LC08_L2SP_119031_20200807_02_T1', '119031_20200807'),
    ('LC08_L2SP_119032_20200722_02_T1', '119032_20200722'),
    ('LC08_L2SP_119032_20200807_02_T1', '119032_20200807'),
]
ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT/'data/real_shape/cog'
AOI_SRC = ROOT/'data/real/aoi.geojson'
AOI_OUT = ROOT/'data/real_shape/aoi.geojson'


def main():
    ensure_dir(OUT)
    assets = []
    for scene, tag in SCENES:
        src = BASE/scene/'red.tif'
        with rasterio.open(src) as ds:
            W, H = ds.width, ds.height
            tf, crs = ds.transform, ds.crs
        rr = np.arange(H, dtype=np.float32)[:, None]
        cc = np.arange(W, dtype=np.float32)[None, :]
        arr = ((rr*W + cc) % 1000000).astype('float32')
        arr[:512, :512] = -9999.0
        out = OUT/f'{tag}_NDVI.tif'
        with rasterio.open(
            out, 'w', driver='COG', width=W, height=H, count=1, dtype='float32',
            crs=crs, transform=tf, nodata=-9999.0,
            BLOCKSIZE=512, COMPRESS='DEFLATE', OVERVIEWS='NONE', BIGTIFF='IF_SAFER',
        ) as dst:
            dst.write(arr, 1)
        a = describe(out, variable='NDVI', year=2020, scene=tag.split('_')[0])
        assets.append(a)
        print(tag, W, H, out.stat().st_size/2**20, 'MiB')
    inv = ensure_dir(ROOT/'data/real_shape/inventory')
    rows = []
    for a in assets:
        d = a.to_row(); rows.append(d)
    with open(inv/'assets.csv','w',newline='') as fh:
        w=csv.DictWriter(fh,fieldnames=list(rows[0].keys())); w.writeheader(); w.writerows(rows)
    AOI_OUT.parent.mkdir(parents=True,exist_ok=True)
    shutil.copy2(AOI_SRC, AOI_OUT)
    print('assets',len(assets),'AOI copied from real D1')


if __name__=='__main__': main()
