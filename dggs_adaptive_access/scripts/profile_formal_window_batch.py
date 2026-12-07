"""Measure point lookup, batch lookup, and on-demand derivation over HTTP."""

import argparse
from collections import Counter, defaultdict
from contextlib import nullcontext
from hashlib import sha256
import json
from math import ceil
from pathlib import Path
from statistics import median

from sandcube.distributed import DistributedCubeEngine
from formal_cube_experiment import Cluster, call, write_json
from profile_formal_incremental_build import (VARIABLES, asset_payload, confirm_frozen_inputs,
                                               emit, planned, snapshot)
from profile_location_catalog import batched_windows
from verify_formal_factorized import digest


MODES = ("point", "batch", "on_demand")


class WindowExperiment(DistributedCubeEngine):
    mode = "point"

    def plan(self, payload):
        context = batched_windows(self) if self.mode == "batch" else nullcontext()
        with context:
            return super().plan(payload)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--pg-bin", default=Path("/usr/lib/postgresql/14/bin"), type=Path)
    parser.add_argument("--repeats", type=int, default=6)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    raw = args.manifest.read_bytes()
    manifest = json.loads(raw)
    assets = manifest["assets"]
    case = manifest["cases"]["new_layout"]
    prior, incoming, cells = (case[k] for k in ("prior", "incoming", "cells"))
    args.out.mkdir(parents=True, exist_ok=False)
    confirm_frozen_inputs(args.out, manifest)
    results = {}
    with Cluster(args.out, args.pg_bin) as cluster, (args.out / "raw.jsonl").open("x") as log:
        emit(log, kind="manifest", manifest_sha256=sha256(raw).hexdigest(), postgres=cluster.version,
             source_sha256=sha256(Path(__file__).read_bytes()).hexdigest(), workers=cluster.workers)
        state = []

        def factory(root, dsn, token):
            engine = WindowExperiment(root, database_url=dsn, worker_token=token)
            state.append(engine)
            return engine

        with cluster.coordinator(args.out, engine_factory=factory) as client:
            engine = state[0]
            catalog = engine.catalog
            lookup, store = catalog.get_window, catalog.put_window
            counter = Counter()

            def get_window(lid, cell):
                if engine.mode == "on_demand":
                    return None
                counter["point_reads"] += 1
                return lookup(lid, cell)

            def put_window(lid, cell, level, window, pad):
                counter["derived"] += 1
                if engine.mode != "on_demand":
                    store(lid, cell, level, window, pad)

            catalog.get_window, catalog.put_window = get_window, put_window
            for variable in VARIABLES:
                call(client, "/v1/products", {"productId": variable, "variable": variable,
                                              "spec": {"op": "band", "band": 1}})
            final = []
            for phase, added in (("baseline", prior), ("after_append", incoming)):
                for key in added:
                    asset = assets[key]
                    call(client, "/v1/slices", asset_payload(asset, cluster.workers, asset["variable"]))
                final.extend(added)
                before = snapshot(cluster.dsn)["windows"]
                engine.mode = "batch"
                counter.clear()
                reference, first = planned(client, assets, final, cells, cluster.workers, log,
                                           {"stage": phase, "mode": "batch"}, "first")
                after = snapshot(cluster.dsn)["windows"]
                built = counter["derived"]
                if built != len(after) - len(before) or not built or counter["point_reads"]:
                    raise ValueError(f"Batch fill did not write the expected windows: {phase}")
                emit(log, kind="first", stage=phase, mode="batch", wall_ms=first, window_sql_reads=len(VARIABLES),
                     derived=built, plan_sha256=digest(reference))
                samples = defaultdict(list)
                for trial in range(1, args.repeats + 1):
                    order = MODES[(trial - 1) % 3:] + MODES[:(trial - 1) % 3]
                    for mode in order if trial <= 3 else order[::-1]:
                        engine.mode = mode
                        counter.clear()
                        plan, elapsed = planned(client, assets, final, cells, cluster.workers, log,
                                                {"stage": phase, "trial": trial, "mode": mode}, "repeat")
                        per_product_windows = sum(len({(r["layoutId"], r["cellId"]) for r in p["records"]})
                                                  for p in plan)
                        sql_reads = counter["point_reads"] if mode == "point" else (len(VARIABLES) if mode == "batch" else 0)
                        correct = (plan == reference and counter["derived"] == (
                            per_product_windows if mode == "on_demand" else 0))
                        emit(log, kind="trial", stage=phase, mode=mode, trial=trial, wall_ms=elapsed,
                             window_sql_reads=sql_reads, derived=counter["derived"], correct=correct,
                             plan_sha256=digest(plan))
                        if not correct:
                            raise ValueError(f"Repeated plan or derivation count differs: {phase}/{trial}/{mode}")
                        samples[mode].append(elapsed)
                if snapshot(cluster.dsn)["windows"] != after:
                    raise ValueError(f"Repeated requests changed persisted windows: {phase}")
                mids = {mode: median(samples[mode]) for mode in MODES}
                gain = mids["on_demand"] - mids["batch"]
                results[phase] = {"first_batch_ms": first, "windows_built": built,
                                  "repeated_ms_p50": mids,
                                  "batch_over_on_demand_paired": median(
                                      a / b for a, b in zip(samples["on_demand"], samples["batch"], strict=True)),
                                  "estimated_request_count_break_even": (
                                      1 + ceil(max(0, first - mids["on_demand"]) / gain) if gain > 0 else None)}
        write_json(args.out / "summary.json", {"repeats": args.repeats, "cases": results})


if __name__ == "__main__":
    main()
