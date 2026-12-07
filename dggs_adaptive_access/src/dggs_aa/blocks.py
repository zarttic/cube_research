"""Physical block index: window -> TIFF block set, block area accounting.

COG blocks are the physical unit GDAL decompresses.  A 80x80 cell window still
causes a 512x512 block decode, so cost estimation must count *blocks*, not just
requested pixels.  Edge blocks are clipped to the raster extent.
"""
from __future__ import annotations

from typing import Iterable

from .core import Asset, WindowT, win_area

Block = tuple[int, int]  # (block_row, block_col)


def window_blocks(w: WindowT, bw: int, bh: int) -> set[Block]:
    r0, c0, r1, c1 = w
    if r1 <= r0 or c1 <= c0:
        return set()
    br0, br1 = r0 // bh, (r1 - 1) // bh
    bc0, bc1 = c0 // bw, (c1 - 1) // bw
    return {(br, bc) for br in range(br0, br1 + 1) for bc in range(bc0, bc1 + 1)}


def block_window(block: Block, asset: Asset) -> WindowT:
    br, bc = block
    r0 = br * asset.block_height
    c0 = bc * asset.block_width
    r1 = min(r0 + asset.block_height, asset.height)
    c1 = min(c0 + asset.block_width, asset.width)
    return (r0, c0, r1, c1)


def blocks_area(blocks: Iterable[Block], asset: Asset) -> int:
    return sum(win_area(block_window(b, asset)) for b in blocks)


def blocks_of_windows(windows: Iterable[WindowT], asset: Asset) -> set[Block]:
    out: set[Block] = set()
    for w in windows:
        out |= window_blocks(w, asset.block_width, asset.block_height)
    return out


def block_area_of_window(w: WindowT, asset: Asset) -> int:
    return blocks_area(window_blocks(w, asset.block_width, asset.block_height), asset)


def adjacent_blocks(a: Block, b: Block) -> bool:
    return max(abs(a[0] - b[0]), abs(a[1] - b[1])) <= 1


def assembly_offsets(w: WindowT, block: Block, asset: Asset) -> tuple[int, int, int, int]:
    """Return (dst_r0, dst_c0, src_r0, src_c0, h, w) slices for block -> window copy."""
    bw = block_window(block, asset)
    r0, c0 = max(w[0], bw[0]), max(w[1], bw[1])
    r1, c1 = min(w[2], bw[2]), min(w[3], bw[3])
    if r1 <= r0 or c1 <= c0:
        return (0, 0, 0, 0, 0, 0)  # type: ignore[return-value]
    return (r0 - w[0], c0 - w[1], r0 - bw[0], c0 - bw[1], r1 - r0, c1 - c0)
