"""Check completed DGGS goal evidence and record a reproducibility manifest."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
from hashlib import file_digest, sha256
import importlib.metadata
import json
import math
from pathlib import Path
import platform


RAW = Path("results/v15/raw")
SUMMARIES = Path("results/v15/summaries")
QUERIES = Path("manifests/v15/queries")
DATASETS = ("D0_M", "D2", "D0_L")
MATRIX = "20261204T064312Z"
INDEX_RUNS = (
    ("fixed_M2_s2", "20261204T063509Z", 432),
    ("fixed_M3_s2", "20261204T063610Z", 528),
    ("D2_h3", "20261204T063610Z", 288),
)
FORMAL = "20261204T070458Z"
TEMPORAL = "20261204T071030Z"

FILES = (
    "../plan/研究成果与实验执行计划.md",
    "configs/v14/access.yaml",
    "configs/v14/dist3.yaml",
    "pyproject.toml",
    "scripts/audit_layout_storage.py",
    "scripts/benchmark_temporal_append.py",
    "scripts/benchmark_window_storage.py",
    "scripts/benchmark_layout_index.py",
    "scripts/benchmark_indexed_read.py",
    "scripts/run_indexed_read_matrix.py",
    "scripts/profile_block_reuse.py",
    "scripts/benchmark_block_reuse_e2e.py",
    "scripts/report_indexed_read_matrix.py",
    "scripts/verify_formal_factorized.py",
    "src/dggs_aa/index_v15/layout_query.py",
    "src/dggs_aa/index_v15/native_plan.py",
    "src/dggs_aa/index_v15/temporal.py",
    "src/dggs_aa/methods.py",
    "src/dggs_aa/planner.py",
    "src/dggs_aa/blocks.py",
    "archive/system_factorized_20261204/engine.py",
    "archive/system_factorized_20261204/engine.coordinator_rpc.py",
    "archive/system_factorized_20261204/test_factorized_plan.py",
    "docs/FORMAL_FACTOR_PLAN_API.md",
    "reports/v15/B6R_REMOTE_EVIDENCE.md",
    "reports/v15/LAYOUT_INDEX_PAIRED.md",
    "reports/v15/FORMAL_RPC_TIMING.md",
    "reports/v15/TEMPORAL_APPEND_AND_FORMAL.md",
    "reports/v15/WINDOW_STORAGE_PARQUET.md",
    "reports/v15/EXPERIMENT_RESULTS.md",
    "reports/v14/EXPERIMENT_CONCLUSIONS.md",
    "manifests/v15/FROZEN.md",
    "results/v15/raw/n3_20261203T123051Z.csv",
    "results/v15/raw/n3_20261203T123613Z.csv",
    "results/v15/raw/n3_20261203T122341Z.csv",
    "results/v15/summaries/n3_20261203T123051Z.json",
    "results/v15/summaries/n3_20261203T123613Z.json",
    "results/v15/summaries/n3_20261203T122341Z.json",
    "results/v15/raw/layout_storage_20261204T060804Z.json",
    "results/v15/raw/layout_storage_goal_20261204T062522Z.json",
    "results/v15/raw/layout_storage_goal_20261204T062522Z_boundary.json",
    "results/v15/raw/layout_new_year_20261204T062650Z.json",
    "results/v15/raw/factorized_read_pilot_20261204T061143Z.jsonl",
    "results/v15/raw/storage_formal_20261204T055212Z.json",
    "results/v15/raw/storage_20261204T053317Z.json",
    "results/v15/raw/layout_index_fixed_M2_s2_20261204T063243Z.json",
)

DATA_ROOTS = (Path("data/cog_v14/D0_M"), Path("data/real_v14/D2"), Path("data/cog_v14/D0_L"))
INPUT_FILES = (
    "manifests/v14/assets_fixed.parquet",
    "manifests/v14/layouts_fixed.parquet",
    "results/v14/D0_M/calibration.json",
    *(str(path / file) for path in DATA_ROOTS for file in
      ("assets.csv", "layouts.parquet", "cell_layout_r8.parquet")),
)


def require(condition, label):
    if not condition:
        raise ValueError(label)


def read_json(path):
    return json.loads(path.read_text())


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def lines_at(path, complete):
    if not path.exists():
        return []
    payload = path.read_bytes()
    rows = payload.splitlines()
    if not complete and payload and not payload.endswith(b"\n"):
        rows = rows[:-1]
    return [json.loads(row) for row in rows]


def check_indexes(files):
    result = {}
    for dataset, stamp, count in INDEX_RUNS:
        raw = RAW / f"layout_index_{dataset}_{stamp}.json"
        query = QUERIES / f"layout_index_{dataset}.json"
        data = read_json(raw)
        require(digest(query) == data["query_manifest_sha256"], f"{dataset}: frozen query mismatch")
        require(len(data["rows"]) == count and all(row["correct"] for row in data["rows"]),
                f"{dataset}: incomplete result or correctness failure")
        expected = {("I5", "assets"), ("I5", "pairs"), ("I5", "plan"),
                    ("I7", "assets"), ("I7", "pairs"), ("I7", "plan"),
                    ("compact", "assets"), ("compact", "pairs"), ("compact", "plan"),
                    ("layout_ranges", "assets"), ("layout_ranges", "pairs"), ("layout_ranges", "plan")}
        tuples = Counter((row["method"], row["output"]) for row in data["rows"])
        require(set(tuples) == expected and len(set(tuples.values())) == 1, f"{dataset}: missing result arm")
        result[dataset] = count
        files.update((raw, query))
    return result


def check_temporal(files):
    raw = RAW / f"temporal_append_{TEMPORAL}.json"
    report = read_json(raw)
    require(report["repeats"] == 5 and {x["dataset"] for x in report["cases"]} == {*DATASETS, "fixed_M3"},
            "temporal: missing cases")
    for case in report["cases"]:
        query_hash = sha256(json.dumps(case["query_manifest"], sort_keys=True).encode()).hexdigest()
        require(case["query_manifest_sha256"] == query_hash, "temporal: manifest mismatch")
        require(case["independent_checks"] == len(case["query_manifest"]) == 64, "temporal: missing checks")
        require(len(case["append_ms"]) == len(case["rebuild_ms"]) == 5, "temporal: missing repeats")
    files.add(raw)
    return sum(case["independent_checks"] for case in report["cases"])


def check_formal(files):
    old_path = RAW / f"factorized_formal_before_{FORMAL}.json"
    new_path = RAW / f"factorized_formal_{FORMAL}.json"
    old = read_json(old_path)
    new = read_json(new_path)
    key = lambda case: (case["dataset"], case["placement"], case["case"])
    before = {key(case): case for case in old["cases"]}
    after = {key(case): case for case in new["cases"]}
    require(len(before) == len(after) == 8 and before.keys() == after.keys(), "formal: incomplete case pairs")
    require(after.keys() == {(d, p, q) for d in ("D0_M", "D2")
                             for p in ("w13", "w13_w14") for q in ("native", "mixed")},
            "formal: missing dataset, worker placement or grid query")
    for k, case in after.items():
        for field in ("query", "requests", "flat_sha256", "fact_sha256"):
            require(case[field] == before[k][field], f"formal {k}: {field} changed")
        require(case["plan_groups"] > 0 and len(case["runs"]) == 3, f"formal {k}: missing plan or runs")
        for trial in case["runs"]:
            workers = trial["stats"]["remoteRuns"]
            require(len(workers) == (2 if case["placement"] == "w13_w14" else 1),
                    f"formal {k}: missing worker")
            require(trial["facts"] > 0, f"formal {k}: empty result")
    files.update((old_path, new_path))
    return sum(len(case["runs"]) for case in after.values())


def check_window_storage(files):
    """Verify the measured persistent sizes against the source window maps."""
    raw = RAW / "window_storage_parquet_20261204T073017Z.json"
    report = read_json(raw)
    require(report["compression"] == "zstd" and report["row_group_rows"] == 65536,
            "window storage: unexpected Parquet encoding")
    cases = {case["dataset"]: case for case in report["cases"]}
    require(len(cases) == len(report["cases"]) == len(DATA_ROOTS)
            and set(cases) == {root.name for root in DATA_ROOTS}, "window storage: missing or duplicate case")
    baseline = read_json(RAW / "layout_storage_20261204T060804Z.json")
    by_dataset = {Path(row["dataset"]).name: row for row in baseline["datasets"]}
    expected_inputs = {"assets.csv", "layouts.parquet", "cell_layout_r8.parquet"}
    result = {}
    for root in DATA_ROOTS:
        case = cases[root.name]
        shared, expanded = case["shared"], case["expanded"]
        require(set(case["inputs"]) == expected_inputs, f"{root}: incomplete window-map inputs")
        for name, recorded in case["inputs"].items():
            p = root / name
            require(p.stat().st_size == recorded["bytes"] and digest(p) == recorded["sha256"],
                    f"{root}: source window-map inputs changed: {name}")
            files.add(p)
        old = by_dataset[root.name]
        require(shared["owners"] == case["canonical_layouts"] == old["exact_spatial_grids"],
                f"{root}: unexpected canonical layout count")
        require(expanded["owners"] == case["assets"] == old["assets"],
                f"{root}: expanded ownership differs from the source catalog")
        require(expanded["rows"] == old["equivalent_per_asset_window_rows"]
                and 0 < shared["rows"] <= old["cell_layout_rows"], f"{root}: incompatible window rows")
        require(shared["bytes"] > 0 and expanded["bytes"] > 0, f"{root}: missing Parquet size")
        result[root.name] = {"shared_bytes": shared["bytes"], "per_asset_bytes": expanded["bytes"]}
    files.add(raw)
    return result


def check_formal_rpc(files):
    raw = RAW / "factorized_formal_rpc_20261204T073352Z.json"
    baseline = read_json(RAW / f"factorized_formal_{FORMAL}.json")
    measured = read_json(raw)
    require(measured["storage_run_sha256"] == baseline["storage_run_sha256"]
            and measured["api"] == baseline["api"], "formal RPC: different input or endpoint")
    key = lambda case: (case["dataset"], case["placement"], case["case"])
    prior = {key(case): case for case in baseline["cases"]}
    require(len(measured["cases"]) == len(prior) == 8 and
            {key(case) for case in measured["cases"]} == prior.keys(), "formal RPC: missing or duplicate cases")
    worker_count = 0
    for case in measured["cases"]:
        old = prior[key(case)]
        for field in ("query", "requests", "flat_sha256", "fact_sha256", "plan_groups", "planned_windows"):
            require(case[field] == old[field], f"formal RPC {key(case)}: changed {field}")
        require(len(case["runs"]) == len(old["runs"]) == 3, f"formal RPC {key(case)}: missing repeats")
        for trial, before in zip(case["runs"], old["runs"], strict=True):
            workers = trial["stats"]["remoteRuns"]
            urls = [worker["worker"] for worker in workers]
            require(len(urls) == len(set(urls)) and set(urls) == set(before["workers"])
                    and trial["workers"] == before["workers"] and trial["facts"] == before["facts"],
                    f"formal RPC {key(case)}: changed worker or fact coverage")
            require(math.isfinite(trial["wall_ms"]) and trial["wall_ms"] > 0, "formal RPC: invalid wall time")
            for worker in workers:
                rpc_ms = worker["rpcMs"]
                read_ms = worker["run"]["stats"]["readMs"]
                require(math.isfinite(rpc_ms) and math.isfinite(read_ms) and rpc_ms >= read_ms >= 0,
                        f"formal RPC {key(case)}: invalid worker timings")
            worker_count += len(workers)
    files.add(raw)
    return {"cases": len(measured["cases"]), "runs": 24, "worker_calls": worker_count}


def check_formal_no_coverage(files):
    raw = RAW / "factorized_formal_no_coverage_20261204T074910Z.json"
    report = read_json(raw)
    rpc = RAW / "factorized_formal_rpc_20261204T073352Z.json"
    require(report["source_file_sha256"] == digest(rpc)
            and set(report["worker_health"].values()) == {"w13", "w14"},
            "formal missing windows: different source or workers")
    cases = report["cases"]
    require(len(cases) == 4 and {(row["dataset"], row["placement"]) for row in cases}
            == {(d, p) for d in ("D0_M", "D2") for p in ("w13", "w13_w14")},
            "formal missing windows: incomplete cases")
    for case in cases:
        covered, absent = case["query"]["cells"]
        group = case["factorized_plan"]
        missing, records = case["missing"], case["flat_records"]
        require(missing == group["missing"] and case["flat_plan"] == group["plan"]
                and len(records) == len(missing) == group["slices"] == 8,
                "formal missing windows: plan or count differs")
        require(all(row["cellId"] == covered for row in records)
                and all(row["cellId"] == absent and row["reason"] == "no_coverage" for row in missing)
                and {row["sliceId"] for row in records} == {row["sliceId"] for row in missing},
                "formal missing windows: expected covered and outside cells")
    files.add(raw)
    return {"cases": len(cases), "rows": sum(len(case["missing"]) for case in cases)}


def check_remote_baseline(files):
    """Check that the historical baseline report still points at the measured runs."""
    import csv
    import re

    report = Path("reports/v15/B6R_REMOTE_EVIDENCE.md").read_text()
    inputs = re.findall(r"`(results/v14/distributed/measurements_[0-9TZ]+\.csv)` · `([a-f0-9]{64})`", report)
    require(inputs, "No archived B6R input listed")
    result = {}
    for name, checksum in inputs:
        path = Path(name)
        require(digest(path) == checksum, f"B6R: source CSV changed: {name}")
        with path.open(newline="") as stream:
            rows = list(csv.DictReader(stream))
        methods = ("B3", "B6", "B6R")
        signatures = {
            method: Counter((r["query_id"], r["repeat"]) for r in rows if r["method"] == method)
            for method in methods
        }
        require(signatures["B3"] == signatures["B6"] == signatures["B6R"],
                f"B6R: comparison methods were run on different query/repeat sets: {name}")
        counts = Counter(r["method"] for r in rows if r["status"] == "ok"
                         and r["correctness_pass"].lower() == "true")
        require(all(counts[method] >= 38 for method in methods), f"B6R: incomplete baseline: {name}")
        result[path.name] = {method: counts[method] for method in methods}
        files.add(path)
    return result


def check_read(files):
    result = {}
    references = {}
    for dataset in DATASETS:
        raw = RAW / f"indexed_read_{dataset}_{MATRIX}.jsonl"
        summary = SUMMARIES / f"indexed_read_{dataset}_{MATRIX}.json"
        manifest = QUERIES / f"indexed_read_{dataset}.json"
        query_hash = digest(manifest)
        files.update((manifest, RAW / f"block_reuse_{dataset}_20261204T064720Z.json"))
        rows = lines_at(raw, summary.exists())
        refs = {row["query"]: row for row in rows if row.get("mode") == "reference" and row.get("correct")}
        for row in rows:
            if row.get("correct"):
                ref = refs[row["query"]]
                require(row["query_manifest_sha256"] == ref["query_manifest_sha256"] == query_hash,
                        f"{dataset}: frozen query changed")
                require(all(row[field] == ref[field] for field in ("requests", "output_sha256", "output_bytes")),
                        f"{dataset}: output changed")
        ncorrect = sum(bool(row["correct"]) for row in rows)
        if summary.exists():
            head = read_json(summary)
            require(head["rows"] == len(rows) == 96 and head["correct"] == ncorrect, f"{dataset}: matrix incomplete")
            files.update((raw, summary))
        result[dataset] = {"rows": len(rows), "correct": ncorrect, "closed": summary.exists()}
        references[dataset] = refs

    raw = RAW / f"block_reuse_e2e_{MATRIX}.jsonl"
    summary = SUMMARIES / f"block_reuse_e2e_{MATRIX}.json"
    rows = lines_at(raw, summary.exists())
    for row in rows:
        if row.get("correct"):
            ref = references[row["dataset_key"]][row["query"]]
            require(all(row[field] == ref[field] for field in
                        ("query_manifest_sha256", "requests", "output_sha256", "output_bytes")),
                    "N11: output changed")
    ncorrect = sum(bool(row["correct"]) for row in rows)
    if summary.exists():
        head = read_json(summary)
        require(head["rows"] == len(rows) == 72 and head["correct"] == ncorrect, "N11: matrix incomplete")
        files.update((raw, summary))
    return result, {"rows": len(rows), "correct": ncorrect, "closed": summary.exists()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--require-complete", action="store_true")
    args = parser.parse_args()
    files = set(map(Path, (*FILES, *INPUT_FILES, __file__)))
    for root, pattern in (("src/dggs_aa", "*.py"), ("configs/v14", "*.yaml"),
                          ("configs/v15", "*.yaml"), ("tests", "test_v15*.py")):
        files.update(Path(root).rglob(pattern))
    result = {"index_rows": check_indexes(files), "temporal_checks": check_temporal(files),
              "window_storage": check_window_storage(files), "formal_rpc": check_formal_rpc(files),
              "formal_runs": check_formal(files), "formal_no_coverage": check_formal_no_coverage(files),
              "historical_remote": check_remote_baseline(files)}
    result["n10"], result["n11"] = check_read(files)
    complete = all(x["closed"] and x["correct"] == x["rows"] for x in result["n10"].values())
    complete &= result["n11"]["closed"] and result["n11"]["correct"] == result["n11"]["rows"]
    if args.require_complete:
        require(complete, "Paired N10/N11 matrices are incomplete or contain failures")
        files.add(Path("reports/v15/DGGS_RESEARCH_RESULTS.md"))
        files.add(Path(f"reports/v15/N10_N11_{MATRIX}.md"))
    for report in Path("reports/v15").glob(f"N10_N11_{MATRIX}*.md"):
        files.add(report)
    packages = ("numpy", "pandas", "pyarrow", "rasterio", "h3", "s2geometry", "shapely", "pyproj", "pyroaring")
    import rasterio
    snapshot = {
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "host": platform.node(), "python": platform.python_version(), "gdal": rasterio.__gdal_version__,
        "packages": {name: importlib.metadata.version(name) for name in packages},
        "reproduction_workdir": "dggs_adaptive_access",
        "note": "Package versions and file digests describe the files at audit time. "
                "In-progress JSONL is checked but included in files only after closure.",
        "status": result,
        "files": {str(path): {"bytes": path.stat().st_size, "sha256": digest(path)} for path in sorted(files)},
    }
    with args.out.open("x", encoding="utf-8") as output:
        json.dump(snapshot, output, ensure_ascii=False, indent=2)
        output.write("\n")
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
