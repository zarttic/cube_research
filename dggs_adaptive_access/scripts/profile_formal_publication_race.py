"""E28: race a real worker result against HTTP slice/scope replacement.

The experiment runs the platform coordinator API against disposable workers
and a private PostgreSQL cluster (``formal_cube_experiment.Cluster``).  A
materialized ``/v1/cells/stats`` request is frozen after its worker RPC has
returned and immediately before the coordinator publishes facts.  While the
request is parked there, the same slice (or scope) is replaced through the
coordinator HTTP API.  Releasing the barrier lets the stale result continue:

* ``current``: the platform catalog publishes the stale facts for the new
  slice/scope version with no version check;
* ``guarded``: a catalog wrapper locks the affected rows in the publication
  transaction, compares the version snapshot taken at request start with the
  current rows, and rejects the stale publication with
  ``CUBE_STALE_PUBLICATION``.

No deployed service or catalog is written.  Every trial gets a fresh private
coordinator and a reset private database.

Example::

    /home/liyajun/projects/sand_platform/.venv/bin/python \
        dggs_adaptive_access/scripts/profile_formal_publication_race.py \
        --pg-bin /usr/lib/postgresql/14/bin \
        --manifest dggs_adaptive_access/manifests/v15/formal_incremental_build_20261207T100732Z.json \
        --out dggs_adaptive_access/results/v15/raw/formal_publication_race_20261207T120000Z \
        --rounds 3 --scenarios slice

``--manifest`` is the shared formal-cube manifest::

    {
      "assets": {"asset-id": {"id", "host", "path", "period", "variable",
                               "sha256", ...}},
      "cases": {
        "existing_layout": {"prior": ["asset-id", ...],
                            "incoming": ["asset-id", ...],
                            "cells": ["8830...", ...]},
        ...
      }
    }

The manifest is expected to have been frozen by the parent harness with real
``.13``/``.14`` COGs.  ``asset_payload`` supplies the worker URL and path.

The default arm is ``--scenarios slice``.  ``--scenarios scope`` additionally
exercises the scope digest check; it is guard-only because the platform worker
caches fractional weights by ``(layout, cell, scope_id)`` without the scope
digest, so a fresh request after replacing the same scope id can reuse old
weights.  The scope arm mirrors the replacement into the disposable worker
catalogs so the reference request can start.
"""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path
from statistics import median
import threading
from time import perf_counter
from contextlib import contextmanager

import httpx
import shapely

from formal_cube_experiment import (
    Cluster, asset_payload, runtime, source_hashes, write_json,
)
from sandcube.catalog import CubeCatalog
from sandcube.distributed import DistributedCubeEngine
from sandcube.engine import DEFAULT_SCOPE
from sandcube.errors import CubeError
from sandcube.geo import cell_polygon, footprint_geometry, geometry_to_geojson


FACT_FIELDS = (
    "productId", "sliceId", "variable", "period", "cellId", "resolution",
    "scopeId", "state", "totalAreaM2", "validAreaM2", "weightSum",
    "sumValueWeight", "mean", "pixelCount", "classAreaM2", "minValue",
    "maxValue", "geometryAreaM2", "coverageError", "worker",
)


def digest_bytes(data: bytes) -> str:
    return sha256(data).hexdigest()


def digest_json(value) -> str:
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                             separators=(",", ":"), default=str).encode()).hexdigest()


def fact_rows(facts) -> list[dict]:
    return sorted(({field: fact.get(field) for field in FACT_FIELDS} for fact in facts),
                  key=lambda row: (str(row["sliceId"]), str(row["cellId"])))


def facts_digest(facts) -> str:
    return digest_json(fact_rows(facts))


def slug(text: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "._:-" else "_" for ch in text)[:60]


def resolved_asset(asset: dict, workers: dict) -> dict:
    """Return a copy whose host key is a live cluster worker host."""
    host = asset.get("host") or asset.get("worker")
    if host in workers:
        return {**asset, "host": host}
    if isinstance(host, str):
        matches = [key for key in workers if key.split(".")[-1] == host.split(".")[-1]]
        if len(matches) == 1:
            return {**asset, "host": matches[0]}
    raise ValueError(f"Asset {asset.get('id')} host {host!r} is not a live worker: "
                     f"{sorted(workers)}")


def request(client, path: str, payload: dict, *, timeout: float = 300.0) -> dict:
    """POST and retain the body even for an expected guarded rejection."""
    started = perf_counter()
    try:
        response = client.post(path, json=payload, timeout=timeout)
    except Exception as error:  # preserve transport failures as observations
        return {"path": path, "ok": False, "status": None, "body": None,
                "data": None, "ms": (perf_counter() - started) * 1000,
                "requestId": None, "exception": f"{type(error).__name__}: {error}"}
    elapsed = (perf_counter() - started) * 1000
    try:
        body = response.json()
    except ValueError:
        body = {"code": "CUBE_BAD_RESPONSE", "message": response.text[:500]}
    ok = response.status_code < 400 and body.get("code") == "OK"
    return {"path": path, "ok": ok, "status": response.status_code, "body": body,
            "data": body.get("data") if ok else None, "ms": elapsed,
            "requestId": response.headers.get("x-request-id") or body.get("requestId"),
            "exception": None}


def must(client, path: str, payload: dict) -> tuple[dict, float, str | None]:
    result = request(client, path, payload)
    if not result["ok"]:
        raise RuntimeError(f"{path} failed: HTTP {result['status']} {result['body']}")
    return result["data"], result["ms"], result["requestId"]


def query_payload(product_id: str, scope_id: str, cells: list[str],
                  slice_ids: list[str], *, materialize: bool,
                  gate: str | None = None) -> dict:
    payload = {"productId": product_id, "scopeId": scope_id, "cells": cells,
               "sliceIds": slice_ids, "materialize": materialize}
    if gate is not None:
        payload["_e28_gate"] = gate
    return payload


def server_facts(client, product_id: str, scope_id: str, cells: list[str],
                 slice_ids: list[str]) -> dict:
    result = request(client, "/v1/cells/stats",
                     query_payload(product_id, scope_id, cells, slice_ids,
                                   materialize=False))
    if not result["ok"]:
        raise RuntimeError(f"materialize=false failed: {result['body']}")
    data = result["data"]
    return {"ms": result["ms"], "facts": data["facts"], "missing": data["missing"],
            "facts_sha256": facts_digest(data["facts"]), "count": len(data["facts"])}


def snapshot_versions(catalog: CubeCatalog, payload: dict) -> dict:
    """Version state visible when the request resolves its slices and scope."""
    product_id = payload["productId"]
    slices = catalog.list_slices(product_id, periods=payload.get("periods"),
                                 slice_ids=payload.get("sliceIds"))
    scope_id = payload.get("scopeId") or DEFAULT_SCOPE
    scope = None
    if scope_id != DEFAULT_SCOPE:
        row = catalog.get_scope(scope_id)
        scope = {"id": scope_id, "digest": row["digest"]} if row is not None else {
            "id": scope_id, "digest": None}
    return {
        "slices": {row["id"]: {"digest": row["digest"], "layoutId": row["layoutId"],
                               "worker": row.get("worker"), "uri": row.get("uri")}
                   for row in slices},
        "scope": scope,
    }


class PublicationHook:
    """Shared state between the race driver and the coordinator catalog."""

    def __init__(self, *, guard: bool, timeout: float):
        self.guard = guard
        self.timeout = timeout
        self.local = threading.local()
        self.lock = threading.Lock()
        self.records: list[dict] = []
        self.prepare(block=True)

    def prepare(self, *, block: bool) -> None:
        self.gate = threading.Event()
        if not block:
            self.gate.set()
        self.ready = threading.Event()
        self.reached = threading.Event()

    def release(self) -> None:
        self.gate.set()

    def add(self, record: dict) -> dict:
        with self.lock:
            self.records.append(record)
        return record

    def record(self, gate_mode: str) -> dict | None:
        with self.lock:
            matches = [record for record in self.records
                       if record.get("gateMode") == gate_mode]
        return matches[-1] if matches else None


class RaceCatalog(CubeCatalog):
    """CubeCatalog with a pre-publication gate and optional version guard."""

    def __init__(self, database_url: str, hook: PublicationHook):
        self.hook = hook
        self.transaction = None
        super().__init__(database_url)

    @contextmanager
    def connect(self):
        if self.transaction is not None:
            yield self.transaction
        else:
            with super().connect() as db:
                yield db

    def publish_facts(self, facts: list[dict], run: dict) -> None:
        expected = getattr(self.hook.local, "expected", None)
        gate_mode = getattr(self.hook.local, "gateMode", None)
        if expected is None or gate_mode is None or run.get("kind") != "cell_stats":
            return super().publish_facts(facts, run)

        stats = run.get("stats") or {}
        remote = stats.get("remoteRuns") or []
        record = self.hook.add({
            "gateMode": gate_mode, "runId": run["id"], "factCount": len(facts),
            "factsSha256": facts_digest(facts), "expected": expected,
            "workerRpcMs": sum(float(item.get("rpcMs") or 0) for item in remote),
            "workerHosts": [item.get("worker") for item in remote],
            "workerReadCalls": sum(int(item.get("run", {}).get("stats", {}).get("readCalls") or 0)
                                   for item in remote),
            "workerReadMs": sum(float(item.get("run", {}).get("stats", {}).get("readMs") or 0)
                                for item in remote),
        })
        self.hook.ready.set()
        self.hook.reached.set()
        gate_started = perf_counter()
        if not self.hook.gate.wait(self.hook.timeout):
            record["timeout"] = True
            record["gateWaitMs"] = (perf_counter() - gate_started) * 1000
            raise CubeError("发布屏障超时。", status=504, code="CUBE_PUBLICATION_GATE_TIMEOUT")
        record["gateWaitMs"] = (perf_counter() - gate_started) * 1000

        if not self.hook.guard:
            publish_started = perf_counter()
            super().publish_facts(facts, run)
            publish_ms = (perf_counter() - publish_started) * 1000
            record["decision"] = {"checked": False, "accepted": True,
                                  "publishMs": publish_ms}
            record["publishMs"] = publish_ms
            return None

        checked_started = perf_counter()
        with super().connect() as db:
            for slice_id in expected["slices"]:
                self._lock_record(db, "slices", slice_id)
            if expected["scope"] is not None:
                self._lock_record(db, "scopes", expected["scope"]["id"])
            actual = {"slices": {}, "scope": None}
            for slice_id in expected["slices"]:
                row = db.execute(
                    "SELECT digest, layout_id FROM slices WHERE id = %s", (slice_id,)
                ).fetchone()
                actual["slices"][slice_id] = None if row is None else {
                    "digest": row["digest"], "layoutId": row["layout_id"]}
            if expected["scope"] is not None:
                row = db.execute("SELECT digest FROM scopes WHERE id = %s",
                                 (expected["scope"]["id"],)).fetchone()
                actual["scope"] = {"id": expected["scope"]["id"],
                                   "digest": None if row is None else row["digest"]}
            changed = []
            for slice_id, before in expected["slices"].items():
                after = actual["slices"].get(slice_id)
                if after is None or (
                    before["digest"], before["layoutId"]
                ) != (after["digest"], after["layoutId"]):
                    changed.append({"kind": "slice", "id": slice_id,
                                    "expected": before, "actual": after})
            if expected["scope"] is not None:
                before, after = expected["scope"], actual["scope"]
                if after is None or before["digest"] != after["digest"]:
                    changed.append({"kind": "scope", "id": before["id"],
                                    "expected": before, "actual": after})
            record["actual"] = actual
            record["decision"] = {"checked": True, "changed": changed,
                                  "checkMs": (perf_counter() - checked_started) * 1000}
            if changed:
                record["decision"]["accepted"] = False
                raise CubeError("目录版本已变化，拒绝过期发布。", status=409,
                                code="CUBE_STALE_PUBLICATION")
            self.transaction = db
            publish_started = perf_counter()
            try:
                super().publish_facts(facts, run)
            finally:
                self.transaction = None
            publish_ms = (perf_counter() - publish_started) * 1000
            record["decision"]["accepted"] = True
            record["decision"]["publishMs"] = publish_ms
            record["publishMs"] = publish_ms
        return None


class RaceEngine(DistributedCubeEngine):
    """Coordinator engine whose catalog carries the E28 publication hook."""

    def __init__(self, root, *, database_url: str, worker_token: str,
                 hook: PublicationHook):
        super().__init__(root, database_url=database_url, worker_token=worker_token)
        self.hook = hook
        base = self.catalog
        self.catalog = RaceCatalog(database_url, hook)
        base.close()

    def stats(self, payload: dict) -> dict:
        gate_mode = payload.get("_e28_gate")
        if gate_mode is not None:
            self.hook.local.expected = snapshot_versions(self.catalog, payload)
            self.hook.local.gateMode = str(gate_mode)
        try:
            return super().stats(payload)
        finally:
            self.hook.local.expected = None
            self.hook.local.gateMode = None


def scope_geometry(cells: list[str]):
    geometry = shapely.union_all([cell_polygon(cell) for cell in cells])
    if geometry.is_empty:
        raise ValueError(f"Cells produced an empty scope: {cells}")
    return geometry


def asset_footprint(asset: dict):
    layout = asset.get("layout")
    if not isinstance(layout, dict) or "affine" not in layout:
        return None
    a, b, c, d, e, f = (float(value) for value in layout["affine"])
    width, height = int(layout["width"]), int(layout["height"])
    xs = (c, c + a * width + b * height)
    ys = (f, f + d * width + e * height)
    bounds = (min(xs), min(ys), max(xs), max(ys))
    return footprint_geometry(bounds, layout["crs"])


def content_id(asset: dict) -> str:
    return str(asset.get("sha256") or asset.get("fast_digest") or asset.get("id"))


def choose_slices(prior_assets: list[dict], incoming_assets: list[dict],
                  cells: list[str], limit: int):
    """Pick prior assets covering one common cell, preferring both workers."""
    geometry = {cell: cell_polygon(cell) for cell in cells}
    footprints = {id(asset): asset_footprint(asset) for asset in [*prior_assets,
                                                                 *incoming_assets]}
    best = None
    for cell in cells:
        polygon = geometry[cell]
        covering = [asset for asset in prior_assets
                    if footprints[id(asset)] is not None
                    and footprints[id(asset)].intersects(polygon)]
        if not covering:
            continue
        incoming = [asset for asset in incoming_assets
                    if footprints[id(asset)] is not None
                    and footprints[id(asset)].intersects(polygon)]
        score = (len({asset["host"] for asset in covering}), bool(incoming),
                 len(covering))
        if best is None or score > best[0]:
            best = (score, cell, covering, incoming)
    if best is None:
        return [], None, []
    _, cell, covering, incoming = best
    selected, seen = [], set()
    for asset in covering:
        if asset["host"] not in seen:
            selected.append(asset)
            seen.add(asset["host"])
        if len(selected) >= limit:
            break
    for asset in covering:
        if asset not in selected:
            selected.append(asset)
        if len(selected) >= limit:
            break
    target = selected[0]
    incoming_choice = next(
        (asset for asset in incoming
         if content_id(asset) != content_id(target)
         and asset["host"] != target["host"]),
        next((asset for asset in incoming
              if content_id(asset) != content_id(target)),
             incoming[0] if incoming else None),
    )
    common = []
    for candidate in cells:
        polygon = geometry[candidate]
        if all(footprints[id(asset)] is None
               or footprints[id(asset)].intersects(polygon) for asset in selected) and (
            incoming_choice is None
            or (footprints[id(incoming_choice)] is not None
                and footprints[id(incoming_choice)].intersects(polygon))
        ):
            common.append(candidate)
    return selected, incoming_choice, common


def build_fixtures(manifest: dict, workers: dict, *, case_names: list[str] | None,
                   slice_count: int, cell_count: int) -> list[dict]:
    assets = manifest.get("assets")
    cases = manifest.get("cases")
    if not isinstance(assets, dict) or not isinstance(cases, dict):
        raise ValueError("Manifest must contain 'assets' and 'cases'")
    names = list(cases) if not case_names else case_names
    fixtures = []
    for name in names:
        if name not in cases:
            raise ValueError(f"Unknown manifest case {name!r}")
        case = cases[name]
        cells = [str(cell) for cell in case.get("cells") or []][:cell_count]
        if not cells:
            raise ValueError(f"Case {name!r} has no H3 cells")
        prior_keys = list(case.get("prior") or [])
        incoming_keys = list(case.get("incoming") or [])
        if not prior_keys:
            raise ValueError(f"Case {name!r} has no prior assets")
        prior_assets = [resolved_asset(assets[key], workers) for key in prior_keys]
        incoming_assets = [resolved_asset(assets[key], workers) for key in incoming_keys]
        variables = sorted({asset.get("variable") for asset in prior_assets
                            if asset.get("variable")})
        if case.get("variable"):
            variables = [case["variable"]]
        if not variables:
            raise ValueError(f"Case {name!r} does not declare a variable")
        all_cells = cells
        best = None
        for variable in variables:
            group_prior = [asset for asset in prior_assets
                           if asset.get("variable") == variable]
            group_incoming = [asset for asset in incoming_assets
                              if asset.get("variable") == variable]
            selected, incoming, common = choose_slices(
                group_prior, group_incoming, all_cells, slice_count)
            if selected:
                score = (len({asset["host"] for asset in selected}),
                         bool(incoming), len(common), len(group_prior))
                if best is None or score > best[0]:
                    best = (score, variable, selected, incoming, common)
        if best is None:
            raise ValueError(f"Case {name!r} has no prior asset covering its cells")
        _, variable, prior_assets, incoming, common = best
        if not common:
            raise ValueError(f"Case {name!r} has no cell covered by the selected assets")
        cells = common[:cell_count]
        product_id = case.get("productId") or f"e28_{slug(name)}_{slug(str(variable))}"
        spec = case.get("spec") or next(
            (asset["spec"] for asset in prior_assets
             if isinstance(asset.get("spec"), dict) and asset["spec"].get("op")),
            {"op": "band", "band": int(case.get("band") or 1)},
        )
        scope_id = "e28_scope_" + digest_json({"case": name, "cells": cells})[:12]
        geometry = scope_geometry(cells)
        prior = []
        for index, asset in enumerate(prior_assets):
            prior.append({"asset": asset, "sliceId": f"e28_{slug(name)}_{index}"})
        fixtures.append({
            "name": name, "slug": slug(name), "productId": product_id,
            "product": {"productId": product_id, "name": f"E28 {name}",
                        "variable": variable, "kind": "continuous", "spec": spec,
                        "unit": None},
            "chains": [item["asset"] for item in prior],
            "sliceIds": [item["sliceId"] for item in prior],
            "incoming": incoming, "targetSlice": prior[0]["sliceId"],
            "targetIndex": 0, "cells": cells, "scopeId": scope_id,
            "scopeGeometry": geometry,
            "workers": sorted({item["asset"]["host"] for item in prior}),
            "variables": sorted({asset["variable"] for asset in [*prior_assets,
                                                                 *incoming_assets]}),
        })
    return fixtures


def register_fixture(client, cluster: Cluster, fixture: dict) -> dict:
    product, product_ms, _ = must(client, "/v1/products", fixture["product"])
    scope_payload = {"scopeId": fixture["scopeId"],
                     "geometry": geometry_to_geojson(fixture["scopeGeometry"]),
                     "replace": False}
    scope, scope_ms, _ = must(client, "/v1/scopes", scope_payload)
    slices = []
    for asset, slice_id in zip(fixture["chains"], fixture["sliceIds"], strict=True):
        data, ms, request_id = must(
            client, "/v1/slices",
            asset_payload(asset, cluster.workers, fixture["productId"],
                          slice_id=slice_id, replace=False),
        )
        slices.append({"assetId": asset["id"], "host": asset["host"],
                       "sliceId": slice_id, "status": data.get("status"),
                       "digest": data.get("digest"), "worker": data.get("worker"),
                       "ms": ms, "requestId": request_id})
    return {"product": product, "productMs": product_ms, "scope": scope,
            "scopeMs": scope_ms, "slices": slices}


def replace_slice(client, cluster: Cluster, fixture: dict) -> dict:
    incoming = fixture["incoming"]
    if incoming is None:
        raise ValueError(f"Case {fixture['name']!r} has no incoming asset")
    result = request(client, "/v1/slices",
                     asset_payload(incoming, cluster.workers, fixture["productId"],
                                   slice_id=fixture["targetSlice"], replace=True))
    if not result["ok"]:
        raise RuntimeError(f"Slice replacement failed: {result['body']}")
    return {"kind": "slice", "assetId": incoming["id"], "host": incoming["host"],
            "sliceId": fixture["targetSlice"], "ms": result["ms"],
            "status": result["data"].get("status"),
            "digest": result["data"].get("digest"),
            "layoutId": result["data"].get("layoutId"),
            "worker": result["data"].get("worker")}


def replace_scope(client, cluster: Cluster, fixture: dict, round_index: int) -> dict:
    original = fixture["scopeGeometry"]
    replacement = original.buffer(0.0002 * (round_index + 1))
    if replacement.equals(original):
        replacement = original.buffer(0.001)
    payload = {"scopeId": fixture["scopeId"],
               "geometry": geometry_to_geojson(replacement), "replace": True}
    result = request(client, "/v1/scopes", payload)
    if not result["ok"]:
        raise RuntimeError(f"Scope replacement failed: {result['body']}")
    # The coordinator stats path re-registers its scope on each worker without
    # replace=true.  Mirror the replacement into the disposable worker catalogs
    # so the post-replacement reference can start.  This is fixture setup on
    # the private cluster only, not a change to the platform source.
    canonical = shapely.from_wkb(shapely.to_wkb(shapely.normalize(replacement)))
    worker_payload = {"scopeId": fixture["scopeId"],
                      "geometry": geometry_to_geojson(canonical), "replace": True}
    worker_ms = 0.0
    for url in cluster.workers.values():
        started = perf_counter()
        response = httpx.post(f"{url}/v1/scopes", json=worker_payload, timeout=30,
                              headers={"Authorization": f"Bearer {cluster.token}"})
        worker_ms += (perf_counter() - started) * 1000
        body = response.json()
        if response.status_code >= 400 or body.get("code") != "OK":
            raise RuntimeError(f"Worker scope replacement failed on {url}: {body}")
    fixture["scopeGeometry"] = replacement
    return {"kind": "scope", "scopeId": fixture["scopeId"], "ms": result["ms"],
            "workerSyncMs": worker_ms,
            "status": result["data"].get("status"),
            "digest": result["data"].get("digest")}


def run_trial(cluster: Cluster, fixture: dict, *, arm: str, scenario: str,
              round_index: int, out: Path, timeout: float) -> dict:
    hook = PublicationHook(guard=arm == "guarded", timeout=timeout)
    trial_out = out / "coordinators" / (
        f"{arm}-{fixture['slug']}-{scenario}-r{round_index}")
    trial_out.mkdir(parents=True, exist_ok=True)

    def factory(root, dsn, token):
        return RaceEngine(root, database_url=dsn, worker_token=token, hook=hook)

    cluster.reset()
    with cluster.coordinator(trial_out, engine_factory=factory) as client:
        setup = register_fixture(client, cluster, fixture)
        query = query_payload(fixture["productId"], fixture["scopeId"],
                              fixture["cells"], fixture["sliceIds"], materialize=True)
        hook.prepare(block=True)
        stale_payload = {**query, "_e28_gate": "stale"}
        stale_box = {}

        def stale_worker() -> None:
            try:
                stale_box["result"] = request(client, "/v1/cells/stats", stale_payload)
            finally:
                hook.reached.set()

        started = perf_counter()
        future = threading.Thread(target=stale_worker, daemon=True)
        future.start()
        if not hook.reached.wait(timeout):
            raise RuntimeError("Stale request never reached the publication barrier")
        if not hook.ready.is_set():
            future.join(timeout)
            result = stale_box.get("result")
            raise RuntimeError(
                "Stale request ended before it reached publication: "
                f"{result}")
        ready_offset = (perf_counter() - started) * 1000
        inflight = future.is_alive()
        if not inflight:
            raise RuntimeError("Stale request left the barrier before replacement")
        try:
            if scenario == "slice":
                replacement = replace_slice(client, cluster, fixture)
            elif scenario == "scope":
                replacement = replace_scope(client, cluster, fixture, round_index)
            else:
                raise ValueError(f"Unknown scenario {scenario!r}")
            pre_release = server_facts(client, fixture["productId"], fixture["scopeId"],
                                       fixture["cells"], fixture["sliceIds"])
        finally:
            release_offset = (perf_counter() - started) * 1000
            barrier_wait = release_offset - ready_offset
            hook.release()
            future.join(timeout)
        future.join(timeout)
        if future.is_alive():
            raise RuntimeError("Stale request did not finish after release")
        stale_result = stale_box["result"]
        stale_total = stale_result["ms"]
        stale_record = hook.record("stale")
        post_release = server_facts(client, fixture["productId"], fixture["scopeId"],
                                    fixture["cells"], fixture["sliceIds"])

        hook.prepare(block=False)
        reference_payload = {**query, "_e28_gate": "valid"}
        reference = request(client, "/v1/cells/stats", reference_payload)
        if not reference["ok"]:
            raise RuntimeError(f"Reference stats failed: {reference['body']}")
        reference_record = hook.record("valid")
        reference_db = server_facts(client, fixture["productId"], fixture["scopeId"],
                                    fixture["cells"], fixture["sliceIds"])
        reference_data = reference["data"]
        reference_digest = facts_digest(reference_data["facts"])

        expected_target = None
        if stale_record:
            expected_target = stale_record.get("expected", {}).get("slices", {}).get(
                fixture["targetSlice"])
        decision = (stale_record or {}).get("decision") or {}
        stale_body = stale_result.get("body") or {}
        guard_rejected = (not stale_result["ok"]
                          and stale_body.get("code") == "CUBE_STALE_PUBLICATION")
        stale_facts = (stale_result.get("data") or {}).get("facts", [])
        stale_digest = facts_digest(stale_facts)
        post_release_digest = post_release["facts_sha256"]
        stale_visible = post_release["count"] > 0
        values_changed = (stale_visible
                          and post_release_digest != reference_digest)
        reference_matches = reference_db["facts_sha256"] == reference_digest
        reference_clean = reference_matches and not reference_data.get("missing")
        reference_record_decision = (reference_record or {}).get("decision") or {}
        current_accept = bool(reference_record_decision.get("accepted"))
        stale_clean = not ((stale_result.get("data") or {}).get("missing") or [])
        if arm == "current":
            correct = (stale_result["ok"] and stale_visible and stale_clean
                       and post_release_digest == stale_digest
                       and reference_clean and pre_release["count"] == 0)
        else:
            correct = (guard_rejected and not stale_visible
                       and decision.get("accepted") is False
                       and reference_clean and current_accept
                       and pre_release["count"] == 0)
        row = {
            "type": "trial", "arm": arm, "case": fixture["name"],
            "scenario": scenario, "round": round_index,
            "productId": fixture["productId"], "scopeId": fixture["scopeId"],
            "cells": fixture["cells"], "sliceIds": fixture["sliceIds"],
            "targetSlice": fixture["targetSlice"],
            "workerHosts": fixture["workers"],
            "setup": setup, "replacement": replacement,
            "stale": {
                "ok": stale_result["ok"], "status": stale_result["status"],
                "code": stale_body.get("code"),
                "ms": stale_total, "readyOffsetMs": ready_offset,
                "barrierWaitMs": barrier_wait, "inflightAtReplacement": inflight,
                "factCount": len(stale_facts),
                "factsSha256": stale_digest,
                "workerResult": stale_record and {
                    key: stale_record.get(key) for key in
                    ("gateMode", "runId", "factCount", "factsSha256",
                     "workerRpcMs", "workerHosts", "workerReadCalls", "workerReadMs",
                     "gateWaitMs", "publishMs")
                },
                "expectedTarget": expected_target,
                "decision": decision,
            },
            "preRelease": {key: pre_release[key] for key in
                           ("ms", "count", "facts_sha256", "missing")},
            "postRelease": {key: post_release[key] for key in
                            ("ms", "count", "facts_sha256", "missing")},
            "staleVisible": stale_visible,
            "valuesChanged": values_changed,
            "guardRejected": guard_rejected,
            "reference": {
                "ms": reference["ms"], "count": len(reference_data["facts"]),
                "factsSha256": reference_digest,
                "missing": reference_data.get("missing") or [],
                "guardDecision": reference_record_decision,
                "dbFactsSha256": reference_db["facts_sha256"],
                "dbCount": reference_db["count"],
                "dbMatches": reference_matches,
            },
            "correct": bool(correct),
        }
        if not correct:
            row["negative"] = {
                "reason": "stale publication visibility or guarded rejection "
                          "differed from the expected arm behavior",
                "expected": ("stale facts persist for current arm"
                             if arm == "current" else
                             "stale publication rejected and no stale facts"),
            }
        return row


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg-bin", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--slices", type=int, default=2,
                        help="prior slices per case (at least one per worker host)")
    parser.add_argument("--cells", type=int, default=2)
    parser.add_argument("--scenarios", default="slice",
                        help="slice and/or scope (scope is guard-only; see summary caveat)")
    parser.add_argument("--arms", default="current,guarded")
    parser.add_argument("--cases", default=None,
                        help="comma-separated manifest case names (default: all)")
    parser.add_argument("--timeout", type=float, default=300.0,
                        help="publication barrier timeout in seconds")
    args = parser.parse_args()
    if args.rounds < 1 or args.slices < 1 or args.cells < 1:
        parser.error("--rounds, --slices and --cells must be positive")
    scenarios = [item.strip() for item in args.scenarios.split(",") if item.strip()]
    arms = [item.strip() for item in args.arms.split(",") if item.strip()]
    if not scenarios or set(scenarios) - {"slice", "scope"}:
        parser.error("--scenarios must contain slice and/or scope")
    if not arms or set(arms) - {"current", "guarded"}:
        parser.error("--arms must contain current and/or guarded")
    case_names = ([item.strip() for item in args.cases.split(",") if item.strip()]
                  if args.cases else None)

    manifest_bytes = args.manifest.read_bytes()
    manifest = json.loads(manifest_bytes)
    args.out.mkdir(parents=True, exist_ok=False)
    trials: list[dict] = []
    failures: list[dict] = []
    with (args.out / "raw.jsonl").open("x", encoding="utf-8") as raw:
        def emit(row: dict) -> None:
            print(json.dumps(row, ensure_ascii=False), file=raw, flush=True)

        try:
            with Cluster(args.out, args.pg_bin) as cluster:
                fixtures = build_fixtures(manifest, cluster.workers,
                                          case_names=case_names,
                                          slice_count=args.slices,
                                          cell_count=args.cells)
                emit({
                    "type": "manifest",
                    "source_sha256": digest_bytes(Path(__file__).read_bytes()),
                    "manifest_sha256": digest_bytes(manifest_bytes),
                    "platform": source_hashes(), "runtime": runtime(),
                    "workers": cluster.workers,
                    "pgVersion": cluster.version,
                    "cases": [
                        {"name": fixture["name"], "productId": fixture["productId"],
                         "scopeId": fixture["scopeId"], "cells": fixture["cells"],
                         "sliceIds": fixture["sliceIds"],
                         "workerHosts": fixture["workers"],
                         "targetSlice": fixture["targetSlice"],
                         "incoming": fixture["incoming"]["id"]
                         if fixture["incoming"] else None}
                        for fixture in fixtures
                    ],
                    "config": {"rounds": args.rounds, "scenarios": scenarios,
                               "arms": arms, "slices": args.slices,
                               "cells": args.cells, "guard":
                               "transactional row lock + digest/layout snapshot"},
                })
                trial_index = 0
                for fixture in fixtures:
                    for scenario in scenarios:
                        for round_index in range(args.rounds):
                            order = arms if (trial_index % 2 == 0) else arms[::-1]
                            for arm in order:
                                trial = run_trial(
                                    cluster, dict(fixture), arm=arm,
                                    scenario=scenario, round_index=round_index,
                                    out=args.out, timeout=args.timeout,
                                )
                                emit(trial)
                                trials.append(trial)
                                if not trial["correct"]:
                                    failures.append(trial)
                                trial_index += 1
        finally:
            summary = summarize(trials, failures, args)
            write_json(args.out / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if failures:
        raise SystemExit(f"{len(failures)} E28 trial(s) failed; see {args.out}")


def summarize(trials: list[dict], failures: list[dict], args) -> dict:
    groups = {}
    for trial in trials:
        groups.setdefault((trial["arm"], trial["scenario"]), []).append(trial)

    def metrics(rows):
        def median_of(path):
            values = []
            for row in rows:
                value = row
                for key in path:
                    value = value.get(key) if isinstance(value, dict) else None
                if isinstance(value, (int, float)):
                    values.append(float(value))
            return median(values) if values else None
        return {
            "trials": len(rows), "passed": sum(row["correct"] for row in rows),
            "staleVisible": sum(row["staleVisible"] for row in rows),
            "guardRejected": sum(row["guardRejected"] for row in rows),
            "valuesChanged": sum(row["valuesChanged"] for row in rows),
            "staleTotalMs": median_of(("stale", "ms")),
            "workerReadyMs": median_of(("stale", "readyOffsetMs")),
            "barrierWaitMs": median_of(("stale", "barrierWaitMs")),
            "replacementMs": median_of(("replacement", "ms")),
            "publishMs": median_of(("stale", "workerResult", "publishMs")),
            "gateWaitMs": median_of(("stale", "workerResult", "gateWaitMs")),
            "referenceMs": median_of(("reference", "ms")),
            "workerRpcMs": median_of(("stale", "workerResult", "workerRpcMs")),
        }

    return {
        "manifest_sha256": digest_bytes(args.manifest.read_bytes()),
        "source_sha256": digest_bytes(Path(__file__).read_bytes()),
        "trials": len(trials), "correct": sum(row["correct"] for row in trials),
        "failures": len(failures),
        "groups": {f"{arm}/{scenario}": metrics(rows)
                   for (arm, scenario), rows in sorted(groups.items())},
        "negativeObservations": [
            {"arm": row["arm"], "case": row["case"],
             "scenario": row["scenario"], "round": row["round"],
             "staleVisible": row["staleVisible"],
             "guardRejected": row["guardRejected"],
             "valuesChanged": row["valuesChanged"],
             "negative": row.get("negative")}
            for row in failures
        ],
        "scopeCaveat": (
            "the platform worker caches fractional weights by "
            "(layout, cell, scopeId) and does not include the scope digest; a "
            "fresh request after replacing the same scope id can reuse old "
            "weights. Slice scenario is authoritative for value replacement; "
            "scope scenario is a guard/version-boundary check."
            if "scope" in args.scenarios.split(",") else None
        ),
        "schema": {
            "type=trial": "one stale request plus one post-replacement reference",
            "stale.readyOffsetMs": "request start to worker-result publication barrier",
            "stale.barrierWaitMs": "worker barrier to release, including HTTP replacement",
            "stale.decision": "catalog guard decision or current-arm acceptance",
            "preRelease": "materialize=false facts after replacement, before stale publish",
            "postRelease": "materialize=false facts after stale request completion",
            "reference": "fresh materialized stats and the facts it published",
            "correct": "current arm publishes visible stale facts; guarded arm "
                       "rejects them and still accepts a current publication",
        },
    }


if __name__ == "__main__":
    main()
