"""Command line interface: python -m dggs_aa.cli <command> --config configs/pilot.yaml"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .core import ensure_dir, load_config, read_json, save_assets_csv, write_json


def _cfg(args) -> dict:
    return load_config(args.config)


def cmd_mock(args) -> None:
    from .mock import generate

    cfg = _cfg(args)
    assets = generate(cfg, force=args.force)
    inv_dir = ensure_dir(Path(cfg["_root"]) / cfg["data"]["inventory_dir"])
    save_assets_csv(inv_dir / "assets.csv", assets)
    print(f"generated {len(assets)} COGs; total {sum(a.file_size for a in assets)/2**30:.2f} GiB")


def cmd_inventory(args) -> None:
    from .inventory import check_cog_layout, scan

    cfg = _cfg(args)
    assets = scan(cfg, with_sha=getattr(args, 'sha', False))
    check = check_cog_layout(cfg, assets)
    print(f"inventory: {len(assets)} assets, total {sum(a.file_size for a in assets)/2**30:.2f} GiB")
    print(f"COG layout check: {check}")


def cmd_mapping(args) -> None:
    from .core import load_assets_csv
    from .grid import build_mapping, save_mapping, mapping_path

    cfg = _cfg(args)
    assets = load_assets_csv(Path(cfg["_root"]) / cfg["data"]["inventory_dir"] / "assets.csv")
    aoi = read_json(Path(cfg["_root"]) / cfg["data"]["aoi_file"])
    res = getattr(args, 'resolution', None) or int(cfg["grid"]["resolution"])
    rows = build_mapping(cfg, assets, aoi=aoi, res=res)
    p = mapping_path(cfg, res)
    save_mapping(p, rows)
    print(f"mapping: {len(rows)} cell-asset windows -> {p}")


def cmd_queries(args) -> None:
    from .core import load_assets_csv
    from .grid import load_mapping, mapping_path
    from .queries import annotate_query_blocks, build_queries, save_queries

    cfg = _cfg(args)
    assets = load_assets_csv(Path(cfg["_root"]) / cfg["data"]["inventory_dir"] / "assets.csv")
    mapping = load_mapping(mapping_path(cfg))
    queries = build_queries(cfg, assets, mapping)
    annotate_query_blocks(queries, assets)
    save_queries(cfg, queries)
    print(f"queries: {len(queries)} batches "
          f"({sum(q['split']=='test' for q in queries)} test / {sum(q['split']=='calibration' for q in queries)} calibration)")


def cmd_calibrate(args) -> None:
    from .benchmark import calibrate, load_assets
    from .queries import load_queries

    cfg = _cfg(args)
    _, assets = load_assets(cfg)
    queries = load_queries(cfg)
    model, rows = calibrate(cfg, assets, queries)
    m = model.merged if hasattr(model, "merged") else model
    print(f"cost model: a={m.a:.4g} ms/call b={m.b:.4g} ms/pixel "
          f"rmse={m.rmse_ms} samples={m.samples}")


def cmd_benchmark(args) -> None:
    from .benchmark import benchmark

    cfg = _cfg(args)
    methods = args.methods.split(",") if args.methods else None
    p = benchmark(cfg, experiment=args.experiment, split=args.split, methods=methods,
                  repeats=args.repeats, shard=args.shard, shards=args.shards, limit=args.limit)
    print(f"benchmark done -> {p}")


def cmd_validate(args) -> None:
    from .benchmark import benchmark

    cfg = _cfg(args)
    p = benchmark(cfg, experiment="validate", split="calibration",
                  methods=args.methods.split(",") if args.methods else None,
                  repeats=1, limit=args.limit)
    print(f"validate done -> {p}")


def cmd_retrieval(args) -> None:
    from .benchmark import retrieval_benchmark

    cfg = _cfg(args)
    df = retrieval_benchmark(cfg)
    print(df[["b9_ms", "b2_ms", "b3_ms"]].describe().to_string())


def cmd_physical(args) -> None:
    from .benchmark import load_assets
    from .physical import build_and_benchmark

    cfg = _cfg(args)
    assets, _ = load_assets(cfg)
    df = build_and_benchmark(cfg, assets, n_cells=args.cells, repeats=args.repeats)
    print(f"physical tiling: {len(df)} cells; median virtual={df['virtual_ms'].median():.3f}ms "
          f"tile={df['tile_ms'].median():.3f}ms storage_ratio={df['storage_ratio'].median():.2f}")


def cmd_summary(args) -> None:
    from .summarize import summarize

    cfg = _cfg(args)
    summarize(cfg)
    print("summary written to results/summaries and reports/pilot.md")


def cmd_v14_catalog(args) -> None:
    from .v14.catalog import build_catalogs

    summary = build_catalogs(seed=args.seed, force=args.force)
    print(json.dumps(summary, indent=2, ensure_ascii=False)[:4000])


def cmd_v14_queries(args) -> None:
    from .v14.workloads import save_index_queries

    print(f"queries -> {save_index_queries()}")


def cmd_v14_index(args) -> None:
    from .v14.index_runner import run_index_experiment

    p = run_index_experiment(
        mode=args.mode, tiers=[int(t) for t in args.tiers.split(",")],
        suites=args.suites.split(","), reps=args.reps,
        timeout_s=args.timeout, query_limit=args.limit,
        methods=args.methods.split(",") if args.methods else None)
    print(f"index benchmark done -> {p}")


def cmd_v14_index_summary(args) -> None:
    from .v14.index_runner import summarize_index

    a, b = summarize_index()
    print(f"summary -> {a}\n         {b}")


def cmd_v14_cog(args) -> None:
    from .v14.cog import build_cog_dataset

    s = build_cog_dataset(dataset=args.dataset, n_regions=args.regions,
                          workers=args.workers, force=args.force)
    print(json.dumps(s, indent=2, ensure_ascii=False))


def cmd_v14_map(args) -> None:
    from .v14.cog import build_mapping

    print(json.dumps(build_mapping(dataset=args.dataset), indent=2, ensure_ascii=False))


def cmd_v14_access(args) -> None:
    from .v14.access import run_access

    p = run_access(_cfg(args), dataset=args.dataset, exp=args.experiment,
                   reps=args.reps, batches=args.batches,
                   methods=args.methods.split(",") if args.methods else None,
                   timeout_s=args.timeout, max_configs=args.max_configs,
                   only_w=args.w.split(",") if args.w else None,
                   only_cells=[int(x) for x in args.cells_filter.split(",")] if args.cells_filter else None,
                   cell_scale=args.cell_scale)
    print(f"access benchmark done -> {p}")


def cmd_v14_access_summary(args) -> None:
    from .v14.access import summarize_access

    print(f"summary -> {summarize_access(args.experiment)}")


def cmd_serve(args) -> None:
    from .service import serve_http

    serve_http(args.dataset, host=args.host, port=args.port)


def cmd_v14_verify(args) -> None:
    from .v14.verify import run_verification

    print(f"verification -> {run_verification()}")


def cmd_v14_pg(args) -> None:
    from .v14.postgis import run_pg_benchmark

    tiers = tuple(int(t) for t in args.tiers.split(","))
    print(f"postgis -> {run_pg_benchmark(mode=args.mode, tiers=tiers, reps=args.reps, max_queries=args.limit)}")


def cmd_v14_storage(args) -> None:
    from .v14.storage import run_storage

    print(f"storage -> {run_storage(n_cells=args.cells)}")


def cmd_v14_d2(args) -> None:
    from .v14.real import build_d2, build_real_mapping

    s = build_d2(workers=args.workers, force=args.force)
    print(json.dumps(s, indent=2, ensure_ascii=False))
    if args.mapping:
        print(json.dumps(build_real_mapping(), indent=2, ensure_ascii=False))


def cmd_v14_e7(args) -> None:
    from .v14.real import run_e7

    print(f"E7 -> {run_e7(reps=args.reps, cells_per_aoi=args.cells)}")


def cmd_prepare(args) -> None:
    cfg = _cfg(args)
    if not args.skip_mock:
        cmd_mock(args)
    cmd_inventory(args)
    cmd_mapping(args)
    cmd_queries(args)


def cmd_dist_prepare(args) -> None:
    from .distributed import prepare

    cfg = _cfg(args)
    summary = prepare(cfg)
    print(summary)


def cmd_dist_serve(args) -> None:
    from .distributed import serve_worker

    cfg = _cfg(args)
    serve_worker(cfg, port=args.port)


def cmd_dist_health(args) -> None:
    import json
    import urllib.request

    cfg = _cfg(args)
    if args.url:
        urls = [args.url]
    elif cfg["distributed"].get("worker_urls"):
        urls = list(cfg["distributed"]["worker_urls"].values())
    else:
        urls = [cfg["distributed"]["worker_url"]]
    for url in urls:
        with urllib.request.urlopen(url.rstrip("/") + "/health", timeout=10) as resp:
            print(url, json.loads(resp.read().decode()))


def cmd_dist_benchmark(args) -> None:
    from .distributed_report import benchmark_dist

    cfg = _cfg(args)
    methods = args.methods.split(",") if args.methods else None
    p = benchmark_dist(cfg, methods=methods, repeats=args.repeats, limit=args.limit,
                       scenario=args.scenario, require_remote=args.require_remote)
    print(f"distributed benchmark done -> {p}")


def cmd_dist_summary(args) -> None:
    from .distributed_report import summarize_dist

    cfg = _cfg(args)
    df = summarize_dist(cfg)
    print(df.head(12).to_string())


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="dggs_aa")
    ap.add_argument("--config", default="configs/pilot.yaml")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("prepare", parents=[common])
    p.add_argument("--force", action="store_true")
    p.add_argument("--skip-mock", action="store_true")
    p.set_defaults(func=cmd_prepare)

    p = sub.add_parser("mock", parents=[common])
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_mock)

    p = sub.add_parser("inventory", parents=[common])
    p.add_argument("--sha", action="store_true")
    p.set_defaults(func=cmd_inventory)

    p = sub.add_parser("mapping", parents=[common])
    p.add_argument("--resolution", type=int, default=None)
    p.set_defaults(func=cmd_mapping)

    sub.add_parser("queries", parents=[common]).set_defaults(func=cmd_queries)
    sub.add_parser("calibrate", parents=[common]).set_defaults(func=cmd_calibrate)

    p = sub.add_parser("benchmark", parents=[common])
    p.add_argument("--experiment", default="E0")
    p.add_argument("--split", default="test", choices=["test", "calibration", "dev", "all"])
    p.add_argument("--methods", default=None)
    p.add_argument("--repeats", type=int, default=None)
    p.add_argument("--shard", type=int, default=0)
    p.add_argument("--shards", type=int, default=1)
    p.add_argument("--limit", type=int, default=None)
    p.set_defaults(func=cmd_benchmark)

    p = sub.add_parser("validate", parents=[common])
    p.add_argument("--methods", default=None)
    p.add_argument("--limit", type=int, default=2)
    p.set_defaults(func=cmd_validate)

    sub.add_parser("retrieval", parents=[common]).set_defaults(func=cmd_retrieval)

    p = sub.add_parser("physical", parents=[common])
    p.add_argument("--cells", type=int, default=30)
    p.add_argument("--repeats", type=int, default=20)
    p.set_defaults(func=cmd_physical)

    sub.add_parser("summary", parents=[common]).set_defaults(func=cmd_summary)

    sub.add_parser("dist-prepare", parents=[common]).set_defaults(func=cmd_dist_prepare)

    p = sub.add_parser("dist-serve", parents=[common])
    p.add_argument("--port", type=int, default=None)
    p.set_defaults(func=cmd_dist_serve)

    p = sub.add_parser("dist-health", parents=[common])
    p.add_argument("--url", default=None)
    p.set_defaults(func=cmd_dist_health)

    p = sub.add_parser("dist-benchmark", parents=[common])
    p.add_argument("--methods", default=None)
    p.add_argument("--repeats", type=int, default=None)
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--scenario", default=None,
                   choices=["continuous", "clustered", "scattered", "repeated"])
    p.add_argument("--require-remote", action="store_true",
                   help="only queries whose assets span both nodes")
    p.set_defaults(func=cmd_dist_benchmark)

    sub.add_parser("dist-summary", parents=[common]).set_defaults(func=cmd_dist_summary)

    p = sub.add_parser("v14-catalog", parents=[common])
    p.add_argument("--seed", type=int, default=20261202)
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_v14_catalog)

    sub.add_parser("v14-queries", parents=[common]).set_defaults(func=cmd_v14_queries)

    p = sub.add_parser("v14-index", parents=[common])
    p.add_argument("--mode", default="fixed", choices=["fixed", "density", "both"])
    p.add_argument("--tiers", default="1,2,3")
    p.add_argument("--suites", default="E1.2,E1.3")
    p.add_argument("--reps", type=int, default=2)
    p.add_argument("--timeout", type=float, default=120.0)
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--methods", default=None)
    p.set_defaults(func=cmd_v14_index)

    sub.add_parser("v14-index-summary", parents=[common]).set_defaults(func=cmd_v14_index_summary)

    p = sub.add_parser("v14-cog", parents=[common])
    p.add_argument("--dataset", default="D0_M")
    p.add_argument("--regions", type=int, default=None)
    p.add_argument("--workers", type=int, default=16)
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_v14_cog)

    p = sub.add_parser("v14-map", parents=[common])
    p.add_argument("--dataset", default="D0_M")
    p.set_defaults(func=cmd_v14_map)

    p = sub.add_parser("v14-access", parents=[common])
    p.add_argument("--dataset", default="D0_M")
    p.add_argument("--experiment", required=True)
    p.add_argument("--reps", type=int, default=1)
    p.add_argument("--batches", type=int, default=None)
    p.add_argument("--methods", default=None)
    p.add_argument("--timeout", type=float, default=1800.0)
    p.add_argument("--max-configs", type=int, default=None)
    p.add_argument("--w", default=None, help="comma separated W1..W6 filter (E2.5)")
    p.add_argument("--cells-filter", default=None, help="comma separated cells_per_region filter")
    p.add_argument("--cell-scale", type=float, default=None, help="scale cells_per_region (reduced matrix)")
    p.set_defaults(func=cmd_v14_access)

    p = sub.add_parser("v14-access-summary", parents=[common])
    p.add_argument("--experiment", required=True)
    p.set_defaults(func=cmd_v14_access_summary)

    p = sub.add_parser("serve", parents=[common])
    p.add_argument("--dataset", default="data/cog_v14/D0_M")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8080)
    p.set_defaults(func=cmd_serve)

    sub.add_parser("v14-verify", parents=[common]).set_defaults(func=cmd_v14_verify)

    p = sub.add_parser("v14-pg", parents=[common])
    p.add_argument("--mode", default="fixed")
    p.add_argument("--tiers", default="3,5")
    p.add_argument("--reps", type=int, default=2)
    p.add_argument("--limit", type=int, default=None)
    p.set_defaults(func=cmd_v14_pg)

    p = sub.add_parser("v14-storage", parents=[common])
    p.add_argument("--cells", type=int, default=1000)
    p.set_defaults(func=cmd_v14_storage)

    p = sub.add_parser("v14-d2", parents=[common])
    p.add_argument("--workers", type=int, default=8)
    p.add_argument("--mapping", action="store_true")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_v14_d2)

    p = sub.add_parser("v14-e7", parents=[common])
    p.add_argument("--reps", type=int, default=2)
    p.add_argument("--cells", type=int, default=100)
    p.set_defaults(func=cmd_v14_e7)

    args = ap.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
