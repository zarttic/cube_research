import pandas as pd
import pytest
from pyroaring import BitMap
from shapely.geometry import Polygon, box

from dggs_aa.index_v15.adapters import make_adapter
from dggs_aa.index_v15.flat import FlatIndex
from dggs_aa.index_v15.layout_query import (
    CellRanges, LayoutFootprints, LayoutRangeIndex, conservative_cover, group_plan,
)
from dggs_aa.index_v15.temporal import AssetIndex


@pytest.mark.parametrize("grid,level", [("s2", 6), ("h3", 4)])
def test_ranges_preserve_logical_cover_with_mixed_levels(grid, level):
    adapter = make_adapter(grid)
    a = adapter.cell_for_point(179.995, 0.005, level - 2)
    b = adapter.cell_for_point(-15, 30, level - 1)
    a_leaves = adapter.descendants(a, level)
    b_leaves = adapter.descendants(b, level)
    deeper = adapter.children(b_leaves[0])[0]
    covers = {0: [a], 1: a_leaves[1:3] + b_leaves[:2], 2: [b]}
    if grid == "h3":
        import h3
        pentagon = h3.get_pentagons(level - 1)[0]
        covers[3] = adapter.children(pentagon)[1:3]
    else:
        covers[3] = [adapter.cell_for_point(45, 0, level)]

    candidate = LayoutRangeIndex(CellRanges(adapter, level), covers, 4)
    baseline = FlatIndex(adapter, level, 4)
    baseline.build_from_covers(covers)
    for cells in ([], [a, a_leaves[-1], deeper], [b, a_leaves[2]], covers[3], [deeper] * 3):
        for allowed in (BitMap(), BitMap(range(4)), BitMap([1]), BitMap([2, 3])):
            assert candidate.query_union(cells, allowed) == baseline.query_union(cells, allowed)
            assert candidate.query_pairs(cells, allowed) == baseline.query_pairs(cells, allowed)


def test_group_plan_only_includes_actual_joint_matches():
    assets = pd.DataFrame([
        ("a", "L0", 2020, "ndvi"),
        ("b", "L0", 2021, "albedo"),
        ("c", "L1", 2021, "ndvi"),
        ("d", "L1", 2021, "ndvi"),
    ], columns=["asset_id", "layout_id", "year", "variable"])
    index = AssetIndex(assets, ["L0", "L1"])
    groups = group_plan({"g0": BitMap([0, 1]), "g1": BitMap([1])}, index, [2021], ["ndvi"])
    assert [(g.layout, g.cells, g.asset_rows) for g in groups] == [(1, ("g0", "g1"), (2, 3))]


def test_arbitrary_aoi_excludes_holes_and_applies_layout_filter():
    tree = LayoutFootprints([box(1, 1, 2, 2), box(3, 3, 4, 4), box(0, 0, .5, .5)])
    aoi = box(0, 0, 5, 5).difference(box(.75, .75, 2.25, 2.25))
    assert tree.query(aoi, BitMap([0, 1])) == BitMap([1])


def test_s2_candidate_contains_planar_footprint_edge():
    adapter = make_adapter("s2")
    cell = "3876433998704017408"
    footprint = Polygon([
        (117.28141884334447, 33.16105732957157), (117.94027180968652, 33.157825612832),
        (117.9344383350795, 32.6036774078043), (117.2796726296004, 32.606841661031496),
    ])
    assert footprint.intersects(adapter.cell_polygon(cell))
    assert cell in conservative_cover(adapter, footprint, 14)
