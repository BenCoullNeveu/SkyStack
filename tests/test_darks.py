"""Dark frames page: master ages, lights' settings from file names, which darks to take."""
import sqlite3
from datetime import date

from skystack import darks as D

TODAY = date(2026, 11, 6)


def _db(tmp_path, masters):
    db = tmp_path / "skystack.db"
    with sqlite3.connect(db) as c:
        c.execute("CREATE TABLE master_calibrations (id INTEGER PRIMARY KEY, frame_type TEXT, file_path TEXT, "
                  "filter_name TEXT, exposure_time REAL, gain INTEGER, offset INTEGER, temperature REAL, rotation REAL, "
                  "creation_date TEXT, num_subs INTEGER, obs_date TEXT, file_mtime REAL)")
        for name, exp, temp, gain, offset in masters:
            for ext in (".fits", ".xisf"):
                c.execute("INSERT INTO master_calibrations (frame_type, file_path, exposure_time, gain, offset, "
                          "temperature) VALUES ('DARK', ?, ?, ?, ?, ?)", (str(tmp_path / (name + ext)), exp, gain, offset, temp))
        c.execute("INSERT INTO master_calibrations (frame_type, file_path) VALUES ('FLAT', 'masterFlat_L.xisf')")
    return db


def test_master_darks_merges_twins_and_dates_by_name(tmp_path):
    db = _db(tmp_path, [("masterDark_300s_0C_100gain__20092026", 300.0, 0.0, 100, 8),
                        ("masterDark_120s_-10C_0gain__04122025", 120.0, -10.0, 0, 8)])
    masters = D.master_darks(db, today=TODAY, count_frames=False)
    assert len(masters) == 2                                         # .fits + .xisf = one master
    by = {m["name"]: m for m in masters}
    m = by["masterDark_300s_0C_100gain__20092026"]
    assert m["taken"] == date(2026, 9, 20) and m["formats"] == "fits, xisf" and m["path"].suffix == ".xisf"
    assert m["age_months"] == round((TODAY - date(2026, 9, 20)).days / D.DAYS_PER_MONTH, 1)
    assert by["masterDark_120s_-10C_0gain__04122025"]["age_months"] > 11


def test_frames_from_the_integration_history(tmp_path):
    from astropy.io import fits
    import numpy as np
    hdu = fits.PrimaryHDU(np.zeros((2, 2), dtype=np.float32))
    hdu.header["HISTORY"] = "ImageIntegration.numberOfImages: 20"
    hdu.writeto(tmp_path / "masterDark_1.fits")
    (tmp_path / "masterDark_1.xisf").write_bytes(b"")                 # the XISF twin has no history
    assert D.frames_in_master(tmp_path / "masterDark_1.xisf") == 20
    assert D.frames_in_master(tmp_path / "nothing.xisf") is None


def _light(base, target, session, name):
    p = base / target / session / "LIGHT" / "L" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"")


def test_light_settings_from_file_names(tmp_path):
    base = tmp_path / "LIGHT"
    _light(base, "M 31", "2026-10-20", "LIGHT_L_M 31_300.00s_-10.10C_gain100_off8_rot1.00_0001.fits")
    _light(base, "M 31", "2026-10-21_ID0562", "LIGHT_L_M 31_300.00s_-9.90C_gain100_off8_rot1.00_0002.fits")
    _light(base, "M 33", "2026-08-01", "LIGHT_L_M 33_180.00s_0.00C_gain0_off8_rot1.00_0001.fits")
    _light(base, "Old", "2025-01-01", "LIGHT_L_Old_60.00s_0.00C_gain0_off8_0001.fits")      # too old
    _light(base, "M 31", "2026-10-21", "LIGHT_L_M 31_120.00s_-0.10C_0001.fits")             # no gain/offset in name
    s = D.light_settings(base, since=date(2026, 5, 1))
    assert set(s) == {(-10.0, 100, 8, 300.0), (0.0, 0, 8, 180.0)}    # actual sensor temps -> set point
    assert s[(-10.0, 100, 8, 300.0)]["lights"] == 2 and s[(-10.0, 100, 8, 300.0)]["last_night"] == date(2026, 10, 21)
    assert s[(0.0, 0, 8, 180.0)]["targets"] == {"M 33"}


def test_darks_to_take():
    masters = [
        {"name": "fresh", "exposure": 300.0, "temperature": -10.0, "gain": 100, "offset": 8,
         "taken": date(2026, 9, 1), "age_months": 2.2, "frames": 25},
        {"name": "old", "exposure": 180.0, "temperature": 0.0, "gain": 0, "offset": 8,
         "taken": date(2026, 1, 1), "age_months": 10.2, "frames": 20},
        {"name": "older_too", "exposure": 180.0, "temperature": 0.0, "gain": 0, "offset": 8,
         "taken": date(2025, 6, 1), "age_months": 17.2, "frames": 10},
        {"name": "wrong_offset", "exposure": 60.0, "temperature": 0.0, "gain": 0, "offset": 50,
         "taken": date(2026, 10, 1), "age_months": 1.2, "frames": 15},
    ]
    use = lambda n: {"lights": n, "last_night": date(2026, 10, 20), "targets": {"M 31"}}
    lights = {(-10.0, 100, 8, 300.0): use(40), (0.0, 0, 8, 180.0): use(30), (0.0, 0, 8, 60.0): use(12)}
    todo = D.darks_to_take(masters, lights, {"darks": {"max_age_months": 4, "frames_per_master": 30}})
    assert [(r["exposure"], r["reason"], r["frames"]) for r in todo] == [
        (60.0, "no master dark", 30),                                 # offset 50 doesn't match offset 8
        (180.0, "newest is 10.2 months old", 20),                     # the newest of the two, and its count
    ]
    assert todo[1]["newest"] == date(2026, 1, 1) and todo[1]["lights"] == 30


def test_groups_for_the_plots():
    masters = [{"temperature": t, "gain": g, "offset": o} for t, g, o in
               [(0.0, 100, 8), (-10.0, 0, 8), (0.0, 100, 8), (None, 0, 8), (0.0, 100, 50)]]
    groups = D.dark_groups(masters)
    assert list(groups) == [(-10.0, 0, 8), (0.0, 100, 8), (0.0, 100, 50), (None, 0, 8)]
    assert len(groups[(0.0, 100, 8)]) == 2
    assert D.group_label(-10.0, 0, 8) == "-10 °C · gain 0 · offset 8"
