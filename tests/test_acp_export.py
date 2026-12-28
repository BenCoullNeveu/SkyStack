"""Coverage images for Astro Coverage Planner: crop, header, compressed file, status, removal."""
import numpy as np
from pathlib import Path
import pytest
from astropy.io import fits
from astropy.wcs import WCS

from skystack import acp_export as A
from skystack import jobs
from skystack import pipeline as P
from skystack.platesolve import SolvedFrame
from tests.test_pipeline import TARGET, tree  # noqa: F401  (fixture)


def test_crop_box_finds_the_data():
    data = np.zeros((300, 400), dtype=np.float32)
    data[40:260, 30:370] = 1.0
    data[40:60, 30:60] = 0.0                  # a ragged corner, like a rotated frame's
    y0, y1, x0, x1 = A.crop_box(data, tolerance=0.0, margin=2)
    assert data[y0:y1, x0:x1].min() > 0       # nothing empty left
    assert (y1 - y0) * (x1 - x0) > 0.8 * 220 * 340
    assert A.crop_box(np.zeros((50, 60)), margin=0) == (0, 50, 0, 60)


def test_crop_box_with_a_constant_fill():
    """PixInsight 1.9.x can fill the empty canvas with a small constant instead of 0."""
    rng = np.random.default_rng(1)
    data = np.full((300, 400), np.float32(0.00018639406))
    data[40:260, 30:370] = rng.normal(0.001, 0.0001, (220, 340)).astype(np.float32)
    assert A.border_fill(data) == np.float32(0.00018639406)
    y0, y1, x0, x1 = A.crop_box(data, tolerance=0.0, margin=0)
    assert (y0, y1, x0, x1) == (40, 260, 30, 370)
    rgb = np.stack([data, data * 2, data * 3])       # colour, channels first: a fill per channel
    assert A.crop_box(rgb, tolerance=0.0, margin=0) == (40, 260, 30, 370)


def test_border_fill_leaves_real_data_alone():
    rng = np.random.default_rng(2)
    noisy = rng.normal(0.001, 0.0001, (200, 300)).astype(np.float32)
    assert A.border_fill(noisy) is None
    saturated = noisy.copy()
    saturated[0] = 1.0                                # a clipped edge: brighter than the median
    assert A.border_fill(saturated) is None


def test_export_names_and_settings():
    assert A.export_name("Ha", 300.0) == "masterLight_Ha_300s.fits"
    assert A.settings({})["autocrop"] is True


@pytest.fixture
def stacked(tree, tmp_path, monkeypatch):
    """Two masters (L, Ha) with empty union borders, and a fake ASTAP."""
    config, paths, *_ = tree
    paths.master_dir.mkdir(parents=True)
    for filt, val in (("L", 0.2), ("Ha", 0.1)):
        data = np.zeros((120, 160), dtype=np.float32)
        data[10:110, 12:150] = val + np.random.default_rng(0).normal(0, 0.01, (100, 138)).astype(np.float32)
        hdr = fits.Header({"FILTER": filt, "EXPTIME": 300.0, "OBJECT": TARGET, "FOCALLEN": 555.0, "XPIXSZ": 3.76,
                           "INSTRUME": "ZWO ASI2600MM Pro", "GAIN": 100, "DATE-OBS": "2026-10-20T22:00:00"})
        fits.PrimaryHDU(data, hdr).writeto(paths.master_dir / f"masterLight_BIN-1_EXPOSURE-300.00s_FILTER-{filt}.fits")

    def fake_solve(image, *a, **k):
        w = WCS(naxis=2)
        w.wcs.ctype = ["RA---TAN", "DEC--TAN"]
        w.wcs.crval = [10.68, 41.27]
        w.wcs.crpix = [70, 50]
        w.wcs.cd = [[-1.4 / 3600, 0], [0, 1.4 / 3600]]
        data = fits.getdata(image)
        return SolvedFrame(path=image, wcs=w, width=data.shape[1], height=data.shape[0])

    import skystack.platesolve as ps
    monkeypatch.setattr(ps, "solve_frame", fake_solve)
    config = {**config, "acp_export": {"dir": str(tmp_path / "ACP IMAGES")}}
    return config, paths


def test_push_status_and_remove(stacked):
    config, paths = stacked
    assert [r["state"] for r in A.status(config, TARGET)] == ["not pushed", "not pushed"]
    info = A.stage_acp_export(config, TARGET)
    assert len(info["written"]) == 2 and not info["failed"]
    f = A.target_dir(config, TARGET) / "masterLight_L_300s.fits"
    with fits.open(f) as hdul:
        hdu = next(h for h in hdul if h.header.get("NAXIS", 0) >= 2)    # what ACP's scanner picks
        h, data = hdu.header, hdu.data
    assert isinstance(hdul[1], fits.CompImageHDU)
    assert (h["IMAGETYP"], h["FILTER"], h["EXPTIME"], h["OBJECT"]) == ("Master Light", "L", 300.0, TARGET)
    assert h["NAXIS1"] < 160 and h["NAXIS2"] < 120 and data.shape == (h["NAXIS2"], h["NAXIS1"])  # cropped
    assert h["CRVAL1"] == pytest.approx(10.68) and h["PLTSOLVD"] and "INSTRUME" in h and "FOCALLEN" in h
    assert not data.any() and h["SKYPIX"] == "blank"                   # blank pixels, real size
    assert f.stat().st_size < 50_000
    assert [r["state"] for r in A.status(config, TARGET)] == ["current", "current"]

    A.stage_acp_export(config, TARGET, filters=["Ha"])                 # replace one
    assert [r["state"] for r in A.status(config, TARGET)] == ["current", "current"]

    assert A.remove(config, TARGET, ["masterLight_Ha_300s.fits"]) == ["masterLight_Ha_300s.fits"]
    assert [e["name"] for e in A.exported(config, TARGET)] == ["masterLight_L_300s.fits"]
    A.remove(config, TARGET)
    assert not A.target_dir(config, TARGET).exists()                  # empty folder removed too


def test_unsolvable_master_writes_nothing(stacked, monkeypatch):
    config, paths = stacked
    import skystack.platesolve as ps
    monkeypatch.setattr(ps, "solve_frame", lambda *a, **k: None)
    with pytest.raises(RuntimeError, match="No coverage image"):
        A.stage_acp_export(config, TARGET)
    assert A.exported(config, TARGET) == []
    assert len(P.load_state(paths)["acp_export"]["failed"]) == 2


def test_acp_argv():
    assert jobs.pipeline_argv("acp-export", "M 31", ["2025-01-01"], acp_filters=["Ha", "L"]) == [
        "acp-export", "-t", "M 31", "--filter", "Ha", "--filter", "L"]
    assert "--no-acp" in jobs.pipeline_argv("stack", "M 31", acp=False)
    assert "--acp" in jobs.pipeline_argv("finish", "M 31", decisions=["d.json"], acp=True)
    assert not any("acp" in x for x in jobs.pipeline_argv("stack", "M 31"))


def test_push_after_stack_is_on_by_default():
    assert A.settings({})["after_stack"] is True
    assert A.settings({"acp_export": {"after_stack": False}})["after_stack"] is False


def _star_field(shape=(400, 600), shift=(0, 0), seed=0, val=0.05):
    rng = np.random.default_rng(1)          # the same stars in every filter
    data = np.full(shape, val, dtype=np.float32)
    ys, xs = rng.integers(20, shape[0] - 20, 300), rng.integers(20, shape[1] - 20, 300)
    yy, xx = np.mgrid[-3:4, -3:4]
    star = np.exp(-(yy ** 2 + xx ** 2) / 2.0).astype(np.float32)
    for y, x, a in zip(ys + shift[0], xs + shift[1], rng.uniform(0.05, 0.5, 300)):
        if 3 <= y < shape[0] - 3 and 3 <= x < shape[1] - 3:
            data[y - 3:y + 4, x - 3:x + 4] += a * star
    data += np.random.default_rng(seed).normal(0, 0.002, shape).astype(np.float32)
    data[:15, :] = 0                         # a union border, different per filter
    data[:, : 10 + seed * 5] = 0
    return data


@pytest.mark.parametrize("shift, borrowed", [((0, 0), True), ((40, 60), False)])
def test_unsolvable_master_borrows_a_sibling_solve(tree, tmp_path, monkeypatch, shift, borrowed):
    config, paths, *_ = tree
    paths.master_dir.mkdir(parents=True)
    for filt, sh, seed in (("Ha", shift, 1), ("L", (0, 0), 2)):
        hdr = fits.Header({"FILTER": filt, "EXPTIME": 300.0, "OBJECT": TARGET})
        fits.PrimaryHDU(_star_field(shift=sh, seed=seed), hdr).writeto(
            paths.master_dir / f"masterLight_BIN-1_EXPOSURE-300.00s_FILTER-{filt}.fits")
    calls = []

    def fake_solve(image, *a, **k):          # Ha never solves (calls 1 and 3); L (call 2) does
        calls.append(image)
        if len(calls) != 2:
            return None
        w = WCS(naxis=2)
        w.wcs.ctype = ["RA---TAN", "DEC--TAN"]
        w.wcs.crval, w.wcs.crpix, w.wcs.cd = [67.35, 54.75], [300.0, 200.0], [[-1.4 / 3600, 0], [0, 1.4 / 3600]]
        d = fits.getdata(image)
        return SolvedFrame(path=image, wcs=w, width=d.shape[1], height=d.shape[0])

    import skystack.platesolve as ps
    monkeypatch.setattr(ps, "solve_frame", fake_solve)
    config = {**config, "acp_export": {"dir": str(tmp_path / "ACP")}}
    if not borrowed:
        info = A.stage_acp_export(config, TARGET)
        assert [Path(w["file"]).name for w in info["written"]] == ["masterLight_L_300s.fits"]
        assert "lines up" in info["failed"][0]["error"]
        return
    info = A.stage_acp_export(config, TARGET)
    by = {Path(w["file"]).name: w for w in info["written"]}
    assert by["masterLight_Ha_300s.fits"]["solve"].startswith("from masterLight_L_300s.fits")
    with fits.open(by["masterLight_Ha_300s.fits"]["file"]) as a, fits.open(by["masterLight_L_300s.fits"]["file"]) as b:
        ha, l_ = a[1].header, b[1].header
    cha, cl = [int(v) for v in ha["SKYCROP"].split(",")], [int(v) for v in l_["SKYCROP"].split(",")]
    # the same sky at the same master pixel: CRPIX differ by exactly the crop difference
    assert ha["CRPIX1"] - l_["CRPIX1"] == pytest.approx(cl[0] - cha[0])
    assert ha["CRPIX2"] - l_["CRPIX2"] == pytest.approx(cl[1] - cha[1])
    assert ha["CRVAL1"] == l_["CRVAL1"]

    # pushing Ha alone later also borrows, from the L file already pushed
    monkeypatch.setattr(ps, "solve_frame", lambda *a, **k: None)
    info = A.stage_acp_export(config, TARGET, filters=["Ha"])
    assert info["written"][0]["solve"].startswith("from masterLight_L_300s.fits")
