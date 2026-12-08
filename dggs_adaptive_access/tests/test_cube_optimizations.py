import json

import pytest

from dggs_aa.cube import Cube, expand_plan

from test_cube import _asset, _cells, _write_cog


def test_retrieval_and_factor_plan_preserve_overlaps_and_missing(tmp_path):
    cells, center = _cells()
    assets = [_asset(_write_cog(tmp_path, f"scene{i}"), "NDVI", 2020, f"s{i}")
              for i in range(2)]
    with Cube.create(tmp_path / "test.sqlite", [*cells, center.upper()]) as cube:
        assert cube.counts()["cells"] == len(cells)
        cube.append(assets)
        query = ([center, center.upper()], [2020, 2021], ["NDVI", "Albedo"])
        batch = cube.plan(*query)
        points = cube.plan(*query, lookup="points")
        factored = json.loads(json.dumps(cube.factor_plan(*query)))
        assert batch == points == expand_plan(factored)
        assert len(factored["windows"]) == 1
        assert sum(r["asset_id"] is None for r in batch) == 3


def test_materialized_facts_survive_reopen_and_compute_only_new_assets(tmp_path):
    cells, center = _cells()
    old = _asset(_write_cog(tmp_path, "old"), "NDVI", 2020, "old")
    new = _asset(_write_cog(tmp_path, "new"), "NDVI", 2021, "new")
    db = tmp_path / "test.sqlite"
    query = ([center], [2020, 2021], ["NDVI"])
    with Cube.create(db, cells) as cube:
        cube.append([old])
        first = cube.stats(*query, reuse=True)
        assert first[1]["valid_count"] is None
        assert cube.last_io == {"opens": 1, "reads": 1}
    with Cube.open(db) as cube:
        assert cube.stats(*query, reuse=True) == first
        assert cube.last_io == {"opens": 0, "reads": 0}
        assert cube.append([new])["windows"] == 0
        after = cube.stats(*query, reuse=True)
        assert cube.last_io == {"opens": 1, "reads": 1}
        assert cube.stat_cache_counts() == 2
        assert after[0] == first[0] and after[1]["valid_count"] > 0
        assert after == cube.stats(*query, access="ordered")
        assert cube.last_io == {"opens": 2, "reads": 2}


def test_asset_order_reuses_handles_without_changing_stats(tmp_path):
    cells, _ = _cells()
    assets = [_asset(_write_cog(tmp_path, f"scene{i}"), "NDVI", 2020, f"s{i}")
              for i in range(9)]
    with Cube.create(tmp_path / "test.sqlite", cells) as cube:
        cube.append(assets)
        ordered = cube.stats(cells, [2020], ["NDVI"], access="ordered")
        ordered_io = cube.last_io
        assert ordered == cube.stats(cells, [2020], ["NDVI"], access="asset")
        assert ordered_io["reads"] == cube.last_io["reads"]
        assert ordered_io["opens"] > cube.last_io["opens"] == len(assets)


def test_unsupported_geometries_do_not_leave_database(tmp_path):
    import h3

    cell = h3.latlng_to_cell(0, 179.99999, 8)
    db = tmp_path / "unsupported.sqlite"
    with pytest.raises(ValueError, match="antimeridian"):
        Cube.create(db, [cell])
    assert not db.exists()
