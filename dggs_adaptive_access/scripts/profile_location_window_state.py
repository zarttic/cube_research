"""Time cached and reconstructed native windows against the same formal plan."""

import argparse
from collections import defaultdict
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
from statistics import median
from time import perf_counter

from psycopg.conninfo import make_conninfo
from sandcube.engine import CubeEngine

from profile_formal_location import ReadOnlyCatalog, canonical


@contextmanager
def omit_windows(catalog, missing):
    fetch, put = catalog.get_window, catalog.put_window
    rebuilt = []

    def get_window(lid, cell):
        stored = fetch(lid, cell)
        return None if cell in missing else stored

    def put_window(lid, cell, level, window, pad):
        rebuilt.append((lid, cell, window))

    catalog.get_window, catalog.put_window = get_window, put_window
    try:
        yield rebuilt
    finally:
        catalog.get_window, catalog.put_window = fetch, put


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    data = args.manifest.read_bytes()
    queries = [q for q in json.loads(data)["queries"] if q["size"] in {"small", "wide_space"}]
    dsn = make_conninfo(os.environ["SANDCUBE_DATABASE_URL"], options="-c default_transaction_read_only=on")
    engine = CubeEngine.__new__(CubeEngine)
    engine.max_cells, engine.method = 512, "OursV2"
    args.out.mkdir()
    groups = defaultdict(list)
    with closing(ReadOnlyCatalog(dsn)) as catalog, (args.out / "raw.jsonl").open("x") as raw:
        engine.catalog = catalog
        for index, query in enumerate(queries):
            payload = {**query["payload"], "planFormat": "factorized"}
            reference = canonical(engine.plan(payload), "factorized")
            modes = ("registered", "half_missing", "all_missing")
            for repeat in range(5):
                offset = (index + repeat) % len(modes)
                for mode in modes[offset:] + modes[:offset]:
                    cells = payload["cells"]
                    missing = {"registered": (), "half_missing": cells[::2],
                               "all_missing": cells}[mode]
                    with omit_windows(catalog, set(missing)) as rebuilt:
                        start = perf_counter()
                        result = engine.plan(payload)
                        elapsed = (perf_counter() - start) * 1000
                    correct = canonical(result, "factorized") == reference and len(rebuilt) == len(missing)
                    row = {"case": query["case"], "size": query["size"], "mode": mode,
                           "repeat": repeat, "plan_ms": elapsed, "recomputed_windows": len(rebuilt),
                           "correct": correct}
                    print(json.dumps(row), file=raw, flush=True)
                    if not correct:
                        raise ValueError(f"Different computed windows: {query['case']}/{mode}")
                    groups[query["size"], mode].append(row)
    summary = [{"size": size, "mode": mode, "samples": len(rows),
                "recomputed_windows": median(r["recomputed_windows"] for r in rows),
                "plan_ms_p50": median(r["plan_ms"] for r in rows)}
               for (size, mode), rows in sorted(groups.items())]
    with (args.out / "summary.json").open("x") as out:
        json.dump({"source_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
                   "manifest_sha256": sha256(data).hexdigest(), "summary": summary}, out, indent=2)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
