"""Run frozen N10 cases in separate processes and retain every outcome."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from statistics import median
import subprocess
import sys


MODES = ("flat_batch", "flat_stream", "factorized_stream")


def run_case(args, manifest, query, mode, method):
    command = [
        sys.executable, str(Path(__file__).with_name("benchmark_indexed_read.py")), manifest["dataset"],
        "--manifest", str(args.manifest), "--query", query["id"], "--mode", mode, "--method", method,
    ]
    result = subprocess.run(command, text=True, capture_output=True, env={
        **os.environ, "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1",
    })
    if result.returncode:
        return {"dataset": manifest["dataset"], "query": query["id"], "mode": mode,
                "method": method, "failure": result.stderr, "returncode": result.returncode}
    return json.loads(result.stdout)


def describe(rows):
    summary = []
    for key in sorted({(row["query"], row["mode"], row["method"]) for row in rows if "wall_ms" in row}):
        group = [r for r in rows if (r["query"], r["mode"], r["method"]) == key and "wall_ms" in r]
        summary.append({
            "query": key[0], "mode": key[1], "method": key[2], "repeats": len(group),
            "correct": sum(r["correct"] for r in group),
            "median_wall_ms": median(r["wall_ms"] for r in group),
            "peak_rss_bytes": max(r["peak_rss_bytes"] for r in group),
            "setup_peak_rss_bytes": max(r["setup_peak_rss_bytes"] for r in group),
        })
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--summary", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=2)
    parser.add_argument("--queries", nargs="+")
    parser.add_argument("--b6-only", action="store_true")
    args = parser.parse_args()
    if args.repeats <= 0:
        parser.error("repeats must be positive")
    manifest = json.loads(args.manifest.read_text())
    selected = [q for q in manifest["queries"] if not args.queries or q["id"] in args.queries]
    if not selected or (args.queries and {q["id"] for q in selected} != set(args.queries)):
        parser.error("query IDs must exist in the frozen manifest")
    arms = [(mode, "B6") for mode in MODES]
    if not args.b6_only:
        arms += [("factorized_stream", "B3"), ("factorized_stream", "OursV2")]
    rows = []
    with args.out.open("x") as stream:
        for i, query in enumerate(selected):
            reference = run_case(args, manifest, query, "reference", "B3")
            reference["correct"] = "output_sha256" in reference
            arms_for_query = [(ref, r) for r in range(args.repeats)
                              for ref in arms[(r + i) % len(arms):] + arms[:(r + i) % len(arms)]]
            rows.append(reference)
            print(json.dumps(reference), file=stream, flush=True)
            for (mode, method), repeat in arms_for_query:
                row = run_case(args, manifest, query, mode, method)
                row["repeat"] = repeat
                row["correct"] = reference["correct"] and row.get("output_sha256") == reference["output_sha256"]
                rows.append(row)
                print(json.dumps(row), file=stream, flush=True)
                print(manifest["dataset"], query["id"], mode, method, repeat, row["correct"],
                      round(row.get("wall_ms", 0), 2), flush=True)
    with args.summary.open("x") as stream:
        json.dump({"dataset": manifest["dataset"], "raw": str(args.out), "rows": len(rows),
                   "correct": sum(row["correct"] for row in rows), "summary": describe(rows)}, stream, indent=2)
    return int(not all(row["correct"] for row in rows))


if __name__ == "__main__":
    raise SystemExit(main())
