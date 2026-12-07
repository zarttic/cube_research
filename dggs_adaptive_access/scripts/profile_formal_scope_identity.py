"""Check whether editing a scope and creating a fresh ID give the same facts."""

import argparse
from hashlib import sha256
import json
from pathlib import Path

import h3
import psycopg
from shapely.geometry import Polygon, box, mapping
import shapely
from shapely.ops import unary_union

from formal_cube_experiment import Cluster, call, write_json
from profile_formal_incremental_build import confirm_frozen_inputs, emit
from profile_formal_publication_race import build_fixtures, register_fixture
from verify_formal_factorized import digest, stable_facts


def set_scope(client, scope_id, geometry):
    return call(client, "/v1/scopes", {"scopeId": scope_id, "geometry": mapping(geometry), "replace": True})[0]


def worker_scope(cluster, scope_id, geometry):
    from sandcube.worker_client import WorkerClient

    for url in cluster.workers.values():
        client = WorkerClient(url, token=cluster.token)
        try:
            client.put_scope({"scopeId": scope_id, "geometry": mapping(geometry), "replace": True})
        finally:
            client.close()


def facts(client, fixture, scope_id):
    payload = {"productId": fixture["productId"], "sliceIds": fixture["sliceIds"],
               "cells": fixture["cells"], "scopeId": scope_id}
    data, elapsed, _ = call(client, "/v1/cells/stats", payload)
    results = stable_facts(data)
    if data["missing"] or len(results) != len(fixture["sliceIds"]) * len(fixture["cells"]):
        raise ValueError(f"Missing facts in scope reference: {data['missing']}")
    return results, elapsed


def clipped(cells, ratio):
    parts = []
    for cell in cells:
        geom = Polygon([(lng, lat) for lat, lng in h3.cell_to_boundary(cell)])
        west, south, east, north = geom.bounds
        parts.append(geom.intersection(box(west, south, west + ratio * (east - west), north)))
    return shapely.normalize(unary_union(parts))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--pg-bin", type=Path, default=Path("/usr/lib/postgresql/14/bin"))
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    raw = args.manifest.read_bytes()
    manifest = json.loads(raw)
    confirm_frozen_inputs(args.out, manifest)
    summary = []
    with Cluster(args.out, args.pg_bin) as cluster, (args.out / "raw.jsonl").open("x") as log:
        emit(log, kind="manifest", manifest_sha256=sha256(raw).hexdigest(),
             source_sha256=sha256(Path(__file__).read_bytes()).hexdigest(), postgres=cluster.version,
             workers=cluster.workers)
        for fixture in build_fixtures(manifest, cluster.workers, case_names=None, slice_count=2, cell_count=2):
            cluster.reset()
            with cluster.coordinator(args.out) as client:
                register_fixture(client, cluster, fixture)
                original_id = fixture["scopeId"]
                original, initial_ms = facts(client, fixture, original_id)
                for i, ratio in enumerate((0.42, 0.58, 0.71), 1):
                    new = clipped(fixture["cells"], ratio)
                    fresh_id = f"{original_id}_{i}"
                    set_scope(client, original_id, new)
                    # Scope propagation is an independent issue: record the deployed-code answer
                    # before explicitly synchronizing the worker catalogs for the cache check.
                    relay = client.post("/v1/cells/stats", json={"productId": fixture["productId"],
                                        "sliceIds": fixture["sliceIds"], "scopeId": original_id,
                                        "cells": fixture["cells"]})
                    emit(log, kind="scope_relay", case=fixture["name"], ratio=ratio,
                         status=relay.status_code, code=relay.json().get("code"))
                    worker_scope(cluster, original_id, new)
                    replaced, replaced_ms = facts(client, fixture, original_id)
                    set_scope(client, fresh_id, new)
                    fresh, fresh_ms = facts(client, fixture, fresh_id)
                    if digest(fresh) == digest(original) or not any(f["state"] == "ok" for f in fresh):
                        raise ValueError(f"The edited geometry did not discriminate this sample: {fixture['name']}")
                    with psycopg.connect(cluster.dsn) as db:
                        digests = db.execute("SELECT id, digest FROM scopes WHERE id=ANY(%s) ORDER BY id",
                                             ([original_id, fresh_id],)).fetchall()
                    if len(digests) != 2 or digests[0][1] != digests[1][1]:
                        raise ValueError("Edited and fresh geometries do not have equal scope digests")
                    row = {"kind": "trial", "case": fixture["name"], "ratio": ratio, "cells": fixture["cells"],
                           "slice_ids": fixture["sliceIds"], "assets": [a["id"] for a in fixture["chains"]],
                           "relay_status": relay.status_code, "relay_code": relay.json().get("code"),
                           "initial_ms": initial_ms, "edited_ms": replaced_ms, "fresh_ms": fresh_ms,
                           "scope_digest": digests[0][1], "edited_equals_initial": replaced == original,
                           "edited_equals_fresh": replaced == fresh, "initial": original, "edited": replaced, "fresh": fresh}
                    emit(log, **row)
                    summary.append({k: v for k, v in row.items() if k not in {"initial", "edited", "fresh"}})
        write_json(args.out / "summary.json", {"trials": len(summary),
                   "same_geometry_matches": sum(r["edited_equals_fresh"] for r in summary),
                   "retains_original": sum(r["edited_equals_initial"] for r in summary),
                   "cases": summary})


if __name__ == "__main__":
    main()
