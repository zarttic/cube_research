"""Verify sampled plans against existing D2 COGs on the worker."""

from hashlib import sha256
from importlib.metadata import version
import json
import socket
import sys

import h3
import numpy as np
from pyproj import Transformer
import rasterio
import shapely

from dggs_aa.core import Asset, sha256_file, to_rasterio_window
from dggs_aa.grid import cell_polygon_projected, polygon_mask, polygon_window


def choose_valid_cell(sample):
    spec = Asset.from_row(sample["asset"])

    def has_valid_pixels(cell):
        polygon = cell_polygon_projected(cell, spec)
        window = polygon_window(polygon, spec)
        return window is not None and read_sample(
            dict(sample, cell=cell, window=window)
        )["valid_pixels"] > 0

    initial = sample["cell"]
    if has_valid_pixels(initial):
        return sample
    with rasterio.open(spec.uri) as source:
        mask = source.read_masks(sample["band"], out_shape=(96, 96))
        rows, cols = np.nonzero(mask)
        xs, ys = source.transform * ((cols + 0.5) * source.width / mask.shape[1],
                                    (rows + 0.5) * source.height / mask.shape[0])
    near_centre = np.argsort((rows - 47.5) ** 2 + (cols - 47.5) ** 2, kind="stable")
    transform = Transformer.from_crs(spec.crs, "EPSG:4326", always_xy=True)
    lons, lats = transform.transform(xs[near_centre], ys[near_centre])
    cells = dict.fromkeys(h3.latlng_to_cell(lat, lon, 8) for lon, lat in zip(lons, lats))
    for cell in cells:
        if has_valid_pixels(cell):
            return dict(sample, cell=cell)
    return None


def choose_sample(candidates):
    for candidate in candidates:
        if (sample := choose_valid_cell(candidate)) is not None:
            return sample
        print(f"{candidate['asset']['asset_id']}: no valid H3 sample cell found", file=sys.stderr)
    raise ValueError("No candidate has a valid sample for this group and variable")


def source_versions(samples):
    return {
        "host": socket.gethostname(),
        "python": sys.version.split()[0],
        "packages": {name: version(name) for name in ("h3", "numpy", "rasterio", "shapely", "pyproj")},
        "gdal": rasterio.__gdal_version__,
        "sha256": {sample["asset"]["asset_id"]: sha256_file(sample["asset"]["uri"]) for sample in samples},
    }


def read_sample(sample, *, validate=False):
    spec = Asset.from_row(sample["asset"])
    band = sample["band"]
    window = sample["window"]
    with rasterio.open(spec.uri) as source:
        identity = (source.crs.to_string(), tuple(source.transform)[:6], source.width, source.height)
        if identity != (spec.crs, spec.transform, spec.width, spec.height):
            raise ValueError(f"{spec.asset_id}: source layout differs from the frozen catalog")
        data = source.read(band, window=to_rasterio_window(window), masked=True)
    polygon = cell_polygon_projected(sample["cell"], spec)
    pix_valid = ~np.ma.getmaskarray(data) & np.isfinite(data.data)
    valid = pix_valid & polygon_mask(polygon, spec, window)
    if validate:
        rows, cols = np.indices(data.shape, dtype=np.float64)
        rows += window[0] + 0.5
        cols += window[1] + 0.5
        a, b, c, d, e, f = spec.transform
        inside = shapely.contains_xy(polygon, a * cols + b * rows + c, d * cols + e * rows + f)
        if not np.array_equal(valid, inside & pix_valid):
            raise ValueError(f"{spec.asset_id}/{sample['cell']}: pixel-centre oracle disagrees")
    return {
        "pixels_sha256": sha256(data.data.tobytes()).hexdigest(),
        "mask_sha256": sha256(valid.tobytes()).hexdigest(),
        "valid_pixels": int(valid.sum()),
        "sum": float(data.data[valid].sum(dtype=np.float64)),
    }


def key(sample):
    return f"{sample['asset']['asset_id']}/{sample['cell']}/{sample['band']}"


def compare(inputs):
    cases = inputs["cases"]
    samples = {key(sample): sample for rows in cases.values() for sample in rows}
    if source_versions(samples.values()) != inputs["frozen"]:
        raise ValueError("Worker runtime or COG inputs differ from the frozen manifest")
    prior = {sample_id: read_sample(sample, validate=True) for sample_id, sample in samples.items()
             if sample["group"] == "prior"}
    summary, details = {}, {}
    for case, rows in cases.items():
        incoming = {key(sample): sample for sample in rows if sample["group"] != "prior"}
        full = {key(sample): read_sample(sample, validate=True) for sample in rows}
        incremental = {key(sample): prior[key(sample)] for sample in rows if key(sample) in prior}
        incremental.update({sample_id: read_sample(sample) for sample_id, sample in incoming.items()})
        summary[case] = {
            "correct": full == incremental,
            "full_reads": len(full), "incremental_reads": len(incoming),
            "prior_hits": len(full) - len(incoming),
            "valid_pixels": sum(fact["valid_pixels"] for fact in full.values()),
            "incoming_valid_pixels": sum(full[sample_id]["valid_pixels"] for sample_id in incoming),
        }
        details[case] = {"rebuild": full, "incremental": incremental}
    return {"summary": summary, "sample_facts": details}


if __name__ == "__main__":
    job = json.load(sys.stdin)
    if sys.argv[1] == "freeze":
        samples = [choose_sample(candidates) for candidates in job]
        result = {"raster_samples": samples, "versions": source_versions(samples)}
    else:
        result = compare(job)
    json.dump(result, sys.stdout)
