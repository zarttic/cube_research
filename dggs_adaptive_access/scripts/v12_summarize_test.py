"""Summarize V1.2 test with paired per-query statistics and bootstrap CIs."""
from __future__ import annotations
import glob
from pathlib import Path
import numpy as np, pandas as pd

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "results/v12/summary"
OUT.mkdir(parents=True, exist_ok=True)


def boot_median(x, n=3000, seed=1):
    x = np.asarray(x, dtype=float)
    if len(x) == 0:
        return (np.nan, np.nan)
    rng = np.random.default_rng(seed)
    vals = [np.median(rng.choice(x, size=len(x), replace=True)) for _ in range(n)]
    return float(np.percentile(vals, 2.5)), float(np.percentile(vals, 97.5))


def main():
    files = glob.glob(str(ROOT / "results/v12/test_final/raw/measurements_*.csv"))
    df = pd.concat([pd.read_csv(f) for f in files], ignore_index=True)
    ok = df[df.correctness_pass == True].copy()
    per = ok.groupby(["query_id", "scenario", "size", "method"])["total_ms"].median().reset_index()
    piv = per.pivot_table(index=["query_id", "scenario", "size"], columns="method", values="total_ms")
    rows = []
    methods = [m for m in ["B3", "B5", "B6", "OursV2", "Ours"] if m in piv.columns]
    for m in methods:
        for (sc, sz), g in piv.groupby(level=[1, 2]):
            x = g[m].dropna()
            rows.append({"method": m, "scenario": sc, "size": int(sz),
                         "queries": len(x), "total_ms_median": float(x.median()),
                         "total_ms_p95": float(x.quantile(.95))})
    summary = pd.DataFrame(rows)
    summary.to_csv(OUT / "test_by_condition.csv", index=False)
    # paired speedups / win rates
    pair_rows = []
    for base in ["B3", "B5", "B6"]:
        if base not in piv:
            continue
        for m in ["OursV2", "Ours"]:
            if m not in piv:
                continue
            sp = (piv[base] / piv[m]).dropna()
            lo, hi = boot_median(sp)
            pair_rows.append({"baseline": base, "method": m, "queries": len(sp),
                              "speedup_median": float(sp.median()),
                              "ci_lo": lo, "ci_hi": hi,
                              "win_rate": float((sp > 1).mean()),
                              "regress_rate": float((sp < 1).mean())})
    pairs = pd.DataFrame(pair_rows)
    pairs.to_csv(OUT / "test_paired.csv", index=False)
    # overall resource medians
    res = ok.groupby("method").agg(
        runs=("total_ms", "size"),
        total_ms_median=("total_ms", "median"),
        plan_ms_median=("plan_ms", "median"),
        read_ms_median=("read_ms", "median"),
        recon_ms_median=("reconstruct_ms", "median"),
        calls_median=("logical_read_calls", "median"),
        blocks_median=("planned_blocks", "median"),
    ).round(2)
    res.to_csv(OUT / "test_resource.csv")
    print("rows", len(df), "correct", len(ok), "queries", df.query_id.nunique())
    print(pairs.to_string(index=False))
    print(res.to_string())
    print("wrote", OUT)


if __name__ == "__main__":
    main()
