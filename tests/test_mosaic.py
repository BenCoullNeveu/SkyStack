import math

import pytest

from skystack import mosaic as M


@pytest.mark.parametrize("name,expected", [
    ("IC 434 Panel 3", ("IC 434 Mosaic", 3)),
    ("Lagoon Mosaic panel 1", ("Lagoon Mosaic", 1)),
    ("Ursa Major Mosaic Panel 4", ("Ursa Major Mosaic", 4)),
    ("Rho Panel 12", ("Rho Mosaic", 12)),
    ("Lagoon Mosaic panel 1 WRONG FRAMING", None),
    ("M 31", None),
    ("Panel 2", None),
])
def test_panel_of(name, expected):
    assert M.panel_of(name) == expected


def test_group_projects_orders_by_panel_number():
    names = ["M 31", "IC 434 Panel 10", "IC 434 Panel 2", "ic 434 panel 1", "Lagoon Mosaic panel 1"]
    assert M.group_projects(names) == {
        "IC 434 Mosaic": ["ic 434 panel 1", "IC 434 Panel 2", "IC 434 Panel 10"],
        "Lagoon Mosaic": ["Lagoon Mosaic panel 1"],
    }


def _header(**extra):
    h = {"NAXIS1": 6000, "NAXIS2": 4000, "XPIXSZ": 3.76, "FOCALLEN": 554.0, "XBINNING": 1,
         "RA": 84.0, "DEC": -1.0, "OBJCTROT": 0.0}
    h.update(extra)
    return h


def test_footprint_from_pointing_size_and_centre():
    f = M.footprint_from_header(_header())
    scale = 3.76 / 554 * 206.265 / 3600
    assert f["width"] == pytest.approx(6000 * scale)
    assert f["height"] == pytest.approx(4000 * scale)
    assert (f["ra"], f["dec"]) == pytest.approx((84.0, -1.0))
    _, placed = M.layout({"a": f})
    xs = sorted(abs(c[0]) for c in placed["a"]["corners"])
    assert xs[0] == pytest.approx(f["width"] / 2, rel=1e-3)


def test_footprint_rotated_90_swaps_extent():
    f = M.footprint_from_header(_header(OBJCTROT=90.0))
    _, placed = M.layout({"a": f})
    east = max(c[0] for c in placed["a"]["corners"])
    north = max(c[1] for c in placed["a"]["corners"])
    assert east == pytest.approx(f["height"] / 2, rel=1e-3)
    assert north == pytest.approx(f["width"] / 2, rel=1e-3)


def test_footprint_from_wcs():
    s = 0.000389
    h = _header(CTYPE1="RA---TAN", CTYPE2="DEC--TAN", CRVAL1=84.0, CRVAL2=-1.0, CRPIX1=3000.5, CRPIX2=2000.5,
                CD1_1=-s, CD1_2=0.0, CD2_1=0.0, CD2_2=s, CUNIT1="deg", CUNIT2="deg")
    f = M.footprint_from_header(h)
    assert (f["ra"], f["dec"]) == pytest.approx((84.0, -1.0), abs=1e-6)
    assert f["width"] == pytest.approx(6000 * s, rel=1e-6)


def test_footprint_sexagesimal_fallback():
    f = M.footprint_from_header(_header(RA=None, DEC=None, OBJCTRA="05 36 00", OBJCTDEC="-01 30 00"))
    assert (f["ra"], f["dec"]) == pytest.approx((84.0, -1.5))


def test_footprint_missing_position():
    assert M.footprint_from_header(_header(RA=None, DEC=None)) is None


def test_layout_places_panels_east_and_west_across_ra_zero():
    a = M.footprint_from_header(_header(RA=359.5, DEC=0.0))
    b = M.footprint_from_header(_header(RA=0.5, DEC=0.0))
    centre, placed = M.layout({"west": a, "east": b, "none": None})
    assert centre[0] == pytest.approx(0.0, abs=1e-9) or centre[0] == pytest.approx(360.0)
    assert placed["east"]["center"][0] == pytest.approx(0.5, rel=1e-3)
    assert placed["west"]["center"][0] == pytest.approx(-0.5, rel=1e-3)
    assert "none" not in placed


def test_tangent_round_trip():
    x, y = M.to_tangent(150.0, 70.0, *M._from_tangent(150.0, 70.0, 1.2, -0.7))
    assert (x, y) == pytest.approx((1.2, -0.7))


def _touch(p):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"")
    return p


def test_panel_frames_and_choice(tmp_path):
    raw = [_touch(tmp_path / "LIGHT" / "s1" / f"LIGHT_L_P 1_{i:04d}.fits") for i in range(5)]
    cal = [_touch(tmp_path / "CAL" / f"LIGHT_{f}_P 1_{i:04d}__01012026_c.xisf") for f in "BH" for i in range(3)]
    _touch(tmp_path / "CAL" / "notes.txt")
    got_cal, got_raw = M.panel_frames(tmp_path / "LIGHT", tmp_path / "CAL")
    assert got_cal == sorted(cal) and got_raw == raw
    # calibrated first, the chosen filter first, the middle frame of it first
    order = M.choose_frame(got_cal, got_raw, "H")
    assert order[0].name == "LIGHT_H_P 1_0001__01012026_c.xisf"
    assert all(f in cal for f in order[:3]) and order[-1] in raw
    # measured: the most stars wins
    scores = {"LIGHT_H_P 1_0002": 900, "LIGHT_H_P 1_0001": 10}
    assert M.choose_frame(got_cal, got_raw, "H", scores)[0].name.startswith("LIGHT_H_P 1_0002")
    # no calibrated frames: raw lights
    assert M.choose_frame([], got_raw, "H")[0] == raw[2]


def test_default_filter():
    assert M.default_filter([["B", "H"], ["B"], ["B", "H"]]) == "B"
    assert M.default_filter([["O", "H"], ["H", "O"]]) == "H"
    assert M.default_filter([]) is None


def test_homography_maps_corners():
    src = [(0, 0), (2, 0.2), (2.1, 1.5), (-0.1, 1.4)]
    dst = [(0, 0), (100, 0), (100, 60), (0, 60)]
    H = M.homography(src, dst)
    for (x, y), (u, v) in zip(src, dst):
        w = H @ [x, y, 1]
        assert (w[0] / w[2], w[1] / w[2]) == pytest.approx((u, v), abs=1e-6)


def test_render_background_places_panel_pixels():
    import numpy as np
    fp = M.footprint_from_header(_header(NAXIS1=600, NAXIS2=400))
    _, placed = M.layout({"a": fp})
    img = np.zeros((40, 60), np.uint8)
    img[:, :30] = 200   # the left half of the frame (low x: east, at position angle 0)
    box = M.extent(placed)
    rgba = M.render_background(placed, {"a": (img, 10)}, {"a": (600, 400)}, box, width_px=200)
    assert rgba.shape[1] == 200 and rgba.shape[2] == 4
    assert rgba[0, 0, 3] == 0                      # the margin is transparent
    mid = rgba.shape[0] // 2
    row = rgba[mid, :, 0][rgba[mid, :, 3] > 0]
    assert row[: len(row) // 3].mean() > 150 and row[-len(row) // 3:].mean() < 50   # east on the left


def test_stretch_lifts_background():
    import numpy as np
    rng = np.random.default_rng(1)
    data = rng.normal(1000, 10, (100, 100)).astype(np.float32)
    data[50, 50] = 60000
    out = M.stretch(data)
    assert out.dtype == np.uint8
    assert 40 < np.median(out) < 90   # background at about a quarter
    assert out[50, 50] == 255


def test_map_png_is_a_png():
    fp = M.footprint_from_header(_header())
    _, placed = M.layout({"a": fp})
    png = M.map_png(placed, M.extent(placed), {"a": ("1", "#3fa66a")}, title="X Mosaic",
                    legend=[("Stacked", "#3fa66a")])
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
