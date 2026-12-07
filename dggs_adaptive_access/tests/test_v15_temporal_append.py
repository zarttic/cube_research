from __future__ import annotations

import pandas as pd
from pyroaring import BitMap
import pytest

from dggs_aa.index_v15.temporal import AssetIndex


def assets(*rows):
    return pd.DataFrame(rows, columns=["asset_id", "layout_id", "year", "variable", "sensor"])


def test_append_shared_layout_and_new_layout_preserves_joint_postings():
    first = assets(("a", "x", 2020, "ndvi", "landsat"), ("b", "y", 2020, "albedo", "landsat"))
    added = assets(("c", "x", 2020, "ndvi", "landsat"), ("d", "z", 2021, "ndvi", "sentinel"),
                   ("e", "y", 2021, "albedo", "landsat"))
    current = AssetIndex(first, ["x", "y"])
    current.append_assets(added, ["z"])
    expected = AssetIndex(pd.concat([first, added]), ["x", "y", "z"])
    assert current.layout_ids == expected.layout_ids
    for years, variables, sensors in (([2020], ["ndvi"], None), ([2021], ["ndvi"], None),
                                     ([2020, 2021], None, ["sentinel"]), (None, None, None)):
        assert current.layout_bitmap(years, variables, sensors) == expected.layout_bitmap(years, variables, sensors)
        for layouts in (BitMap(), BitMap([0, 2]), BitMap(range(3))):
            assert current.asset_ids(current.expand(layouts, years, variables, sensors)) == expected.asset_ids(
                expected.expand(layouts, years, variables, sensors))


def test_invalid_append_leaves_index_available():
    current = AssetIndex(assets(("a", "x", 2020, "ndvi", "landsat")), ["x"])
    with pytest.raises(ValueError, match="not registered"):
        current.append_assets(assets(("b", "y", 2021, "albedo", "landsat")))
    with pytest.raises(ValueError, match="must be unique"):
        current.append_assets(assets(("a", "x", 2021, "albedo", "landsat")))
    assert current.n_layouts == 1
    assert current.asset_ids(current.expand(BitMap([0]), None, None)) == ["a"]
