"""Build a 4-scene real Landsat NDVI D1 subset from Naiman 2020.

Source data are read-only under /home/sanddev; only derived NDVI COGs are written.
"""
from __future__ import annotations
import csv, json
from pathlib import Path
import numpy as np, rasterio
from rasterio.transform import Affine
from pyproj import Transformer
from shapely.geometry import box
from dggs_aa.core import ensure_dir, save_assets_csv
from dggs_aa.inventory import describe

BASE = Path('/home/sanddev/sandification_system_data/inner_mongolia_naiman_2018_2021/raw')
SCENES = [
    ('LC08_L2SP_119031_20200722_02_T1', '119031', '20200722'),
    ('LC08_L2SP_119031_20200807_02_T1', '119031', '20200807'),
    ('LC08_L2SP_119032_20200722_02_T1', '119032', '20200722'),
    ('LC08_L2SP_119032_20200807_02_T1', '119032', '20200807'),
]
ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'data/real/cog'
AOI_OUT = ROOT / 'data/real/aoi.geojson'


def build():
    ensure_dir(OUT)
    assets = []
    bboxes = []
    for scene, pathrow, date in SCENES:
        src = BASE / '10.136.1.13' / scene
        red_p, nir_p, qa_p = src/'red.tif', src/'nir08.tif', src/'qa_pixel.tif'
        with rasterio.open(red_p) as rds:
            red = rds.read(1).astype('float32')
            prof = rds.profile.copy()
            tf = rds.transform
            crs = rds.crs
            bounds = rds.bounds
        with rasterio.open(nir_p) as nds:
            nir = nds.read(1).astype('float32')
        with rasterio.open(qa_p) as qds:
            qa = qds.read(1)
        # Landsat C2 QA: fill, dilated cloud, cirrus, cloud, shadow
        bad = (qa & 0b11111) != 0
        denom = nir + red
        ndvi = np.full(red.shape, -9999.0, dtype='float32')
        valid = (~bad) & (denom > 0) & (qa != 0)
        ndvi[valid] = (nir[valid] - red[valid]) / denom[valid]
        out = OUT / f'{pathrow}_{date}_NDVI.tif'
        with rasterio.open(
            out, 'w', driver='COG', width=red.shape[1], height=red.shape[0],
            count=1, dtype='float32', crs=crs, transform=tf, nodata=-9999.0,
            BLOCKSIZE=512, COMPRESS='DEFLATE', OVERVIEWS='NONE', BIGTIFF='IF_SAFER',
        ) as ds:
            ds.write(ndvi, 1)
        a = describe(out, variable='NDVI', year=2020, scene=pathrow)
        assets.append(a)
        bboxes.append(box(bounds.left, bounds.bottom, bounds.right, bounds.top))
        print(scene, out.stat().st_size/2**20, 'MiB', 'valid%', round(valid.mean()*100,2))
    # AOI = central overlap of the four scene boxes, inset
    inter = bboxes[0]
    for b in bboxes[1:]:
        inter = inter.intersection(b)
    x0, y0, x1, y1 = inter.bounds
    dx, dy = (x1-x0)*0.10, (y1-y0)*0.10
    rect = [(x0+dx, y0+dy), (x1-dx, y0+dy), (x1-dx, y1-dy), (x0+dx, y1-dy)]
    tr = Transformer.from_crs('EPSG:32651', 'EPSG:4326', always_xy=True)
    ring = [list(tr.transform(x, y)) for x, y in rect]; ring.append(ring[0])
    AOI_OUT.parent.mkdir(parents=True, exist_ok=True)
    json.dump({'type':'Feature','properties':{'name':'naiman-2020-d1'},
               'geometry':{'type':'Polygon','coordinates':[ring]}}, open(AOI_OUT,'w'), indent=2)
    inv = ensure_dir(ROOT/'data/real/inventory')
    save_assets_csv(inv/'assets.csv', assets)
    rows=[]
    for a in assets:
        d=a.to_row(); d['scene_name']=a.scene
        rows.append(d)
    with open(inv/'assets.csv','w',newline='') as fh:
        w=csv.DictWriter(fh,fieldnames=list(rows[0].keys())); w.writeheader(); w.writerows(rows)
    print('AOI', inter.bounds, 'assets', len(assets))


if __name__=='__main__': build()
