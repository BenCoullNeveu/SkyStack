"""Clean names for what goes to a client."""
from pathlib import Path

import numpy as np
from astropy.io import fits

from skystack import client_names as N
from skystack.client_export import calibration_entries, light_entries


def _fits(path, **header):
    path.parent.mkdir(parents=True, exist_ok=True)
    hdu = fits.PrimaryHDU(np.zeros((4, 4), dtype=np.float32))
    for k, v in header.items():
        hdu.header[k] = v
    hdu.writeto(path)
    return path


def test_masters_are_named_by_target_filter_and_exposure():
    assert N.master_stem("masterLight_BIN-1_EXPOSURE-600.00s_FILTER-H", "Soul Nebula") == "Soul Nebula_H_600s"
    assert N.master_stem("masterLight_BIN-1_EXPOSURE-600.00s_FILTER-H_bxtc", "Soul Nebula")         == "Soul Nebula_H_600s_BXT"
    assert N.master_stem("masterLight_BIN-2_EXPOSURE-0.50s_FILTER-L_drizzle2x", "M31") == "M31_L_0.5s_bin2_drizzle2x"
    assert N.master_stem("masterLight_BIN-1_6248x4176_EXPOSURE-300.00s_FILTER-B_mono", "M31") == "M31_B_300s"
    assert N.master_stem("something_else", "M31") == "something_else"


def test_lights_go_by_filter_then_exposure_then_night(tmp_path):
    night = {"DATE-OBS": "2026-12-08T03:00:00"}   # 07 Dec's night
    raw15 = _fits(tmp_path / "LIGHT" / "2026-12-07_ID$$X$$" / "LIGHT" / "L" / "15.00s_x" / "LIGHT_L_15s_0001.fits",
                  FILTER="L", EXPTIME=15.0, **night)
    raw180 = _fits(tmp_path / "LIGHT" / "2026-12-07_ID$$X$$" / "LIGHT" / "L" / "180.00s_x" / "LIGHT_L_180s_0001.fits",
                   FILTER="L", EXPTIME=180.0, **night)
    cal = _fits(tmp_path / "CAL" / "LIGHT_L_180s_0002__07122026_c.xisf.fits", FILTER="L", EXPTIME=180.0, **night)
    cal = cal.rename(cal.with_name("LIGHT_L_180s_0002__07122026_c.fits"))
    rej = _fits(tmp_path / "LIGHT" / "s" / "LIGHT_L_180s_0003.fits", FILTER="L", EXPTIME=180.0, **night)
    odd = tmp_path / "LIGHT" / "s" / "broken.fits"
    odd.write_bytes(b"not a fits file")
    got = {src.name: rel.as_posix() for src, rel in light_entries(
        [raw15, raw180, odd], [cal], [rej], (), tmp_path / "LIGHT", tmp_path / "CAL")}
    assert got == {"LIGHT_L_15s_0001.fits": "raw_lights/L/15s/2026-12-07/LIGHT_L_15s_0001.fits",
                   "LIGHT_L_180s_0001.fits": "raw_lights/L/180s/2026-12-07/LIGHT_L_180s_0001.fits",
                   "broken.fits": "raw_lights/s/broken.fits",                     # unreadable: as it was
                   "LIGHT_L_180s_0002__07122026_c.fits": "calibrated_lights/L/180s/2026-12-07/LIGHT_L_180s_0002.fits",
                   "LIGHT_L_180s_0003.fits": "rejected/raw_lights/L/180s/2026-12-07/LIGHT_L_180s_0003.fits"}


def test_two_sessions_in_one_night_with_the_same_frame_numbers_dont_overwrite(tmp_path):
    h = dict(FILTER="L", EXPTIME=180.0, **{"DATE-OBS": "2026-12-08T03:00:00"})
    a = _fits(tmp_path / "s1" / "LIGHT_0001.fits", **h)
    b = _fits(tmp_path / "s2" / "LIGHT_0001.fits", **h)
    rels = sorted(rel.as_posix() for _, rel in light_entries([a, b], raw_root=tmp_path))
    assert rels == ["raw_lights/L/180s/2026-12-07/LIGHT_0001.fits", "raw_lights/L/180s/2026-12-07/LIGHT_0001_2.fits"]


def test_calibration_masters_sit_with_their_frames(tmp_path):
    flat = _fits(tmp_path / "masterFlat_H_3s_100gain_130degrees__20112026.xisf")
    dark = _fits(tmp_path / "masterDark_600s_0C_100gain__20092026.xisf")
    odd = _fits(tmp_path / "masterFlat_L.xisf")
    frames = [_fits(tmp_path / "raw" / f"FLAT_H_{i}.fits") for i in range(2)]
    got = [rel.as_posix() for _, rel in calibration_entries([flat, dark, odd], {flat: frames})]
    assert got == ["calibration/darks/600s/2026-09-20_0C_gain100/masterDark_600s_0C_gain100_2026-09-20.xisf",
                   "calibration/flats/H/2026-11-20_rot130/frames/FLAT_H_0.fits",
                   "calibration/flats/H/2026-11-20_rot130/frames/FLAT_H_1.fits",
                   "calibration/flats/H/2026-11-20_rot130/masterFlat_H_2026-11-20_rot130.xisf",
                   "calibration/flats/masterFlat_L/masterFlat_L.xisf"]
