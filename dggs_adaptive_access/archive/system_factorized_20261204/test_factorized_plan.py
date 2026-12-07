from __future__ import annotations

import math
from unittest.mock import patch

import numpy as np
from fastapi.testclient import TestClient

from helpers import HEIGHT, WIDTH, inside_cells, write_raster
from sandcube.api import create_app


def test_factorized_api_plan_matches_flat_and_drives_worker_reads(cube, tmp_path):
    product = {"productId": "p", "variable": "NDVI", "spec": {"op": "band", "band": 1}}
    client = TestClient(create_app(engine=cube, token=""))
    assert client.post("/v1/products", json=product).status_code == 201
    for year, value in ((2021, .4), (2020, .2), (2022, .8)):
        path = write_raster(tmp_path / f"p{year}.tif", np.full((HEIGHT, WIDTH), value))
        response = client.post("/v1/slices", json={
            "productId": "p", "sliceId": str(year), "uri": str(path), "period": str(year),
        })
        assert response.status_code == 201, response.text

    cells = list(reversed(inside_cells(count=3)))
    assert cells
    query = {"productId": "p", "periods": ["2021", "2020"], "cells": [*cells, cells[0]]}
    flat_response = client.post("/v1/query/plan", json=query)
    assert flat_response.status_code == 200, flat_response.text
    flat = flat_response.json()["data"]
    with patch.object(cube, "_window", wraps=cube._window) as native_window:
        response = client.post("/v1/query/plan", json={**query, "planFormat": "factorized"})
        assert response.status_code == 200, response.text
        assert native_window.call_count == len(cells)
    factorized = response.json()["data"]
    assert factorized["sliceOrder"] == ["2020", "2021"]
    assert factorized["plan"] == flat["plan"]
    assert factorized["missing"] == flat["missing"] == []
    assert len(factorized["groups"]) == 1
    group = factorized["groups"][0]
    records = [
        {"cellId": window["cellId"], "sliceId": row["sliceId"], "band": band, "role": role,
         "window": window["window"], "uri": row["uri"], "layoutId": group["layoutId"],
         "worker": row["worker"]}
        for row in group["slices"] for window in group["windows"] for role, band in row["bands"].items()
    ]
    assert records == flat["records"]

    with patch.object(cube, "_window", wraps=cube._window) as native_window:
        response = client.post("/v1/cells/stats", json=query)
        assert response.status_code == 200, response.text
        assert native_window.call_count == len(cells)
    result = response.json()["data"]
    assert result["plan"]["requests"] == flat["plan"]["requests"] == 2 * len(cells)
    assert {(row["sliceId"], row["cellId"]) for row in result["facts"]} == {
        (year, cell) for year in ("2020", "2021") for cell in cells
    }
    expected_means = {"2020": .2, "2021": .4}
    assert all(math.isclose(row["mean"], expected_means[row["sliceId"]], abs_tol=1e-7)
               for row in result["facts"])
