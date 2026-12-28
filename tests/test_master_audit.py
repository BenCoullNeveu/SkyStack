import json

import numpy as np
from astropy.io import fits

from skystack import layout
from skystack import master_audit as MA
from skystack.client_export import existing_master


def _xisf(make, folder, name, **kw):
    p = make(**kw)
    folder.mkdir(parents=True, exist_ok=True)
    return p.rename(folder / name)


def _fits(folder, name, **kw):
    folder.mkdir(parents=True, exist_ok=True)
    p = folder / name
    fits.writeto(p, np.zeros((4, 4), np.float32), fits.Header(kw))
    return p


def _library(tmp_path, synthetic_xisf_file):
    root = tmp_path / "data"
    config = layout.derive({"data_root": str(root)})
    flats, darks = MA.master_dir(config, "FLAT"), MA.master_dir(config, "DARK")
    ok = dict(GAIN=100, OFFSET=8, EXPTIME=3.0, FILTER="H", ROTATANG=10.0)
    good = _xisf(synthetic_xisf_file, flats, "masterFlat_H_3s_100gain_10degrees__01112026.xisf", **ok)
    twin = _fits(flats, "masterFlat_H_3s_100gain_10degrees__01112026.fits", **ok)
    no_gain = _xisf(synthetic_xisf_file, flats, "masterFlat_L_1s_NONEdegrees__01082024.xisf",
                    EXPTIME=1.0, FILTER="L")
    no_filter = _xisf(synthetic_xisf_file, flats, "masterFlat_X__02112026.xisf", GAIN=100, OFFSET=8)
    dark_ok = _xisf(synthetic_xisf_file, darks, "masterDark_300s_0C_100gain__01112026.xisf",
                    GAIN=100, OFFSET=8, EXPTIME=300.0)
    dark_no_offset = _xisf(synthetic_xisf_file, darks, "masterDark_600s_-10C_100gain__31012026.xisf",
                           GAIN=100, EXPTIME=600.0)
    lone_fits = _fits(darks, "masterDark_60s_0C_0gain__01112026.fits", GAIN=0, OFFSET=8, EXPTIME=60.0)
    return config, locals()


def test_check_lists_only_masters_calibration_never_picks(tmp_path, synthetic_xisf_file):
    config, f = _library(tmp_path, synthetic_xisf_file)
    found = {x["name"]: x for x in MA.check(config, db_path=tmp_path / "s.db")}
    assert set(found) == {f["twin"].name, f["no_gain"].name, f["no_filter"].name, f["dark_no_offset"].name,
                          f["lone_fits"].name}
    assert found[f["no_gain"].name]["reasons"] == ["no GAIN in its header", "no OFFSET in its header"]
    assert found[f["no_filter"].name]["reasons"] == ["no FILTER in its header"]
    assert found[f["dark_no_offset"].name]["reasons"] == ["no OFFSET in its header"]
    assert MA.is_twin(found[f["twin"].name]) and found[f["twin"].name]["kind"] == "FLAT"
    assert not MA.is_twin(found[f["lone_fits"].name])
    assert found[f["lone_fits"].name]["reasons"][0].startswith("not XISF")
    assert found[f["dark_no_offset"].name]["header"]["gain"] == 100


def test_remove_logs_and_keeps_usable_masters(tmp_path, synthetic_xisf_file):
    config, f = _library(tmp_path, synthetic_xisf_file)
    from skystack.calibration_sources import sidecar_path
    sidecar = sidecar_path(f["no_gain"])
    sidecar.write_text("{}")
    r = MA.remove(config, [f["no_gain"], f["twin"], f["good"]], by="ben", permanent=True, db_path=tmp_path / "s.db")
    assert sorted(r["removed"]) == sorted([f["no_gain"].name, f["twin"].name])
    assert r["kept"] == [f["good"].name]   # usable: never removed, even if asked
    assert not f["no_gain"].exists() and not sidecar.exists() and not f["twin"].exists()
    assert f["good"].exists() and f["no_filter"].exists()
    log = json.loads(MA.log_path(config).read_text(encoding="utf-8"))["removed"]
    assert {e["name"] for e in log} == set(r["removed"]) and log[0]["by"] == "ben"
    assert {x["name"] for x in MA.check(config, db_path=tmp_path / "s.db")} == {
        f["no_filter"].name, f["dark_no_offset"].name, f["lone_fits"].name}


def test_exports_use_the_xisf_when_a_logged_fits_copy_is_gone(tmp_path):
    x = tmp_path / "masterFlat_H.xisf"
    x.write_bytes(b"x")
    assert existing_master(tmp_path / "masterFlat_H.fits") == x
    assert existing_master(x) == x
    assert existing_master(tmp_path / "gone.fits") == tmp_path / "gone.fits"
