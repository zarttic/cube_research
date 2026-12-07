"""Reproduce the chapter figure from the frozen formal API measurements."""

import json
from pathlib import Path
from statistics import median

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import font_manager


THESIS = Path(__file__).resolve().parent
RECORDS = (
    THESIS.parent
    / "dggs_adaptive_access/results/v15/raw/cube_formal_facts_repeated_20261204T155459Z.jsonl"
)


def main():
    cases = [
        ("D0_M", "w13", "D0-M\n单节点"),
        ("D0_M", "w13_w14", "D0-M\n双节点"),
        ("D2", "w13", "D2\n单节点"),
        ("D2", "w13_w14", "D2\n双节点"),
    ]
    methods = [
        ("recompute", "全量重算", "#3b5167", ""),
        ("published", "读取已发布结果", "#ced9e2", "//"),
        ("append_only", "仅计算新增时相", "#829bb0", ".."),
    ]
    with RECORDS.open(encoding="utf-8") as file:
        rows = [json.loads(line) for line in file]
    trials = [row for row in rows if row["type"] == "trial"]
    repetitions = next(row["repeats"] for row in rows if row["type"] == "manifest")

    font_manager.findfont("Droid Sans Fallback", fallback_to_default=False)
    plt.rcParams.update({
        "font.family": ["DejaVu Sans", "Droid Sans Fallback"],
        "font.size": 9,
        "pdf.fonttype": 42,
        "axes.spines.top": False,
        "axes.spines.right": False,
    })
    figure, axes = plt.subplots(1, 2, figsize=(7.1, 2.67))
    for ax, metric, ylabel in zip(
        axes, ("wall_ms", "worker_read_calls"), ("请求延迟中位数（ms）", "工作节点读取调用数")
    ):
        for column, (method, label, color, hatch) in enumerate(methods):
            values = []
            for dataset, placement, _ in cases:
                matching = [
                    row for row in trials
                    if (row["dataset"], row["placement"], row["arm"])
                    == (dataset, placement, method)
                ]
                if len(matching) != repetitions or not all(row["correct"] for row in matching):
                    raise ValueError(f"Incomplete or invalid trials: {dataset}, {placement}, {method}")
                values.append(median(row[metric] for row in matching))
            ax.bar(
                [index + (column - 1) * 0.24 for index in range(len(cases))],
                values, width=0.22, label=label, color=color, hatch=hatch,
                edgecolor="#38434d", linewidth=0.55,
            )
        ax.set_xticks(range(len(cases)), [name for _, _, name in cases])
        ax.set_ylabel(ylabel)
        ax.set_ylim(bottom=0)
        ax.set_axisbelow(True)
        ax.yaxis.grid(color="#dddddd", linewidth=0.45)

    handles, labels = axes[0].get_legend_handles_labels()
    figure.legend(handles, labels, loc="upper center", ncols=3, frameon=False, handlelength=1.6)
    figure.subplots_adjust(left=0.115, right=0.995, bottom=0.17, top=0.82, wspace=0.34)
    figure.savefig(THESIS / "formal-access.pdf")


if __name__ == "__main__":
    main()
