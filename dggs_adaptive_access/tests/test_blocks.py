from dggs_aa.blocks import block_window, blocks_area, blocks_of_windows, window_blocks


def _asset(bw=256, bh=256, w=1000, h=1000):
    class A:
        block_width = bw
        block_height = bh
        width = w
        height = h
        asset_id = "a"
    return A()


def test_window_blocks_interior():
    a = _asset()
    b = window_blocks((250, 250, 300, 300), a.block_width, a.block_height)
    assert b == {(0, 0), (0, 1), (1, 0), (1, 1)}
    assert blocks_area(b, a) == 4 * 256 * 256


def test_window_blocks_full_and_edge():
    a = _asset()
    b = window_blocks((0, 0, 1000, 1000), 256, 256)
    assert len(b) == 16
    assert blocks_area(b, a) == 1000 * 1000
    assert block_window((3, 3), a) == (768, 768, 1000, 1000)


def test_empty_window():
    a = _asset()
    assert window_blocks((10, 10, 10, 20), 256, 256) == set()
    assert blocks_area(set(), a) == 0


def test_blocks_of_windows_union():
    a = _asset()
    assert blocks_of_windows([(0, 0, 10, 10), (0, 0, 10, 10)], a) == {(0, 0)}
    assert len(blocks_of_windows([(0, 0, 10, 10), (300, 300, 310, 310)], a)) == 2
