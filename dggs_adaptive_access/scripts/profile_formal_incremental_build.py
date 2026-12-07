"""Freeze real D2 inputs and compare HTTP incremental registration with rebuild."""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
from statistics import median
import subprocess
from time import perf_counter

import psycopg

from sandcube import distributed
from sandcube.distributed import DistributedCubeEngine
from sandcube.worker_client import WorkerClient
from formal_cube_experiment import (Cluster, asset_payload, call, remote_cmd, remote_python,
                                    runtime, source_hashes, write_json)
from verify_formal_factorized import digest, expand, stable_facts


NODE_13 = "10.136.1.13"
NODE_14 = "10.136.1.14"
W13 = "/home/liyajun/projects/cube_research/dggs_adaptive_access/data/real_v14/D2/cog"
W14 = "/home/liyajun/projects/sandcube_worker/data/landsat"
ON_14 = {"LC08_L2SP_119031_20200722_02_T1_NDVI", "LE07_L2SP_119031_20210717_02_T1_NDVI"}
VARIABLES = ("Albedo", "NDVI", "TGSI")
ARMS = ("incremental", "rebuild")
SCRIPT = Path(__file__)


PROBE = '''
import json
from hashlib import sha256
import inspect
from pathlib import Path
import sys
import h3
import rasterio
import shapely
from sandcube.catalog import fast_digest, full_digest
from sandcube.engine import CubeEngine
from sandcube.storage import RasterSource
job = json.load(sys.stdin)
package = Path(inspect.getfile(CubeEngine)).parent
hashes = {key: sha256((package / key).read_bytes()).hexdigest() for key in job["modules"]}
result = {}
for asset in job["assets"]:
    path = Path(asset["path"])
    fast = fast_digest(path)
    meta, layout, _ = CubeEngine._inspect_raster(RasterSource(str(path), path.stat().st_size, fast))
    result[asset["id"]] = {"bytes": meta["fileSize"], "fast_digest": fast,
                            "layout": layout, "layout_id": CubeEngine._layout_id(layout),
                            "sha256": full_digest(path) if asset["id"] in job["full"] else None}
print(json.dumps({"assets": result, "source": hashes, "runtime": {"python": sys.version.split()[0],
                  "gdal": rasterio.__gdal_version__, "h3": h3.__version__, "shapely": shapely.__version__}}))
'''


def probe_assets(out, assets, full):
    def probe(host):
        selected = [a for a in assets.values() if a["host"] == host]
        job = {"assets": selected, "full": sorted(full), "modules": list(source_hashes())}
        with (out / f"probe-{host.rsplit('.', 1)[-1]}.log").open("x") as log:
            proc = subprocess.run(remote_cmd(host, *remote_python(host, PROBE)), input=json.dumps(job),
                                  stdout=subprocess.PIPE, stderr=log, text=True, timeout=180, check=True)
        return host, json.loads(proc.stdout)

    with ThreadPoolExecutor(max_workers=2) as pool:
        return dict(pool.map(probe, (NODE_13, NODE_14)))


def freeze(out, historical, distributed_inputs):
    data = json.loads(historical.read_bytes())
    historical_samples = {entry["asset"]["asset_id"]: entry["cell"] for entry in data["raster_samples"]}
    fixture = json.loads(distributed_inputs.read_bytes())
    sparse = next(row["cells"] for row in fixture["cases"] if row["name"] == "sparse")
    prior = sorted(data["groups"]["prior"])
    existing = sorted(data["groups"]["existing_layout"])
    new_groups = defaultdict(list)
    for key in data["groups"]["new_layout"]:
        new_groups[key.rsplit("_", 1)[0]].append(key)
    selected_groups = (
        "LC08_L2SP_119030_20210826_02_T1", "LC08_L2SP_119031_20210709_02_T2",
        "LE07_L2SP_119031_20210717_02_T1",
    )
    new = sorted(key for group in selected_groups for key in new_groups[group])
    assert len(existing) == len(new) == 9
    assets = {}
    for key in prior + existing + new:
        period = key.split("_")[3][:4]
        assets[key] = {"id": key, "period": period, "variable": key.rsplit("_", 1)[1],
                       "host": NODE_14 if key in ON_14 else NODE_13,
                       "path": f"{W14 if key in ON_14 else W13}/{key}.tif"}
    samples = [{"asset": key, "cell": cell} for key, cell in historical_samples.items()
               if key in assets and assets[key]["variable"] == "NDVI"]
    samples.extend({"asset": key, "cell": cell} for key in sorted(ON_14) for cell in sparse)
    full = {row["asset"] for row in samples}
    full.update(Path(a["id"]).stem for node in fixture["nodes"] for a in node["assets"])
    workers = probe_assets(out, assets, full)
    seen_layouts = {}
    for host, result in workers.items():
        for key, observation in result["assets"].items():
            assets[key].update(observation)
            lid = observation["layout_id"]
            if seen_layouts.setdefault(lid, observation["layout"]) != observation["layout"]:
                raise ValueError(f"Rounded layout identity aliases distinct native layouts: {lid}")
    base_layouts = {assets[key]["layout_id"] for key in prior}
    if {assets[k]["layout_id"] for k in existing} - base_layouts or (
        {assets[k]["layout_id"] for k in new} & base_layouts
    ):
        raise ValueError("Deployed layout identity does not match freeze groups")
    cells = sorted(set(data["query"]["cells"]) | set(sparse))
    return {"input_sha256": {str(p): sha256(p.read_bytes()).hexdigest() for p in (historical, distributed_inputs)},
            "source_sha256": source_hashes(), "runtime": runtime(),
            "worker_versions": {host: {k: v for k, v in data.items() if k != "assets"}
                                for host, data in workers.items()},
            "digest_mode": "fast at registration; full SHA-256 for selected worker samples outside timing",
            "cache": "file page cache not evicted; each arm starts with empty DB tables, pools warmed outside timing",
            "topology": "coordinator .16; .13/.14 worker HTTP over SSH; private PostgreSQL .16 with distinct databases",
            "cases": {label: {"prior": prior, "incoming": group, "cells": cells}
                      for label, group in (("existing_layout", existing), ("new_layout", new))},
            "pixel_samples": samples, "assets": assets}


def confirm_frozen_inputs(out, manifest):
    if source_hashes() != manifest["source_sha256"] or runtime() != manifest["runtime"]:
        raise ValueError("Coordinator platform source or runtime differs from frozen input")
    assets = manifest["assets"]
    observations = probe_assets(out, assets, {key for key, a in assets.items() if a["sha256"] is not None})
    for host, received in observations.items():
        versions = {k: v for k, v in received.items() if k != "assets"}
        if versions != manifest["worker_versions"][host] or any(
            any(assets[key][k] != v for k, v in row.items()) for key, row in received["assets"].items()
        ):
            raise ValueError(f"Frozen worker assets or runtime changed: {host}")


class TimedWorker(WorkerClient):
    rpc = []

    def _call(self, method, path, payload=None):
        started = perf_counter()
        try:
            return super()._call(method, path, payload)
        finally:
            self.rpc.append((path, (perf_counter() - started) * 1000))


def emit(log, **row):
    print(json.dumps(row, ensure_ascii=False, allow_nan=False), file=log, flush=True)


def register(client, workers, assets, ids, log, trial):
    total_ms = 0.0
    for key in ids:
        asset = assets[key]
        offset = len(TimedWorker.rpc)
        data, ms, request_id = call(client, "/v1/slices", asset_payload(asset, workers, asset["variable"]))
        total_ms += ms
        rpc = dict(TimedWorker.rpc[offset:])
        correct = data == {"productId": asset["variable"], "sliceId": key, "status": "inserted",
                           "layoutId": asset["layout_id"], "digest": asset["fast_digest"],
                           "bands": 1, "period": asset["period"], "worker": workers[asset["host"]]}
        emit(log, **trial, kind="register", asset=key, host=asset["host"], correct=correct,
             wall_ms=ms, rpc=rpc, request_id=request_id, reply=data)
        if not correct or set(rpc) != {"/v1/register/product", "/v1/register/slice"}:
            raise ValueError(f"Registration differs from the frozen source: {key}")
    return total_ms


def snapshot(dsn):
    with psycopg.connect(dsn) as db:
        return {"slices": db.execute("SELECT id, product_id, period, uri, layout_id, digest, worker "
                                    "FROM slices ORDER BY id").fetchall(),
                "layouts": db.execute("SELECT id, crs, affine_json, width, height, block_width, block_height "
                                     "FROM layouts ORDER BY id").fetchall(),
                "windows": db.execute("SELECT layout_id, cell_id, r0, c0, r1, c1, pad_px "
                                     "FROM windows ORDER BY layout_id, cell_id").fetchall()}


def planned(client, assets, ids, cells, workers, log, trial, phase):
    result, duration = [], 0.0
    for variable in VARIABLES:
        selected = [assets[key] for key in ids if assets[key]["variable"] == variable]
        periods = sorted({a["period"] for a in selected})
        payload = {"productId": variable, "cells": cells, "periods": periods,
                   "planFormat": "factorized"}
        data, ms, request_id = call(client, "/v1/query/plan", payload)
        duration += ms
        found = expand(data)
        missing = data["missing"]
        expected = {(a["id"], cell) for a in selected for cell in cells}
        returned = [(row["sliceId"], row["cellId"]) for row in found + missing]
        correct = (len(returned) == len(expected) and set(returned) == expected and
                   data["plan"]["requests"] == len(found) and all(row["reason"] == "no_coverage" for row in missing))
        for row in found:
            asset = assets[row["sliceId"]]
            layout = asset["layout"]
            r0, c0, r1, c1 = row["window"]
            correct &= (row["worker"] == workers[asset["host"]] and row["layoutId"] == asset["layout_id"] and
                        row["uri"] == asset["path"] and row["band"] == 1 and row["role"] == "value" and
                        0 <= r0 < r1 <= layout["height"] and 0 <= c0 < c1 <= layout["width"])
        canonical = {"records": found, "missing": missing, "metrics": data["plan"]}
        emit(log, **trial, kind="plan", phase=phase, variable=variable, wall_ms=ms, request_id=request_id,
             records=len(found), missing=len(missing), sha256=digest(canonical), correct=correct)
        if not correct:
            raise ValueError(f"Plan does not cover the frozen request domain: {trial}/{phase}/{variable}")
        result.append(canonical)
    return result, duration


def samples(client, assets, ids, manifest, workers):
    result = []
    for sample in manifest["pixel_samples"]:
        key, cell = sample["asset"], sample["cell"]
        if key not in ids:
            continue
        product = assets[key]["variable"]
        payload = {"productId": product, "sliceIds": [key], "cells": [cell]}
        stats, ms, request_id = call(client, "/v1/cells/stats", payload)
        expected = workers[assets[key]["host"]]
        remote_runs = stats["run"]["stats"]["remoteRuns"]
        if stats["run"]["status"] != "SUCCEEDED" or {r["worker"] for r in remote_runs} != {expected}:
            raise ValueError(f"Sample was not executed by the registered worker: {key}")
        published, _, _ = call(client, "/v1/cells/stats", {**payload, "materialize": False})
        facts = stable_facts(stats)
        if stable_facts(published) != facts:
            raise ValueError(f"Published sample differs from worker reply: {key}")
        result.append({**sample, "stable": {"facts": facts, "missing": stats["missing"]},
                       "host": assets[key]["host"], "client_ms": ms, "request_id": request_id,
                       "worker_rpc_ms": remote_runs[0]["rpcMs"]})
    return result


def run_arm(cluster, out, manifest, case, arm, repeat, log, reference):
    cluster.reset()
    trial = {"case": case, "arm": arm, "repeat": repeat}
    fixture, assets = manifest["cases"][case], manifest["assets"]
    prior, incoming, cells = (fixture[key] for key in ("prior", "incoming", "cells"))
    final = prior + incoming

    def engine_factory(root, dsn, token):
        return DistributedCubeEngine(root, database_url=dsn, worker_token=token)

    with cluster.coordinator(out, engine_factory=engine_factory) as client:
        for variable in VARIABLES:
            payload = {"productId": variable, "variable": variable, "kind": "continuous",
                       "spec": {"op": "band", "band": 1}}
            call(client, "/v1/products", payload)
        TimedWorker.rpc.clear()
        if arm == "incremental":
            register(client, cluster.workers, assets, prior, log, {**trial, "arm": "prepare"})
            planned(client, assets, prior, cells, cluster.workers, log, trial, "prior")
        before = snapshot(cluster.dsn)
        TimedWorker.rpc.clear()
        register_ms = register(client, cluster.workers, assets, incoming if arm == "incremental" else final, log, trial)
        rpc_ms = sum(ms for _, ms in TimedWorker.rpc)
        plan, first_ms = planned(client, assets, final, cells, cluster.workers, log, trial, "first")
        after = snapshot(cluster.dsn)
        if set(before["windows"]) - set(after["windows"]) or len(after["slices"]) != len(final):
            raise ValueError(f"Unexpected persisted windows or slices: {trial}")
        again, warm_ms = planned(client, assets, final, cells, cluster.workers, log, trial, "repeat")
        state = {"plan": plan, "catalog": after}
        correct = plan == again and state == reference.setdefault(case, state)
        if repeat == 1:
            if arm == "rebuild":
                for variable, reference_plan in zip(VARIABLES, plan, strict=True):
                    periods = sorted({assets[k]["period"] for k in final if assets[k]["variable"] == variable})
                    flat, _, _ = call(client, "/v1/query/plan", {"productId": variable, "periods": periods,
                                                                  "cells": cells, "planFormat": "flat"})
                    if (flat["records"], flat["missing"], flat["plan"]) != (
                        reference_plan["records"], reference_plan["missing"], reference_plan["metrics"]
                    ):
                        raise ValueError(f"Flat plan differs from expanded factorized plan: {case}/{variable}")
            sample_rows = samples(client, assets, final, manifest, cluster.workers)
            stable = [row["stable"] for row in sample_rows]
            if stable != reference.setdefault((case, "samples"), stable) or (
                {r["host"] for r in sample_rows if any(f["state"] == "ok" for f in r["stable"]["facts"])}
                != set(cluster.workers)
            ):
                raise ValueError(f"Worker stats did not match or no valid worker sample: {trial}")
            write_json(out / f"{case}.{arm}.samples.json", sample_rows)
            write_json(out / f"{case}.{arm}.plan.json", state)
        row = dict(**trial, kind="trial", correct=correct, registration_ms=register_ms, worker_rpc_ms=rpc_ms,
                   first_plan_ms=first_ms, repeated_plan_ms=warm_ms,
                   register_first_plan_ms=register_ms + first_ms, windows_before=len(before["windows"]),
                   windows_built=len(after["windows"]) - len(before["windows"]),
                   final_layouts=len(after["layouts"]), registered_assets=len(incoming if arm == "incremental" else final),
                   plan_records=sum(len(item["records"]) for item in plan), plan_sha256=digest(plan),
                   directory_sha256=digest(after))
        emit(log, **row)
        if not correct:
            raise ValueError(f"Final catalog or plan differs: {trial}")
        return row


def summary(rows):
    out = {}
    for case in sorted({r["case"] for r in rows}):
        data = {arm: [r for r in rows if r["case"] == case and r["arm"] == arm] for arm in ARMS}
        fields = [k for k in data[ARMS[0]][0] if k.endswith("_ms")]
        out[case] = {arm: {**{k: median(r[k] for r in recorded) for k in fields},
                           **{k: v for k, v in recorded[0].items() if k in {
                               "registered_assets", "windows_before", "windows_built", "final_layouts", "plan_records"
                           }}}
                     for arm, recorded in data.items()}
        out[case]["paired_register_first_plan_speedup"] = median(
            b["register_first_plan_ms"] / a["register_first_plan_ms"]
            for a, b in zip(data["incremental"], data["rebuild"], strict=True))
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--freeze-from", type=Path)
    parser.add_argument("--distributed-inputs", type=Path)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--pg-bin", default=Path("/usr/lib/postgresql/14/bin"), type=Path)
    parser.add_argument("--repeats", default=5, type=int)
    args = parser.parse_args()
    if bool(args.freeze_from) != bool(args.distributed_inputs) or args.repeats < 1:
        parser.error("--freeze-from and --distributed-inputs belong together; --repeats must be positive")
    args.out.mkdir(parents=True, exist_ok=False)
    if args.freeze_from:
        write_json(args.manifest, freeze(args.out, args.freeze_from, args.distributed_inputs))
        return
    raw = args.manifest.read_bytes()
    manifest = json.loads(raw)
    confirm_frozen_inputs(args.out, manifest)
    distributed.WorkerClient = TimedWorker
    rows, reference = [], {}
    with Cluster(args.out, args.pg_bin) as cluster, (args.out / "raw.jsonl").open("x") as log:
        emit(log, kind="manifest", manifest_sha256=sha256(raw).hexdigest(), postgres=cluster.version,
             source_sha256=sha256(SCRIPT.read_bytes()).hexdigest(), workers=cluster.workers)
        for case in manifest["cases"]:
            for repeat in range(1, args.repeats + 1):
                for arm in ARMS[::1 if repeat % 2 else -1]:
                    print(case, arm, repeat, flush=True)
                    rows.append(run_arm(cluster, args.out, manifest, case, arm, repeat, log, reference))
        write_json(args.out / "summary.json", {"manifest_sha256": sha256(raw).hexdigest(),
                                               "repeats": args.repeats, "cases": summary(rows)})


if __name__ == "__main__":
    main()
