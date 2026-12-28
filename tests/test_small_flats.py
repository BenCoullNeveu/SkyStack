"""Raw flat batches with too few frames to stack: found as the masters stage groups them,
and removed (checked again first, logged)."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
from astropy.io import fits

import run_routine
from skystack import small_flats as SF


def _flat(path: Path, filt="Ha", exptime=2.0, gain=100, offset=50, rot=90.0):
    path.parent.mkdir(parents=True, exist_ok=True)
    hdu = fits.PrimaryHDU(np.full((4, 4), 20000, dtype=np.uint16))
    for k, v in dict(FILTER=filt, EXPTIME=exptime, GAIN=gain, OFFSET=offset, ROTATANG=rot,
                     IMAGETYP="Flat Frame").items():
        hdu.header[k] = v
    hdu.writeto(path)
    return path


@pytest.fixture
def flats(tmp_path):
    base = tmp_path / "Calibration" / "FLAT"
    for i in range(6):                                                  # enough
        _flat(base / "2026-12-01" / "Ha" / f"ha_{i}.fits")
    for i in range(2):                                                  # too few: same night, other filter
        _flat(base / "2026-12-01" / "OIII" / f"o_{i}.fits", filt="OIII")
    for i in range(3):                                                  # too few: same settings, other night
        _flat(base / "2026-12-02" / "Ha" / f"ha_{i}.fits")
    _flat(base / "2026-12-03" / "Ha" / f"rot_{0}.fits", rot=180.0)      # too few: other rotation
    for i in range(2):                                                  # stacked already: not counted
        _flat(base / "2026-11-01" / "Ha" / "USED" / f"old_{i}.fits")
    config = {"flat_base_dir": str(base), "data_root": str(tmp_path)}
    return config, base


def test_small_batches_are_found_as_stacking_groups_them(flats):
    config, base = flats
    found = SF.check(config)
    assert [(b["night"], b["filter"], len(b["files"])) for b in found] == [
        ("2026-12-01", "OIII", 2), ("2026-12-02", "Ha", 3), ("2026-12-03", "Ha", 1)]
    assert SF.min_frames(config) == 5 and SF.min_frames({"flat_min_frames": 1}) == 3   # PixInsight's floor
    assert len(SF.check({**config, "flat_min_frames": 3})) == 2


def test_remove_them_and_log_it(flats):
    config, base = flats
    only = [f for b in SF.check(config) if b["filter"] == "OIII" for f in b["files"]]
    r = SF.remove(config, only + [str(base / "2026-12-01" / "Ha" / "ha_0.fits")], by="me", permanent=True)
    assert sorted(Path(f).name for f in r["removed"]) == ["o_0.fits", "o_1.fits"]
    assert r["kept"] == [str(base / "2026-12-01" / "Ha" / "ha_0.fits")]     # its batch is big enough
    assert not (base / "2026-12-01" / "OIII").exists()                       # emptied folder removed
    assert (base / "2026-12-01" / "Ha" / "ha_0.fits").exists()
    log = json.loads(SF.log_path(config).read_text())["removed"]
    assert len(log) == 2 and log[0]["by"] == "me" and log[0]["batch_frames"] == 2

    r = SF.remove(config, permanent=True)                                    # the rest
    assert len(r["removed"]) == 4 and SF.check(config) == []
    assert len(list(base.rglob("*.fits"))) == 8                              # 6 Ha + 2 USED


def test_cli_parses():
    run_routine.build_parser().parse_args(["remove-small-flats", "--dry-run"])
