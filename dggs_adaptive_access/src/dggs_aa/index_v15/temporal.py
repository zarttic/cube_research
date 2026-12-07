"""Exact time / variable / sensor filtering and layout projection."""
from __future__ import annotations

from collections.abc import Iterable

import numpy as np
import pandas as pd
from pyroaring import BitMap as Bitmap


def normalize_assets(assets: pd.DataFrame) -> pd.DataFrame:
    df = assets.copy()
    if "layout_id" not in df.columns:
        if "scene" in df.columns:
            df["layout_id"] = df["scene"].astype(str)
        else:
            raise ValueError("assets need layout_id or scene")
    if "sensor" not in df.columns:
        df["sensor"] = "unknown"
    df["year"] = df["year"].astype(int)
    df["variable"] = df["variable"].astype(str)
    df["sensor"] = df["sensor"].astype(str)
    df["asset_id"] = df["asset_id"].astype(str)
    return df


class AssetIndex:
    """Exact joint predicate filter (time x variable x sensor)."""

    def __init__(self, assets: pd.DataFrame, layout_ids: list[str]):
        self.df = normalize_assets(assets)
        self.layout_ids = list(layout_ids)
        self.layout_pos = {lid: i for i, lid in enumerate(self.layout_ids)}
        self.layout_idx = np.asarray(
            [self.layout_pos[x] for x in self.df["layout_id"]], dtype=np.int32)
        self.years = self.df["year"].to_numpy(dtype=np.int32)
        self.vars = self.df["variable"].to_numpy()
        self.sensors = self.df["sensor"].to_numpy()
        self.n_layouts = len(self.layout_ids)
        # exact (year, variable) -> layout bitmap and (layout, year, variable)
        # -> asset rows.  This avoids the independent time x variable bug and
        # makes L_F construction a small union of precomputed bitmaps.
        self.year_var_layout: dict[tuple[int, str], Bitmap] = {}
        self.by_lvy: dict[tuple[int, int, str], list[int]] = {}
        self._add_postings(self.df, self.layout_idx)

    def _add_postings(self, frame: pd.DataFrame, layout_idx: np.ndarray, offset: int = 0) -> None:
        for (year, var), idx in frame.groupby(["year", "variable"]).indices.items():
            key = (int(year), str(var))
            rows = np.asarray(idx, dtype=np.int64)
            by_layout = frame.iloc[rows].groupby("layout_id").indices
            self.year_var_layout.setdefault(key, Bitmap()).update(np.unique(layout_idx[rows]).tolist())
            for lid, sub in by_layout.items():
                posting = (self.layout_pos[str(lid)], *key)
                positions = rows[np.asarray(sub, dtype=np.int64)] + offset
                self.by_lvy.setdefault(posting, []).extend(positions.tolist())

    def append_assets(self, assets: pd.DataFrame, new_layout_ids: Iterable[str] = ()) -> None:
        """Append asset versions and update temporal postings without rebuilding covers.

        Layout IDs are supplied in the same order as in the caller's spatial index.
        Existing asset rows retain their positions. New layouts need their own
        spatial postings before they can be returned by a spatial query.
        """
        additions = normalize_assets(assets)
        new_layouts = list(new_layout_ids)
        if len(set(new_layouts)) != len(new_layouts) or any(lid in self.layout_pos for lid in new_layouts):
            raise ValueError("New layouts must have distinct, unused IDs")
        if additions["asset_id"].duplicated().any() or additions["asset_id"].isin(self.df["asset_id"]).any():
            raise ValueError("Appended asset IDs must be unique")
        layout_pos = {**self.layout_pos, **{lid: self.n_layouts + i for i, lid in enumerate(new_layouts)}}
        positions = additions["layout_id"].map(layout_pos)
        if positions.isna().any():
            raise ValueError("Assets refer to layouts not registered with the index")
        rows = positions.to_numpy(dtype=np.int32)
        offset = len(self.df)
        self.df = pd.concat([self.df, additions], ignore_index=True)
        self.layout_idx = np.concatenate([self.layout_idx, rows])
        self.years = self.df["year"].to_numpy(dtype=np.int32)
        self.vars = self.df["variable"].to_numpy()
        self.sensors = self.df["sensor"].to_numpy()
        self.layout_ids.extend(new_layouts)
        self.layout_pos = layout_pos
        self.n_layouts = len(self.layout_ids)
        self._add_postings(additions, rows, offset)

    # ------------------------------------------------------------------ #
    def filter_mask(self, years=None, variables=None, sensors=None) -> np.ndarray:
        mask = np.ones(len(self.df), dtype=bool)
        if years is not None:
            mask &= np.isin(self.years, np.asarray(sorted(set(int(y) for y in years)),
                                                   dtype=np.int32))
        if variables is not None:
            mask &= np.isin(self.vars, np.asarray(sorted(set(str(v) for v in variables)),
                                                  dtype=object))
        if sensors is not None:
            mask &= np.isin(self.sensors, np.asarray(sorted(set(str(s) for s in sensors)),
                                                     dtype=object))
        return mask

    def matching_assets(self, years=None, variables=None, sensors=None) -> np.ndarray:
        return np.flatnonzero(self.filter_mask(years, variables, sensors))

    def layout_bitmap(self, years=None, variables=None, sensors=None) -> Bitmap:
        if sensors is None and years is not None and variables is not None:
            out = Bitmap()
            yrs = sorted(set(int(y) for y in years))
            vrs = sorted(set(str(v) for v in variables))
            for y in yrs:
                for v in vrs:
                    b = self.year_var_layout.get((y, v))
                    if b is not None:
                        out |= b
            return out
        mask = self.filter_mask(years, variables, sensors)
        if not mask.any():
            return Bitmap()
        return Bitmap(np.unique(self.layout_idx[mask]).tolist())

    def bitmap_to_layout_indices(self, bm: Bitmap) -> np.ndarray:
        return np.fromiter(bm, dtype=np.int32, count=len(bm))

    def expand(self, layout_bm: Bitmap, years=None, variables=None,
               sensors=None) -> np.ndarray:
        """Exact asset rows: layout in bitmap AND joint predicate."""
        if sensors is None and years is not None and variables is not None:
            yrs = sorted(set(int(y) for y in years))
            vrs = sorted(set(str(v) for v in variables))
            parts: list[np.ndarray] = []
            for li in layout_bm:
                for y in yrs:
                    for v in vrs:
                        rows = self.by_lvy.get((int(li), y, v))
                        if rows:
                            parts.append(np.asarray(rows, dtype=np.int64))
            if not parts:
                return np.empty(0, dtype=np.int64)
            return np.unique(np.concatenate(parts))
        mask = self.filter_mask(years, variables, sensors)
        if not mask.any() or len(layout_bm) == 0:
            return np.empty(0, dtype=np.int64)
        ok_layout = np.zeros(self.n_layouts, dtype=bool)
        ok_layout[self.bitmap_to_layout_indices(layout_bm)] = True
        return np.flatnonzero(mask & ok_layout[self.layout_idx])

    def asset_ids(self, rows: np.ndarray) -> list[str]:
        return self.df["asset_id"].to_numpy()[rows].tolist()

    # ------------------------------------------------------------------ #
    def selectivity(self, years=None, variables=None) -> dict:
        mask = self.filter_mask(years, variables)
        n = int(mask.sum())
        lay = int(len(np.unique(self.layout_idx[mask]))) if n else 0
        return {"assets": n, "layouts": lay,
                "asset_fraction": float(n / max(1, len(self.df))),
                "layout_fraction": float(lay / max(1, self.n_layouts))}
