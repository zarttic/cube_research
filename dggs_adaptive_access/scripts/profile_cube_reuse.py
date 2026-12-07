"""Replay distributed versioned zonal queries with coordinator-side fact reuse."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import shlex
import subprocess
from time import perf_counter

import h3
import psycopg
from psycopg.types.json import Jsonb
import shapely
from shapely.affinity import scale
from shapely.geometry import Polygon

from profile_cube_execution import REMOTE_ENV, check_row


ARMS = {
    "recompute": (False, False),
    "geometry_only": (True, False),
    "facts_only": (False, True),
    "joint": (True, True),
}
SCHEMA_VERSION = "native_area_gdal_mask_band1_v1"


class Worker:
    def __init__(self, process):
        self.process = process

    def call(self, payload):
        start = perf_counter()
        self.process.stdin.write(json.dumps(payload) + "\n")
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        if not line:
            raise RuntimeError("Worker closed its connection. See the run stderr log.")
        data = json.loads(line)
        if "error" in data:
            raise RuntimeError(data["error"])
        return data, (perf_counter() - start) * 1000


@contextmanager
def worker_session(node, source, directory):
    remote = shlex.join([*REMOTE_ENV, node["python"], "-B", "-c", source])
    command = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
               "-o", "ConnectTimeout=8", f"liyajun@{node['host']}", remote]
    with (directory / f"{node['name']}.log").open("x", encoding="utf-8") as stderr:
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=stderr, text=True) as process:
            try:
                yield Worker(process)
            finally:
                try:
                    process.stdin.close()
                except BrokenPipeError:
                    pass
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.terminate()


def alternate_polygons(node, anchors):
    snippet = r"""
import json
import sys
import shapely
from dggs_aa.index_v15.adapters import make_adapter

points = json.load(sys.stdin)
result = {}
for name, level in (("s2", 14), ("rhealpix", 9)):
    adapter = make_adapter(name)
    cells = sorted({adapter.cell_for_point(lon, lat, level) for lon, lat in points})
    result[name] = {
        "config": adapter.config(),
        "cells": {f"{name}-{cell}": shapely.to_wkb(adapter.cell_polygon(cell), hex=True) for cell in cells},
    }
json.dump(result, sys.stdout)
"""
    research = "/home/liyajun/projects/cube_research/dggs_adaptive_access/src"
    command = shlex.join(["env", "PYTHONDONTWRITEBYTECODE=1", f"PYTHONPATH={research}",
                          node["python"], "-B", "-c", snippet])
    output = subprocess.run(
        ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=8",
         f"liyajun@{node['host']}", command],
        input=json.dumps(anchors), text=True, capture_output=True, check=True,
    )
    return json.loads(output.stdout)


def build_cases(manifest, use_alternate_grids, version_probe):
    dense = next(case for case in manifest["cases"] if case["name"] == "dense")
    dense = {"cells": dense["cells"], "periods": dense["periods"], "geom": {}}
    regions = {}
    revised = {}
    for cell in dense["cells"][:24]:
        name = f"area-{cell}"
        geom = Polygon([(lon, lat) for lat, lon in h3.cell_to_boundary(cell)])
        regions[name] = shapely.to_wkb(geom, hex=True)
        revised[name] = shapely.to_wkb(scale(geom, xfact=.9, yfact=.9), hex=True)
    area = {"cells": list(regions), "periods": dense["periods"], "geom": regions}
    cases = {
        "first": dense,
        "repeat": dense,
        "append": {**dense, "periods": [*dense["periods"], "2021"]},
        "first_area": area,
        "area_edited": {**area, "geom": revised},
    }
    if version_probe:
        ndvi_only = {**dense, "variables": ["NDVI"]}
        original, revised = manifest["nodes"][0]["assets"][:2]
        cases = {
            "first": ndvi_only,
            "repeat": ndvi_only,
            "new_variable": dense,
            "replaced_asset": {**dense, "replacement": [original["id"], revised["id"]]},
            **{name: case for name, case in cases.items() if name not in ("first", "repeat")},
        }
    if use_alternate_grids:
        anchors = [(lon, lat) for lat, lon in map(h3.cell_to_latlng, dense["cells"][:24])]
        for grid, spec in alternate_polygons(manifest["nodes"][0], anchors).items():
            native = {"cells": list(spec["cells"]), "periods": dense["periods"],
                      "geom": spec["cells"], "grid_config": spec["config"]}
            cases[f"{grid}_first"] = native
            cases[f"{grid}_repeat"] = native
            cases[f"{grid}_append"] = {**native, "periods": [*native["periods"], "2021"]}
    return cases


def row_keys(assets, case):
    ids, versions = [], []
    for asset in assets:
        if asset["period"] not in case["periods"]:
            continue
        for cell in case["cells"]:
            ids.append(f"{asset['id']}|{asset['sha256']}|{cell}")
            region = case["geom"].get(cell, cell)
            versions.append(f"{SCHEMA_VERSION}:{sha256(region.encode()).hexdigest()}")
    return ids, versions


def select_assets(fixtures, case):
    variables = case.get("variables")
    original, revision = case.get("replacement", (None, None))
    result = []
    for assets in fixtures:
        selected = []
        by_id = {asset["id"]: asset for asset in assets}
        for asset in assets:
            if variables is not None and asset["variable"] not in variables:
                continue
            if asset["id"] == original:
                source = by_id[revision]
                if source["sha256"] == asset["sha256"]:
                    raise ValueError("The replacement probe requires different asset content.")
                asset = {**asset, **{key: source[key] for key in ("path", "sha256", "bytes")}}
            selected.append(asset)
        result.append(selected)
    return result


def read_facts(db, ids, versions):
    if not ids:
        return {}
    return dict(db.execute(
        "SELECT f.key,f.value FROM reuse_facts f JOIN unnest(%s::text[],%s::text[]) "
        "AS request(key,region_version) USING (key,region_version)", (ids, versions),
    ).fetchall())


def persist(db, keys, values):
    updates = [(key, version, Jsonb(values[key])) for key, version in zip(*keys, strict=True)]
    with db.cursor() as cursor:
        cursor.executemany("INSERT INTO reuse_facts VALUES (%s,%s,%s) ON CONFLICT DO NOTHING", updates)


def result_from_cache(facts):
    return {"facts": facts, "fact_hits": len(facts), "geometry_hits": 0, "worker_ms": 0.,
            "read_calls": 0, "logical_bytes": 0}


def measure(pool, db, workers, fixtures, case, arm, reset, coordinator_hits):
    share_geometry, share_facts = ARMS.get(arm, (False, False))
    start = perf_counter()
    fixtures = select_assets(fixtures, case)
    keys = [row_keys(assets, case) for assets in fixtures]
    cached = [read_facts(db, *key) if share_facts else {} for key in keys]
    lookup_ms = (perf_counter() - start) * 1000
    dispatch_start = perf_counter()
    requests = []
    for worker, assets, hits, (ids, _) in zip(workers, fixtures, cached, keys, strict=True):
        if coordinator_hits and share_facts and len(hits) == len(ids) and not reset:
            requests.append(None)
        else:
            requests.append(pool.submit(worker.call, {
                "cmd": "query", "arm": arm, "assets": assets, "case": case,
                "options": {"share_geometry": share_geometry, "clear_geometry": reset},
                "facts": hits, "geometries": case["geom"],
            }))
    replies = [request.result() if request is not None else (result_from_cache(hits), 0.)
               for request, hits in zip(requests, cached, strict=True)]
    dispatch_ms = (perf_counter() - dispatch_start) * 1000
    write_start = perf_counter()
    if arm != "oracle":
        with db.transaction():
            for key, hits, (reply, _) in zip(keys, cached, replies, strict=True):
                misses = [(fact_key, version) for fact_key, version in zip(*key, strict=True)
                          if fact_key not in hits]
                if misses:
                    persist(db, tuple(zip(*misses)), reply["facts"])
    write_ms = (perf_counter() - write_start) * 1000
    return {
        "wall_ms": (perf_counter() - start) * 1000,
        "lookup_ms": lookup_ms, "dispatch_ms": dispatch_ms, "write_ms": write_ms,
        "worker_requests": sum(request is not None for request in requests),
        "workers": [{**stats, "roundtrip_ms": elapsed} for stats, elapsed in replies],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--other-grids", action="store_true")
    parser.add_argument("--coordinator-hits", action="store_true")
    parser.add_argument("--version-probe", action="store_true")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("Use positive repetitions.")
    raw = args.manifest.read_bytes()
    manifest = json.loads(raw)
    for node in manifest["nodes"]:
        for asset in node["assets"]:
            asset.setdefault("variable", "NDVI")
    if not any(asset["variable"] == "Albedo" for node in manifest["nodes"] for asset in node["assets"]):
        # The original frozen benchmark manifest lists NDVI only.
        versions = manifest["nodes"][0]["assets"]
        ndvi = versions[1]
        versions.append({**ndvi, "id": ndvi["id"].replace("NDVI", "Albedo"), "variable": "Albedo",
                         "path": ndvi["path"].replace("NDVI", "Albedo")})
    scripts = Path(__file__).parent
    base = (scripts / "profile_cube_execution_worker.py").read_text()
    extra = (scripts / "profile_cube_reuse_worker.py").read_text()
    # Load the existing worker without taking its command-line entry point.
    source = ("_name = __name__\n__name__ = 'reader'\nexec(compile(" + repr(base) +
              ", '<window reader>', 'exec'))\n__name__ = _name\n" + extra)
    args.out.mkdir(parents=True)
    cases = build_cases(manifest, args.other_grids, args.version_probe)
    with ExitStack() as stack:
        db = stack.enter_context(psycopg.connect(os.environ["SANDCUBE_DATABASE_URL"], autocommit=True))
        db.execute("CREATE TEMP TABLE reuse_facts(key text, region_version text, value jsonb,"
                   "PRIMARY KEY(key,region_version))")
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=2))
        workers = [stack.enter_context(worker_session(node, source, args.out)) for node in manifest["nodes"]]
        identified = [pool.submit(worker.call, {"cmd": "identify", "assets": node["assets"]})
                      for worker, node in zip(workers, manifest["nodes"], strict=True)]
        metadata = [future.result()[0] for future in identified]
        fixtures = [item["assets"] for item in metadata]
        evidence = stack.enter_context((args.out / "raw.jsonl").open("x", encoding="utf-8"))
        print(json.dumps({"type": "manifest", "input_sha256": sha256(raw).hexdigest(),
                         "source_sha256": sha256(source.encode()).hexdigest(),
                         "schema_version": SCHEMA_VERSION, "cases": cases, "nodes": metadata,
                         "coordinator_hits": args.coordinator_hits}),
              file=evidence, flush=True)
        references = {}
        for name, case in cases.items():
            if name.endswith("repeat"):
                references[name] = references[name.removesuffix("repeat") + "first"]
                continue
            result = measure(pool, db, workers, fixtures, case, "oracle", True, args.coordinator_hits)
            references[name] = result["workers"]
            print(json.dumps({"type": "reference", "case": name, **result}), file=evidence, flush=True)
        failures = []
        for repeat in range(args.repeats):
            arms = list(ARMS)
            index = repeat % len(arms)
            for arm in arms[index:] + arms[:index]:
                db.execute("TRUNCATE reuse_facts")
                for position, (name, case) in enumerate(cases.items()):
                    result = measure(pool, db, workers, fixtures, case, arm, position == 0, args.coordinator_hits)
                    checks = [check_row(actual, oracle)
                              for actual, oracle in zip(result["workers"], references[name], strict=True)]
                    row = {"type": "trial", "case": name, "arm": arm, "repeat": repeat,
                           "correct": not any(checks), "checks": checks, **result}
                    print(json.dumps(row), file=evidence, flush=True)
                    print(name, arm, repeat, round(row["wall_ms"]), row["correct"], flush=True)
                    if any(checks):
                        failures.append((repeat, arm, name))
        if failures:
            raise SystemExit(f"{len(failures)} incorrect trials. See {args.out}")


if __name__ == "__main__":
    main()
