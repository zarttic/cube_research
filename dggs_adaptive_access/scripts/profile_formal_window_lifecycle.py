"""Compare persisted versus query-time windows over identical platform HTTP plans."""

import argparse
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path
from statistics import median

import psycopg

from sandcube.distributed import DistributedCubeEngine
from formal_cube_experiment import Cluster, call, write_json
from profile_formal_incremental_build import (VARIABLES, asset_payload, confirm_frozen_inputs,
                                               emit, planned, snapshot)
from verify_formal_factorized import digest


MODES = ("persisted", "on_demand")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--pg-bin", default=Path("/usr/lib/postgresql/14/bin"), type=Path)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    raw = args.manifest.read_bytes()
    manifest = json.loads(raw)
    assets = manifest["assets"]
    prior = manifest["cases"]["new_layout"]["prior"]
    incoming = manifest["cases"]["new_layout"]["incoming"]
    cells = manifest["cases"]["new_layout"]["cells"]
    args.out.mkdir(parents=True, exist_ok=False)
    confirm_frozen_inputs(args.out, manifest)
    samples = defaultdict(dict)
    with Cluster(args.out, args.pg_bin) as cluster, (args.out / "raw.jsonl").open("x") as log:
        emit(log, kind="manifest", manifest_sha256=sha256(raw).hexdigest(), postgres=cluster.version,
             source_sha256=sha256(Path(__file__).read_bytes()).hexdigest(), workers=cluster.workers)
        variants, losses = [], []

        def engine_factory(root, dsn, token):
            engine = DistributedCubeEngine(root, database_url=dsn, worker_token=token)
            variants.append(engine)
            return engine

        with cluster.coordinator(args.out, engine_factory=engine_factory) as client:
            catalog = variants[0].catalog
            get_window, put_window = catalog.get_window, catalog.put_window
            measurement = {"mode": "persisted", "computed": []}

            def lookup(layout, cell):
                return None if measurement["mode"] == "on_demand" else get_window(layout, cell)

            def publish(layout, cell, level, window, pad):
                measurement["computed"].append((layout, cell))
                if measurement["mode"] == "persisted":
                    put_window(layout, cell, level, window, pad)

            catalog.get_window, catalog.put_window = lookup, publish
            for variable in VARIABLES:
                call(client, "/v1/products", {"productId": variable, "variable": variable,
                                              "spec": {"op": "band", "band": 1}})
            for key in prior:
                asset = assets[key]
                call(client, "/v1/slices", asset_payload(asset, cluster.workers, asset["variable"]))
            for phase, ids in (("baseline", prior), ("after_append", prior + incoming)):
                if phase == "after_append":
                    for key in incoming:
                        asset = assets[key]
                        call(client, "/v1/slices", asset_payload(asset, cluster.workers, asset["variable"]))
                before = snapshot(cluster.dsn)["windows"]
                measurement.update(mode="persisted", computed=[])
                reference, first = planned(client, assets, ids, cells, cluster.workers, log, {"phase_group": phase}, "first")
                built = len(measurement["computed"])
                after = snapshot(cluster.dsn)["windows"]
                if not built or len(after) - len(before) != built or set(before) - set(after):
                    raise ValueError(f"Window cache maintenance differs from the frozen workload: {phase}")
                for trial in range(1, args.repeats + 1):
                    for mode in MODES[::1 if trial % 2 else -1]:
                        measurement.update(mode=mode, computed=[])
                        plan, elapsed = planned(client, assets, ids, cells, cluster.workers, log,
                                                {"phase_group": phase, "trial": trial, "mode": mode}, "repeat")
                        computed = measurement["computed"]
                        expected = {(lid, cell) for lid, cell, *_ in after} if mode == "on_demand" else set()
                        correct = plan == reference and set(computed) == expected
                        emit(log, kind="trial", phase_group=phase, trial=trial, mode=mode, wall_ms=elapsed,
                             misses=len(computed), unique_misses=len(set(computed)), correct=correct, plan_sha256=digest(plan))
                        if not correct:
                            losses.append((phase, trial, mode))
                        samples[phase][trial, mode] = elapsed
                if snapshot(cluster.dsn)["windows"] != after:
                    raise ValueError(f"A repeated request changed the persisted windows: {phase}")
                paired = [samples[phase][n, "on_demand"] - samples[phase][n, "persisted"]
                          for n in range(1, args.repeats + 1)]
                samples[phase]["summary"] = {
                    "first_persisted_ms": first, "windows_built": built, "windows_total": len(after),
                    **{f"{m}_p50_ms": median(samples[phase][n, m] for n in range(1, args.repeats + 1))
                       for m in MODES},
                    "paired_saved_ms_p50": median(paired), "paired_saved_ms_range": [min(paired), max(paired)],
                }
                # Size is the physical table and its primary-key index, including dead/free space.
                with psycopg.connect(cluster.dsn) as db:
                    samples[phase]["summary"]["window_relation_bytes"] = db.execute(
                        "SELECT pg_total_relation_size('windows')").fetchone()[0]
        write_json(args.out / "summary.json", {"repeats": args.repeats, "losses": losses,
                   "cases": {phase: rows["summary"] for phase, rows in samples.items()}})
        if losses:
            raise ValueError(f"Non-equivalent window plans: {losses}")


if __name__ == "__main__":
    main()
