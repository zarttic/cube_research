"""Test whether file grouping helps when successive cells revisit the same files."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from benchmark_cube import freeze_sources, load_spec, package_versions, sha256_file
from dggs_aa.cube import Cube


def run(manifest: Path, root: Path, out: Path):
    spec = load_spec(manifest)
    assets, entries, _ = freeze_sources(spec, manifest.parent, root)
    base_ids = {entry["id"] for entry in entries if entry["phase"] == "base"}
    base = [a for a in assets if a.asset_id in base_ids]
    years, variables = spec["years"], spec["variables"]
    out.mkdir(parents=True, exist_ok=False)
    records = []
    with TemporaryDirectory(dir=out) as temp, Cube.create(Path(temp) / "cube.sqlite", spec["cells"]) as cube:
        cube.append(base)
        groups = {}
        for cell in spec["cells"]:
            plan = cube.plan([cell], years, variables)
            ids = tuple(row["asset_id"] for row in plan if row["asset_id"] is not None)
            if len(ids) > 8:
                groups.setdefault(ids, []).append(cell)
        best = min((ids for ids, cells in groups.items() if len(cells) >= 3),
                   key=lambda ids: (-len(ids), ids))
        cell_set = groups[best][:3]
        with (out / "trials.jsonl").open("x", encoding="utf-8") as raw:
            for count in (1, 3):
                query = (cell_set[:count], years, variables)
                for round_id in range(5):
                    order = ("ordered", "asset") if round_id % 2 == 0 else ("asset", "ordered")
                    observed = {}
                    for access in order:
                        t = perf_counter_ns()
                        rows = cube.stats(*query, access=access)
                        ms = (perf_counter_ns() - t) / 1e6
                        observed[access] = dict(ms=ms, **cube.last_io)
                        if access == order[0]:
                            expected = rows
                        elif rows != expected:
                            raise RuntimeError("execution order changed results")
                    if any(r["reads"] != count * len(best) for r in observed.values()):
                        raise RuntimeError("read count mismatch")
                    record = dict(cells=count, round=round_id, order=order, methods=observed)
                    raw.write(json.dumps(record) + "\n")
                    raw.flush()
                    records.append(record)
    report = dict(dataset=spec["dataset"], manifest_sha256=sha256_file(manifest),
                  script_sha256=sha256_file(Path(__file__)), versions=package_versions(),
                  selected_cells=cell_set, matched_assets=list(best), repeats=5, ok=True, rows=[])
    for n in (1, 3):
        items = [r["methods"] for r in records if r["cells"] == n]
        report["rows"].append(dict(cells=n, assets=len(best),
            ordered_over_asset=median(r["ordered"]["ms"] / r["asset"]["ms"] for r in items),
            medians={a: {f: median(r[a][f] for r in items) for f in ("ms", "opens", "reads")}
                     for a in ("ordered", "asset")}))
    (out / "summary.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["rows"], ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    run(args.manifest.resolve(), args.root, args.out)
