"""Create mutually exclusive calibration/dev/test manifests for V1.2."""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import yaml

from dggs_aa.core import load_config, load_assets_csv, sha256_json
from dggs_aa.grid import load_mapping
from dggs_aa.queries import annotate_query_blocks, build_queries, save_queries


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    cfg = load_config(root / "configs/pilot.yaml")
    assets = load_assets_csv(root / "data/inventory/assets.csv")
    mapping = load_mapping(root / "data/grid/mapping_r8.csv")
    specs = {
        "calibration": (1201, 2),
        "dev": (2202, 3),
        "test": (3203, 10),
    }
    meta = {}
    for split, (seed, batches) in specs.items():
        qs = build_queries(cfg, assets, mapping, seed=seed, split_name=split,
                           batches=batches, query_prefix=f"{split}_")
        annotate_query_blocks(qs, assets)
        qcfg = copy.deepcopy(cfg)
        qcfg.pop("_root", None); qcfg.pop("_config_path", None)
        qcfg["data"]["queries_dir"] = f"manifests/v12/{split}"
        qcfg["output"]["root"] = f"results/v12/{split}"
        qcfg["execution"]["methods"] = ["B3", "B5", "B6", "Ours", "OursV2"]
        qcfg["execution"]["repeats"] = 3
        with open(root / f"configs/v12/{split}.yaml", "w", encoding="utf-8") as fh:
            yaml.safe_dump(qcfg, fh, allow_unicode=True, sort_keys=False)
        save_queries(load_config(root / f"configs/v12/{split}.yaml"), qs)
        meta[split] = {
            "seed": seed,
            "batches_per_scenario_size": batches,
            "queries": len(qs),
            "sha256": sha256_json(qs),
        }
        print(split, len(qs), meta[split]["sha256"])
    (root / "manifests/v12/meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
