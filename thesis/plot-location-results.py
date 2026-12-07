"""Reproduce the chapter's location figures from frozen measurements."""

from collections import defaultdict
from io import BytesIO
import json
from math import cos, radians
from pathlib import Path
from statistics import median
import tarfile

import h3
import matplotlib
import pandas as pd
import shapely
from shapely.geometry import Point, Polygon

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import font_manager


THESIS = Path(__file__).resolve().parent
RAW = THESIS.parent / "dggs_adaptive_access/results/v15/raw"
DATASETS = (("D2", "D2"), ("D0_M", "D0-M"), ("D0_L", "D0-L"))
GRIDS = (("h3", "H3"), ("s2", "S2"), ("rhealpix", "rHEALPix"), ("aoi", "AOI"))
COLORS = ("#34536b", "#84a6aa", "#d4e3e1")
HATCHES = ("", "//", "..")
FIGURE_SIZE = (7.4, 2.67)


def spatial_example():
    snapshot = RAW.parents[2] / "archive/location_metadata_20261205.tar.gz"
    with tarfile.open(snapshot) as archive:
        source = archive.extractfile("data/real_v14/D2/layouts.parquet")
        with source:
            layouts = pd.read_parquet(BytesIO(source.read()))
    with (RAW / "cube_reuse_multigrid_20261204T153146Z/raw.jsonl").open(encoding="utf-8") as file:
        cases = json.loads(file.readline())["cases"]
    alternate = [shapely.from_wkb(list(cases[case]["geom"].values()))
                 for case in ("s2_first", "rhealpix_first")]
    cells = [cell for cell in cases["first"]["cells"] if h3.get_resolution(cell) == 8]
    for cell in cells:
        lat, lon = h3.cell_to_latlng(cell)
        anchor = Point(lon, lat)
        matches = [[g for g in shapes if g.covers(anchor)] for shapes in alternate]
        if all(matches):
            rings = [Polygon([(x, y) for y, x in h3.cell_to_boundary(cell)]),
                     matches[0][0], matches[1][0]]
            break
    else:
        raise ValueError("No frozen H3 center is covered by both alternate grids")

    fig, (left, right) = plt.subplots(1, 2, figsize=(7.4, 2.93), gridspec_kw={"width_ratios": [1.24, 1]})
    for i, (crs, rows) in enumerate(layouts.groupby("crs")):
        for j, footprint in enumerate(shapely.from_wkb(rows.footprint_wkb.to_numpy())):
            left.plot(*footprint.exterior.xy, color=COLORS[i], alpha=.52, linewidth=.55,
                      label=crs if not j else None)
    left.plot(lon, lat, "o", color="#a04d38", markersize=3.4, label="格网示例位置")
    left.legend(loc="lower right", fontsize=7.1, framealpha=.92, handlelength=1.5)
    left.set_title("D2 目录布局覆盖", fontsize=9, pad=3)
    left.set_aspect(1 / cos(radians(lat)))
    right.set_title("同一位置的三种离散格网边界", fontsize=9, pad=3)
    for geom, color, line, label in zip(
        rings, ("#34536b", "#39776e", "#a04d38"), ("-", "--", "-."),
        ("H3 r8", "S2 L14", "rHEALPix r9"),
    ):
        right.plot(*geom.exterior.xy, color=color, linestyle=line, linewidth=1.05, label=label)
    right.plot(lon, lat, "o", color="#a04d38", markersize=3.4)
    right.legend(loc="upper left", fontsize=7.1, framealpha=.9, handlelength=1.65)
    right.set_aspect(1 / cos(radians(lat)))
    for axis in (left, right):
        axis.set_xlabel("经度（°）", labelpad=2)
        axis.set_ylabel("纬度（°）", labelpad=2)
        axis.ticklabel_format(style="plain", useOffset=False)
        axis.tick_params(labelsize=7.2, length=2.5)
        axis.locator_params(nbins=4)
    fig.subplots_adjust(left=.095, right=.985, bottom=.16, top=.89, wspace=.44)
    save(fig, "location-spatial-example.pdf")


def load_json(path):
    with path.open(encoding="utf-8") as file:
        return json.load(file)


def layout_comparison():
    measured = RAW / "location_shared_20261205T081031Z"
    values = {}
    for dataset, _ in DATASETS:
        pairs = defaultdict(dict)
        with (measured / f"{dataset}.raw.jsonl").open(encoding="utf-8") as file:
            for line in file:
                row = json.loads(line)
                pairs[row["grid"], row["query"], row["rep"]][row["arm"]] = row
        if len(pairs) != 90 or any(
            len(pair) != 4 or len({row["sha256"] for row in pair.values()}) != 1
            for pair in pairs.values()
        ):
            raise ValueError(f"{dataset}: missing pairs or a location mismatch")
        for grid, _ in GRIDS:
            group = [pair for key, pair in pairs.items() if key[0] == grid]
            asset = [pair["asset_tree"] for pair in group]
            layout = [pair["layout_tree"] for pair in group]
            speedup = median(a["location_ms"] / b["location_ms"] for a, b in zip(asset, layout))
            retained = sum(r["window_calls"] for r in layout) / sum(r["window_calls"] for r in asset)
            values[dataset, grid] = speedup, 100 * (1 - retained)

    fig, axes = plt.subplots(1, 2, figsize=FIGURE_SIZE)
    for panel, ax in enumerate(axes):
        ax.set_xticks(range(len(GRIDS)), [name for _, name in GRIDS])
        ax.set_ylabel(("配对中位加速比", "窗口推导减少比例（%）")[panel])
        if panel == 0:
            ax.axhline(1, color="#555555", linestyle="--", linewidth=0.65, zorder=1)
            ax.set_ylim(0, 10.3)
        else:
            ax.set_ylim(0, 104)
        for index, (dataset, label) in enumerate(DATASETS):
            bars(ax, [values[dataset, grid][panel] for grid, _ in GRIDS], index, 3, label)
        style_axis(ax)
    fig.legend(*axes[0].get_legend_handles_labels(), loc="upper center", ncols=3, frameon=False)
    fig.subplots_adjust(left=.095, right=.985, bottom=.15, top=.84, wspace=.37)
    save(fig, "location-layout-sharing.pdf")


def window_comparison():
    batch = load_json(RAW / "location_catalog_20261205T081152Z/summary.json")["summary"]
    state = load_json(RAW / "location_window_state_20261205T082700Z/summary.json")["summary"]
    lookup = {(row["size"], row["arm"]): row["plan_ms"]
              for row in batch if row["kind"] == "location"}
    misses = {(row["size"], row["mode"]): row["plan_ms_p50"] for row in state}
    sizes = ("small", "wide_space")
    labels = ("8 格 × 2 时相", "64 格 × 12 时相")
    fig, axes = plt.subplots(1, 2, figsize=FIGURE_SIZE)
    panels = [
        ("批量窗口定位", [("逐窗", [lookup[size, "False"] for size in sizes]),
                        ("批量", [lookup[size, "True"] for size in sizes])]),
        ("窗口缺失对照", [(label, [misses[size, mode] for size in sizes])
                        for label, mode in (("全命中", "registered"), ("半缺失", "half_missing"),
                                            ("全缺失", "all_missing"))]),
    ]
    for ax, (title, groups) in zip(axes, panels):
        ax.set_xticks(range(len(sizes)), labels)
        ax.set_title(title, fontsize=9, pad=2)
        ax.set_ylabel("规划用时 P50（ms）")
        for index, (label, values) in enumerate(groups):
            bars(ax, values, index, len(groups), label)
        ax.set_ylim(0, 465)
        ax.legend(loc="upper left", frameon=False, handlelength=1.5, fontsize=8)
        style_axis(ax)
    fig.subplots_adjust(left=.095, right=.985, bottom=.16, top=.89, wspace=.37)
    save(fig, "location-window-behavior.pdf")


def bars(ax, values, index, count, label):
    positions = [position + (index - (count - 1) / 2) * 0.235 for position in range(len(values))]
    ax.bar(positions, values, width=.219, label=label, color=COLORS[index],
           hatch=HATCHES[index], edgecolor="#324550", linewidth=.45, zorder=2)


def style_axis(ax):
    ax.set_axisbelow(True)
    ax.yaxis.grid(color="#d7dddf", linewidth=.45)
    ax.tick_params(length=2.5)


def save(fig, name):
    fig.savefig(THESIS / name, metadata={"CreationDate": None, "ModDate": None})
    plt.close(fig)


if __name__ == "__main__":
    font_manager.findfont("Droid Sans Fallback", fallback_to_default=False)
    plt.rcParams.update({
        "font.family": ["DejaVu Sans", "Droid Sans Fallback"],
        "font.size": 9,
        "pdf.fonttype": 42,
        "axes.spines.top": False,
        "axes.spines.right": False,
    })
    spatial_example()
    layout_comparison()
    window_comparison()
