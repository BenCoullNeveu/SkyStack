"""Finding the raw flats/darks a master calibration frame was stacked from."""
import json

import numpy as np
from astropy.io import fits

from skystack import calibration_sources as C


def _fits(path, **header):
    path.parent.mkdir(parents=True, exist_ok=True)
    hdu = fits.PrimaryHDU(np.zeros((4, 4), dtype=np.float32))
    for k, v in header.items():
        hdu.header[k] = v
    hdu.writeto(path)
    return path


CONFIG_KEYS = {"header_filter_key": "FILTER", "header_exptime_key": "EXPTIME", "header_gain_key": "GAIN",
               "header_offset_key": "OFFSET", "header_rotation_key": "ROTATANG",
               "header_temperature_key": "SET-TEMP",
               "dark_keywords": {"gain_key": "GAIN", "offset_key": "OFFSET", "exposure_key": "EXPTIME",
                                 "temperature_key": "CCD-TEMP"}}


def test_old_masters_are_matched_by_folder_date_and_header_then_remembered(tmp_path):
    flat_base, dark_base = tmp_path / "FLAT", tmp_path / "DARK"
    config = {**CONFIG_KEYS, "flat_base_dir": str(flat_base), "dark_base_dir": str(dark_base)}
    h = dict(IMAGETYP="Flat Frame", EXPTIME=3.0, GAIN=100, OFFSET=8, ROTATANG=130.43)
    mine = [_fits(flat_base / "2026-11-20_ID0655" / "H" / "USED" / f"FLAT_H_{i}.fits", FILTER="H", **h)
            for i in range(3)]
    _fits(flat_base / "2026-11-20_ID0655" / "O" / "USED" / "FLAT_O_0.fits", FILTER="O", **h)        # other filter
    _fits(flat_base / "2026-11-21_ID0656" / "H" / "USED" / "FLAT_H_0.fits", FILTER="H", **h)        # other night
    _fits(flat_base / "2026-11-20_ID0655" / "H" / "USED" / "FLAT_H_rot.fits", FILTER="H",
          **{**h, "ROTATANG": 40.0})                                                                  # other angle
    master = _fits(tmp_path / "MASTERS" / "FLAT" / "masterFlat_H_3s_100gain_130degrees__20112026.fits",
                   FILTER="H", **{**h, "IMAGETYP": "Master Flat"})
    assert C.raw_frames(master, config) == mine
    side = json.loads(C.sidecar_path(master).read_text())
    assert side["matched"] and len(side["frames"]) == 3
    mine[0].unlink()
    assert C.raw_frames(master, config) == mine[1:]    # from the sidecar now; gone frames left out

    d = dict(IMAGETYP="Dark Frame", EXPTIME=600.0, GAIN=100, OFFSET=8)
    darks = [_fits(dark_base / "2026-09-20" / "0.00C" / "600.00s" / "USED" / f"DARK_{i}.fits",
                   **{"CCD-TEMP": 0.0, "SET-TEMP": 0.0}, **d) for i in range(2)]
    _fits(dark_base / "2026-09-20" / "-10.00C" / "600.00s" / "USED" / "DARK_cold.fits",
          **{"CCD-TEMP": -10.0, "SET-TEMP": -10.0}, **d)                                             # colder
    _fits(dark_base / "2026-09-20" / "0.00C" / "300.00s" / "USED" / "DARK_short.fits",
          **{"CCD-TEMP": 0.0, "SET-TEMP": 0.0}, **{**d, "EXPTIME": 300.0})
    dark = _fits(tmp_path / "MASTERS" / "DARK" / "masterDark_600s_0C_100gain__20092026.fits",
                 **{"SET-TEMP": 0.0}, **{**d, "IMAGETYP": "Master Dark"})   # no CCD-TEMP, like PixInsight's
    assert C.raw_frames(dark, config) == darks
    assert C.raw_frames(tmp_path / "masterFlat_undated.fits", config) == []


def test_new_masters_list_their_frames(tmp_path):
    master = tmp_path / "masterFlat_H_3s__20112026.xisf"
    frames = [tmp_path / "a" / "USED" / "FLAT_0.fits", tmp_path / "b" / "USED" / "FLAT_1.fits"]
    for f in frames:
        _fits(f)
    C.write_sources(master, frames)
    assert C.sidecar_path(master).name == "masterFlat_H_3s__20112026.sources.json"
    assert C.raw_frames(master, {}) == frames


def test_darks_match_on_set_temperature_not_the_measured_one(tmp_path):
    """stack_darks.py groups by SET-TEMP; CCD-TEMP drifts (-9.9, -10.1) within one -10 C set."""
    config = {**CONFIG_KEYS, "dark_base_dir": str(tmp_path / "DARK")}
    d = dict(IMAGETYP="DARK", EXPTIME=180.0, GAIN=0, OFFSET=50, **{"SET-TEMP": -10.0})
    folder = tmp_path / "DARK" / "2026-11-27" / "-10.00C" / "180.00s" / "USED"
    darks = [_fits(folder / f"DARK_{i}.fits", **{"CCD-TEMP": t}, **d) for i, t in enumerate((-10.0, -9.9, -10.1, -9.8))]
    master = _fits(tmp_path / "MASTERS" / "masterDark_180s_-10C_0gain__27112026.fits",
                   **{**d, "IMAGETYP": "Master Dark", "CCD-TEMP": -10.0})
    # a sidecar matched by the old rule (exact CCD-TEMP) is matched again
    C.sidecar_path(master).write_text(json.dumps({"frames": [str(darks[0])], "matched": "old"}))
    assert C.raw_frames(master, config) == darks
    assert json.loads(C.sidecar_path(master).read_text())["match_version"] == C.MATCH_VERSION
    assert C.raw_frames(master, config) == darks
