"""Calibrated frames are named by observing night, and stay unique.

The bug this guards against: N.I.N.A. restarts its frame counter every
session, and calibrated files used to be dated by the *calendar* date. A
night's post-midnight frames then shared a date with the next night's
pre-midnight frames -- same names, same date -- so one PixInsight batch was
asked to write two frames to the same file and produced nothing (CTB 1, nights
of 19 and 20 Aug 2026: 41 frames never calibrated). PixInsight is faked here.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from astropy.io import fits

import calibrate_images as ci
from skystack import pipeline as P
from skystack_db import SkyStackDatabase

NAME = "LIGHT_O_T_600.00s_0.00C_gain100_off8_rot66.66_{n:04d}"


def _light(path: Path, date_loc: str, date_obs: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    hdr = fits.Header()
    hdr.update({"FILTER": "O", "EXPTIME": 600.0, "GAIN": 100, "OFFSET": 8, "SET-TEMP": 0.0, "ROTATANG": 66.66,
                "DATE-LOC": date_loc, "DATE-OBS": date_obs})
    fits.PrimaryHDU(np.zeros((4, 4), dtype=np.uint16), header=hdr).writeto(path)
    return path


@pytest.fixture
def two_nights(tmp_path, monkeypatch):
    """Two sessions whose frame 0001 has the same name; night 1's is after
    midnight (calendar 20 Aug), night 2's before midnight (also 20 Aug)."""
    light = tmp_path / "LIGHT" / "T"
    s1 = light / "2026-08-19_ID0562" / "LIGHT" / "O" / "600s"
    s2 = light / "2026-08-20_ID0563" / "LIGHT" / "O" / "600s"
    frames = {
        "n1_0000": _light(s1 / f"{NAME.format(n=0)}.fits", "2026-08-19T22:49:28.91", "2026-08-20T02:49:28.91"),
        "n1_0001": _light(s1 / f"{NAME.format(n=1)}.fits", "2026-08-20T01:16:09.70", "2026-08-20T05:16:09.70"),
        "n2_0000": _light(s2 / f"{NAME.format(n=0)}.fits", "2026-08-20T22:03:18.12", "2026-08-21T02:03:18.12"),
        "n2_0001": _light(s2 / f"{NAME.format(n=1)}.fits", "2026-08-20T23:10:00.00", "2026-08-21T03:10:00.00"),
    }
    out = tmp_path / "CALIBRATED"

    calls = []

    def fake_calibrate(lights, flat, dark, out_dir, night, instance=None, token=None, **kw):
        names = [f"{Path(f).stem}__{token}_c.fits" for f in lights]   # FITS: headers readable
        calls.append(names)
        if len(set(names)) < len(names):   # what ImageCalibration does with clashing outputs
            return
        for f, name in zip(lights, names):
            hdr = fits.getheader(f)
            fits.PrimaryHDU(np.zeros((4, 4), dtype=np.float32), header=hdr).writeto(Path(out_dir) / name, overwrite=True)

    monkeypatch.setattr(ci, "calibrate_with_pixinsight", fake_calibrate)
    monkeypatch.setattr(ci, "launch_pixinsight", lambda **kw: None)
    monkeypatch.setattr(ci, "load_master_index", lambda d, t: pd.DataFrame())
    monkeypatch.setattr(ci, "find_best_masterv2", lambda d, *a, **kw: Path(d) / "master.xisf")
    monkeypatch.setattr(ci, "DB_PATH", tmp_path / "skystack.db")
    monkeypatch.setattr(P, "DB_PATH", tmp_path / "skystack.db")
    return light, out, frames, calls


def _run(light, out):
    return ci.calibrate_lights(light, out / "flats", 30, out / "darks", 7, out, 2, False, True)


def test_lights_without_a_master_are_reported_not_silently_skipped(two_nights, monkeypatch):
    """M45 Chad Howard: lights at offset 50, every flat at offset 8 -- calibrate used to
    'succeed' with nothing calibrated. Now each skipped light is returned with what the
    library has nearby, recorded beside the log, and the target-level run fails."""
    light, out, frames, calls = two_nights
    flats = pd.DataFrame([{"path": "f.xisf", "fmt": "xisf", "type": "FLAT", "date": "2026-08-18", "filter": "O",
                           "gain": 0, "offset": 8, "exptime": 1.0, "temp": 0.0, "rot": 66.66}])
    monkeypatch.setattr(ci, "load_master_index", lambda d, t: flats)
    monkeypatch.setattr(ci, "find_best_masterv2",
                        lambda d, *a, **kw: None if "flats" in str(d) else Path(d) / "master.xisf")

    result = _run(light, out)

    assert calls == [] and len(result["skipped"]) == 4
    assert {s["need"] for s in result["skipped"]} == {"flat"}
    assert result["skipped"][0]["closest"] == "nearest: f.xisf (18-08-2026): gain 0 vs 100 (no master flat has gain 100)"
    groups = ci.skipped_groups(result["skipped"])
    assert sum(g["lights"] for g in groups) == 4 and "no master flat at gain 100 / offset 8" in ci.describe_group(groups[0])

    monkeypatch.setattr(ci, "light_dir_of", lambda t: light)
    monkeypatch.setattr(ci, "calibrated_dir_of", lambda t: out / "T")
    monkeypatch.setattr(ci, "FLATS_DIR", out / "flats")
    monkeypatch.setattr(ci, "DARKS_DIR", out / "darks")
    with pytest.raises(ci.CalibrationIncomplete) as e:
        ci.run_calibration_for_target("T")
    assert len(e.value.skipped) == 4 and "skipped" in str(e.value)
    assert len(ci.load_skipped(out / "T")["skipped"]) == 4

    # masters added: the next run calibrates them and the record clears
    monkeypatch.setattr(ci, "find_best_masterv2", lambda d, *a, **kw: Path(d) / "master.xisf")
    ci.run_calibration_for_target("T")
    assert ci.load_skipped(out / "T")["skipped"] == []


def test_each_night_gets_its_own_date_and_nothing_clashes(two_nights):
    light, out, frames, calls = two_nights

    result = _run(light, out)

    assert result["failed"] == []
    names = sorted(p.name for p in (out / "T").glob("*.fits"))
    assert names == sorted([f"{NAME.format(n=0)}__19082026_c.fits", f"{NAME.format(n=1)}__19082026_c.fits",
                            f"{NAME.format(n=0)}__20082026_c.fits", f"{NAME.format(n=1)}__20082026_c.fits"])
    assert all(len(set(c)) == len(c) for c in calls)
    # every calibrated frame knows its raw file, so sessions can be told apart
    with SkyStackDatabase(out.parent / "skystack.db") as db:
        index = db.frame_index("T")
    assert {Path(r["raw_path"]).parent.parent.parent.parent.name for r in index.values()} == {
        "2026-08-19_ID0562", "2026-08-20_ID0563"}
    assert _run(light, out)["failed"] == [] and len(calls) == 2   # second run: nothing left to do


def test_old_calendar_named_file_is_recognised_and_not_overwritten(two_nights):
    light, out, frames, calls = two_nights
    # an earlier run named night 1's post-midnight frame with the calendar date (20 Aug) --
    # exactly the name night 2's frame 0001 gets now
    legacy = out / "T" / f"{NAME.format(n=1)}__20082026_c.fits"
    legacy.parent.mkdir(parents=True)
    fits.PrimaryHDU(np.ones((4, 4), dtype=np.float32), header=fits.getheader(frames["n1_0001"])).writeto(legacy)

    result = _run(light, out)

    assert result["failed"] == []
    assert fits.getdata(legacy).sum() == 16                          # night 1's frame untouched
    produced = {p.name for p in (out / "T").glob("*.fits")}
    assert f"{NAME.format(n=1)}__19082026_c.fits" not in produced    # not calibrated a second time
    clash_free = f"{NAME.format(n=1)}__20082026-2_c.fits"            # night 2's frame 0001
    assert clash_free in produced
    assert fits.getheader(out / "T" / clash_free)["DATE-LOC"].startswith("2026-08-20T23:10")


def test_session_filter_uses_the_frame_index(two_nights):
    light, out, frames, calls = two_nights
    _run(light, out)
    config = {"light_base_dir": str(light.parent), "calibrated_output_dir": str(out),
              "registered_output_dir": str(out.parent / "REGISTERED")}
    paths = P.TargetPaths.from_config(config, "T")

    night2 = P.calibrated_frames(paths, ["2026-08-20_ID0563"])

    # same raw names as night 1's, but only night 2's calibrated files
    assert sorted(f.name for f in night2) == [f"{NAME.format(n=0)}__20082026_c.fits",
                                              f"{NAME.format(n=1)}__20082026_c.fits"]
    assert len({P.frame_key(f) for f in P.calibrated_frames(paths)}) == 4


def test_failed_frames_are_reported(two_nights, monkeypatch):
    light, out, frames, calls = two_nights
    monkeypatch.setattr(ci, "calibrate_with_pixinsight", lambda *a, **kw: None)   # PixInsight writes nothing

    result = _run(light, out)

    assert len(result["failed"]) == 4


def test_frame_key():
    assert P.frame_key(Path("LIGHT_O_0007__20082026_c_r.xisf")) == "LIGHT_O_0007__20082026"
    assert P.frame_key(Path("LIGHT_O_0007__20082026-2_c.xisf")) == "LIGHT_O_0007__20082026-2"
    assert P.frame_key(Path("LIGHT_O_0007.fits")) == "LIGHT_O_0007"
    assert P.raw_stem(Path("LIGHT_O_0007__20082026-2_c.xisf")) == "LIGHT_O_0007"


def test_recalibrating_overwrites_files_under_their_existing_names(two_nights):
    light, out, frames, calls = two_nights
    legacy = out / "T" / f"{NAME.format(n=1)}__20082026_c.fits"     # old calendar-dated name, night 1
    legacy.parent.mkdir(parents=True)
    fits.PrimaryHDU(np.ones((4, 4), dtype=np.float32), header=fits.getheader(frames["n1_0001"])).writeto(legacy)

    ci.calibrate_lights(light, out / "flats", 30, out / "darks", 7, out, 2, True, True)   # overwrite_existing

    produced = sorted(p.name for p in (out / "T").glob("*.fits"))
    assert f"{NAME.format(n=1)}__19082026_c.fits" not in produced     # no second copy under the new name
    assert fits.getdata(legacy).sum() == 0                             # rewritten in place
    assert len(produced) == 4


def test_why_a_light_has_no_master_names_each_difference_from_the_nearest():
    """Only for lights without a match: the nearest master by the matcher's own rules, and
    how it differs -- with the actual values -- including being too old to be used."""
    darks = pd.DataFrame([
        {"path": "D/masterDark_300s_-10C_100gain__01012026.xisf", "fmt": "xisf", "date": "2026-01-01",
         "gain": 100, "offset": 100, "exptime": 300.0, "temp": -10.0},          # 3 differences
        {"path": "D/masterDark_300s_0C_100gain__01112026.xisf", "fmt": "xisf", "date": "2026-11-01",
         "gain": 100, "offset": 50, "exptime": 300.0, "temp": 0.0},             # offset only: nearest
        {"path": "D/masterDark_300s_0C_100gain__01112026.fits", "fmt": "fits", "date": "2026-11-01",
         "gain": 100, "offset": 8, "exptime": 300.0, "temp": 0.0},              # FITS: never used
    ])
    light = {"night": "2026-12-05", "exptime": 300, "gain": 100, "offset": 8, "temp": 0}
    cache = {}
    assert ci._closest_masters(darks, "dark", light, None, 7, cache) == (
        "nearest: masterDark_300s_0C_100gain__01112026.xisf (01-11-2026): offset 50 vs 8 "
        "(no master dark has offset 8)")
    old = {**light, "night": "2026-12-05", "offset": 100, "temp": -10}
    assert ci._closest_masters(darks, "dark", old, None, 6, cache) == (
        "nearest: masterDark_300s_-10C_100gain__01012026.xisf (01-01-2026): 11 months from the night (limit 6)")
    assert ci._closest_masters(darks, "dark", {**old, "night": "2027-09-01"}, None, 6, cache) == (
        "nearest: masterDark_300s_-10C_100gain__01012026.xisf (01-01-2026): 20 months from the night (limit 6) "
        "(no master dark is within 6 months of the night)")
    assert ci._closest_masters(darks, "dark", {**light, "temp": -20, "offset": 50}, None, 7, cache) == (
        "nearest: masterDark_300s_0C_100gain__01112026.xisf (01-11-2026): temperature 0°C vs -20°C "
        "(no master dark has temperature -20°C)")
    # lights with the same settings and night share one answer
    n = len(cache)
    ci._closest_masters(darks, "dark", light, None, 7, cache)
    assert len(cache) == n
    assert ci._closest_masters(darks, "dark", {**light, "gain": None}, None, 7) == "the light's header has no GAIN"
    assert ci._closest_masters(None, "flat", light, 30, None) == "no master flats in the library"


def test_lights_with_no_master_dark_can_be_calibrated_with_the_flat_only(two_nights, monkeypatch):
    """allow_no_dark: no matching master dark -> flat only, recorded; once a master dark
    matches, the next run recalibrates them (without being asked) and the record clears."""
    light, out, frames, calls = two_nights
    darks = []
    monkeypatch.setattr(ci, "find_best_masterv2", lambda d, *a, **kw: (
        Path(d) / "master.xisf" if "flats" in str(d) or darks else None))
    seen = []
    orig = ci.calibrate_with_pixinsight

    def spy(lights, flat, dark, *a, **kw):
        seen.append(dark)
        return orig(lights, flat, dark, *a, **kw)
    monkeypatch.setattr(ci, "calibrate_with_pixinsight", spy)

    assert len(_run(light, out)["skipped"]) == 4 and not seen          # not asked: skipped as before

    result = ci.calibrate_lights(light, out / "flats", 30, out / "darks", 7, out, 2, False, True,
                                 allow_no_dark=True)
    assert result["skipped"] == [] and result["no_dark"] == 4 and set(seen) == {None}
    no_dark = ci.load_no_dark(out / "T")
    assert len(no_dark) == 4 and all(e["need"] == "dark" for e in no_dark.values())
    log = (out / "T" / "calibration_log.json").read_text()
    assert '"dark_master": null' in log

    # nothing new and still no dark: left as they are
    seen.clear()
    assert _run(light, out)["recalibrated"] == [] and not seen

    darks.append(1)                                                        # a matching master dark now
    result = _run(light, out)
    assert sorted(result["recalibrated"]) == sorted(no_dark) and set(seen) == {out / "darks" / "master.xisf"}
    assert ci.load_no_dark(out / "T") == {}
    assert not (out / "T" / ci.NO_DARK_FILE).exists()


def test_dark_status_flags_stacks_with_frames_that_had_no_dark(monkeypatch, tmp_path):
    from skystack import layout

    config = layout.derive({"data_root": str(tmp_path)})
    groups = [{"name": "H", "status": "ok", "n_frames": 20, "no_dark_frames": ["a__1", "b__1"]},
              {"name": "O", "status": "ok", "n_frames": 10, "no_dark_frames": []},
              {"name": "S", "status": "error", "no_dark_frames": ["c__1"]}]
    monkeypatch.setattr(P, "load_state", lambda paths: {"stack": {"groups": groups}})
    monkeypatch.setattr(P, "no_dark_frames", lambda paths: {"b__1": {}, "d__2": {}})
    s = P.dark_status(config, "T")
    assert s["stacks"] == [{"name": "H", "no_dark": 2, "frames": 20, "fixed": 1}]   # a__1 has its dark now
    assert s["frames"] == 2 and s["waiting"] == 1                                    # d__2: not stacked yet


def test_no_dark_job_argv():
    from skystack import jobs

    assert jobs.pipeline_argv("calibrate", "M 31", no_dark=True)[-1] == "--no-dark-ok"
    assert "--no-dark-ok" in jobs.pipeline_argv("run", "M 31", no_dark=True)
    assert "--no-dark-ok" not in jobs.pipeline_argv("measure", "M 31", no_dark=True)


def test_a_target_is_calibrated_with_its_kind_of_master_flat(two_nights, monkeypatch):
    from skystack import flat_darks

    light, out, frames, calls = two_nights
    asked, flats_used = [], []
    orig = ci.calibrate_with_pixinsight

    def spy(lights, flat, dark, *a, **kw):
        flats_used.append(flat)
        return orig(lights, flat, dark, *a, **kw)
    monkeypatch.setattr(ci, "calibrate_with_pixinsight", spy)

    def for_target(config, flat, mode, instance=None, index=None):
        asked.append(mode)
        return Path(flat).parent / "NO_DARK" / Path(flat).name
    monkeypatch.setattr(flat_darks, "for_target", for_target)
    ci.calibrate_lights(light, out / "flats", 30, out / "darks", 7, out, 2, False, True, flats_use_darks="off")
    assert set(asked) == {"off"} and set(flats_used) == {out / "flats" / "NO_DARK" / "master.xisf"}
    assert "NO_DARK" in (out / "T" / "calibration_log.json").read_text()

    def refuse(config, flat, mode, instance=None, index=None):
        raise flat_darks.FlatVariantError("only 1 of its raw flats are still there")
    monkeypatch.setattr(flat_darks, "for_target", refuse)
    flats_used.clear()
    result = ci.calibrate_lights(light, out / "flats", 30, out / "darks", 7, out, 2, True, True,
                                 flats_use_darks="off")
    assert not flats_used and len(result["skipped"]) == 4
    assert all(s["need"] == "flat" and "raw flats" in s["closest"] for s in result["skipped"])
