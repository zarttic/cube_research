"""Freeze and orchestrate three-node execution experiments without deploying worker code."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from hashlib import sha256
import json
import math
from pathlib import Path
import shlex
from statistics import median
import subprocess
import time


ARMS = ["whole", "window_reopen", "window_shared", "bbox", "planned"]
REMOTE_ENV = ["env", "PYTHONDONTWRITEBYTECODE=1", "OPENBLAS_NUM_THREADS=1", "OMP_NUM_THREADS=1",
              "PYTHONPATH=/home/liyajun/projects/sandcube_worker/packages/sandcube/src:"
              "/home/liyajun/projects/sandcube_worker/run/postgresql-python"]


def freeze(source, diagnostic):
    import h3

    raw = source.read_bytes()
    d2 = next(case["manifest"] for case in json.loads(raw)["results"] if case["manifest"]["dataset"] == "D2")
    cells = d2["cells"]
    sparse = list(dict.fromkeys(cells[::4]))
    parents = list(dict.fromkeys(h3.cell_to_parent(c, 7) for c in cells))
    dense = [cell for parent in parents for cell in (parent, *sorted(h3.cell_to_children(parent, 8)))]
    arms = ARMS.copy()
    initial = ["2018", "2019", "2020"]
    cases = [
        {"name": "sparse", "cells": sparse, "periods": initial, "arms": arms},
        {"name": "dense", "cells": dense, "periods": initial, "arms": arms},
        {"name": "append", "cells": dense, "periods": [*initial, "2021"], "arms": [*arms, "incremental"]},
    ]
    if diagnostic:
        coarse_parents = list(dict.fromkeys(h3.cell_to_parent(c, 6) for c in cells))
        coarse = [cell for parent in coarse_parents
                  for cell in (parent, *sorted(h3.cell_to_children(parent, 7)))]
        block_arms = ["window_shared", "block_stream", "planned"]
        cases = [
            {"name": "dense", "cells": dense, "periods": initial, "arms": block_arms},
            {"name": "coarse_dense", "cells": coarse, "periods": initial, "arms": block_arms},
        ]
    inputs = {Path(a["uri"]).name: a["uri"] for a in d2["assets"]}
    on13 = [(name, year) for name, year in (
        ("LC08_L2SP_119031_20180818_02_T2_NDVI.tif", "2018"),
        ("LC08_L2SP_119031_20190805_02_T1_NDVI.tif", "2019"),
        ("LC08_L2SP_119031_20210709_02_T2_NDVI.tif", "2021"),
    )]
    on14 = [
        ("LC08_L2SP_119031_20200722_02_T1_NDVI.tif", "2020"),
        ("LE07_L2SP_119031_20210717_02_T1_NDVI.tif", "2021"),
    ]
    common = "/home/liyajun/projects"
    return {
        "source_sha256": sha256(raw).hexdigest(),
        "scheme": "H3", "band": 1, "statistic": "fractional native-pixel areas with GDAL mask",
        "cases": cases,
        "nodes": [
            {"name": "w13", "host": "10.136.1.13",
             "python": f"{common}/cube_research/dggs_adaptive_access/.venv/bin/python",
             "assets": [{"id": name, "period": year, "path": inputs[name]} for name, year in on13]},
            {"name": "w14", "host": "10.136.1.14",
             "python": f"{common}/sandcube_worker/.venv/bin/python",
             "assets": [{"id": name, "period": year, "path": f"{common}/sandcube_worker/data/landsat/{name}"}
                        for name, year in on14]},
        ],
    }


def check_row(row, reference):
    expected, actual = reference["facts"], row["facts"]
    if expected.keys() != actual.keys():
        return "different fact keys"
    for key, (count, weight, total) in expected.items():
        n, w, v = actual[key]
        if n != count or not math.isclose(w, weight, rel_tol=1e-8, abs_tol=1e-7) or not math.isclose(
            v, total, rel_tol=1e-8, abs_tol=1e-7
        ):
            return f"{key}: expected {[count, weight, total]} got {[n, w, v]}"
    return None


def dispatch(node, manifest, repeats, source, directory):
    job = {"assets": node["assets"], "cases": manifest["cases"], "repeats": repeats}
    remote = shlex.join([*REMOTE_ENV, node["python"], "-B", "-c", source])
    command = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
               "-o", "ConnectTimeout=8", f"liyajun@{node['host']}", remote]
    started = time.perf_counter()
    references, rows = {}, []
    with (directory / f"{node['name']}.jsonl").open("x", encoding="utf-8") as output, (
        directory / f"{node['name']}.stderr.log"
    ).open("x", encoding="utf-8") as errors:
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=errors, text=True) as process:
            process.stdin.write(json.dumps(job))
            process.stdin.close()
            for line in process.stdout:
                row = json.loads(line)
                if row["type"] == "reference":
                    references[row["case"]] = row
                if row["type"] == "trial":
                    error = row.get("error")
                    if not error:
                        error = check_row(row, references[row["case"]])
                    row.update(correct=error is None, discrepancy=error)
                    rows.append(row)
                    print(node["name"], row["case"], row["arm"], row["repeat"],
                          f"{row.get('worker_ms', 0):.0f} ms", "OK" if error is None else "FAIL", flush=True)
                print(json.dumps(row), file=output, flush=True)
            code = process.wait()
    counts = Counter((row["case"], row["arm"]) for row in rows)
    expected = {(case["name"], arm): repeats for case in manifest["cases"] for arm in case["arms"]}
    return {
        "node": node["name"], "returncode": code, "complete": counts == expected,
        "coordinator_ms": (time.perf_counter() - started) * 1000, "rows": len(rows),
        "correct": sum(row["correct"] for row in rows),
        "medians": [
            {"case": case, "arm": arm, **{
                key: median(valid) for key in ("worker_ms", "read_calls", "read_ms", "reduce_ms", "geometry_ms",
                                               "logical_bytes", "peak_rss_bytes", "opens", "tile_touches",
                                               "unique_asset_tiles", "fact_hits")
                if (valid := [row[key] for row in rows if row["case"] == case and row["arm"] == arm and row["correct"]])
            }}
            for case, arm in expected
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--block-diagnostic", action="store_true")
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if args.source:
        with args.manifest.open("x", encoding="utf-8") as out:
            json.dump(freeze(args.source, args.block_diagnostic), out, indent=2)
        return
    if args.out is None or args.repeats < 1:
        parser.error("Provide --out and positive --repeats")
    raw = args.manifest.read_bytes()
    manifest = json.loads(raw)
    code = Path(__file__).with_name("profile_cube_execution_worker.py").read_text()
    args.out.mkdir(parents=True)
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(dispatch, node, manifest, args.repeats, code, args.out) for node in manifest["nodes"]]
        results = [task.result() for task in tasks]
    summary = {"observed_at": datetime.now(timezone.utc).isoformat(),
               "manifest_sha256": sha256(raw).hexdigest(), "worker_sha256": sha256(code.encode()).hexdigest(),
               "repeats": args.repeats, "coordinator_wall_ms": (time.perf_counter() - started) * 1000,
               "workers": results}
    with (args.out / "summary.json").open("x", encoding="utf-8") as out:
        json.dump(summary, out, indent=2)
    if any(w["returncode"] or not w["complete"] or w["correct"] != w["rows"] for w in results):
        raise SystemExit(f"Incomplete or incorrect batch. See {args.out}")
    print(f"Verified {sum(w['correct'] for w in results)} trials in {args.out}")


if __name__ == "__main__":
    main()
