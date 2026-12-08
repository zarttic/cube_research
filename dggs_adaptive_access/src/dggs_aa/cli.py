"""Command line interface: python -m dggs_aa.cli <command> --config configs/pilot.yaml"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from .core import ensure_dir, load_config, read_json, save_assets_csv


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


def cmd_prepare(args) -> None:
    if not args.skip_mock:
        cmd_mock(args)
    cmd_inventory(args)
    cmd_mapping(args)
    cmd_queries(args)


def cmd_cube(args) -> None:
    from .cube import Cube, assets_from_manifest

    if args.command in {"cube-build", "cube-append"}:
        assets = list(assets_from_manifest(args.manifest))
        if args.command == "cube-build":
            cells = read_json(args.manifest)["cells"]
            with Cube.create(args.db, cells, mode=args.mode) as cube:
                result = cube.append(assets)
        else:
            with Cube.open(args.db) as cube:
                result = cube.append(assets)
    else:
        query = (args.cells, args.years, args.variables)
        with Cube.open(args.db) as cube:
            if args.output == "stats":
                result = cube.stats(*query, reuse=args.reuse)
            elif args.output == "factored":
                result = cube.factor_plan(*query)
            else:
                result = cube.plan(*query, lookup=args.lookup)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))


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

    for command in ("cube-build", "cube-append", "cube-query"):
        p = sub.add_parser(command)
        p.add_argument("--db", type=Path, required=True)
        p.set_defaults(func=cmd_cube)
        if command == "cube-query":
            p.add_argument("--cells", nargs="+", required=True)
            p.add_argument("--years", nargs="+", type=int, required=True)
            p.add_argument("--variables", nargs="+", required=True)
            p.add_argument("--output", choices=("expanded", "factored", "stats"), default="expanded")
            p.add_argument("--lookup", choices=("batch", "points"), default="batch")
            p.add_argument("--reuse", action="store_true", help="reuse or persist immutable statistics (stats only)")
        else:
            p.add_argument("--manifest", type=Path, required=True)
            if command == "cube-build":
                p.add_argument("--mode", choices=("flat", "shared"), default="shared")

    args = ap.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
