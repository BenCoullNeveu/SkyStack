"""Masters chosen by hand for some lights (e.g. after the camera rotation changed mid-night)."""
from __future__ import annotations

import json
from pathlib import Path

import calibrate_images as ci
from skystack import calibration_overrides as ovr
from skystack import ledger
from skystack import pipeline as P
from tests.test_calibration_naming import NAME, _run, two_nights  # noqa: F401  (fixture)


def _lights(frames, *names):
    return [{"light": str(frames[n]), "date_obs": None} for n in names]


def test_set_and_clear_choices(tmp_path):
    lights = [{"light": str(tmp_path / "a.fits"), "date_obs": "2026-08-20T02:49:28"},
              {"light": str(tmp_path / "b.fits"), "date_obs": "2026-08-20T03:49:28"}]
    assert ovr.set_masters(tmp_path, lights, flat="F.xisf", by="owner") == 2
    assert ovr.set_masters(tmp_path, lights, flat="F.xisf") == 0          # same again: nothing changed
    e = ovr.for_light(ovr.load(tmp_path), lights[0]["light"])
    assert e["flat"] == "F.xisf" and "dark" not in e and e["applied"] is None
    # found by name + DATE-OBS when the light moved
    assert ovr.for_light(ovr.load(tmp_path), tmp_path / "moved" / "a.fits", "2026-08-20T02:49:28.5")
    ovr.mark_applied(tmp_path, [lights[0]["light"]])
    assert len(ovr.pending(ovr.load(tmp_path))) == 1
    # back to automatic: waits for recalibration, then the entry goes
    assert ovr.set_masters(tmp_path, lights[:1], flat=ovr.AUTO) == 1
    assert not ovr.load(tmp_path)[str(Path(lights[0]["light"])).lower()].get("applied")
    ovr.mark_applied(tmp_path, [l["light"] for l in lights])
    assert list(ovr.load(tmp_path).values())[0]["name"] == "b.fits"


def test_apply_puts_the_choice_in(tmp_path):
    f = tmp_path / "flat.xisf"
    f.write_text("x")
    assert ovr.apply({"flat": str(f)}, None, "D", ["flat"]) == (f, "D", [], [])
    assert ovr.apply({"dark": ovr.NONE}, "F", "D", []) == ("F", None, [], [])
    assert ovr.apply({"flat": str(tmp_path / "gone.xisf")}, "F", "D", []) == (None, "D", ["flat"],
                                                                                 [str(tmp_path / "gone.xisf")])


def test_calibration_uses_the_chosen_flat_and_redoes_calibrated_lights(two_nights, monkeypatch, tmp_path):
    light, out, frames, calls = two_nights
    used = []
    fake = ci.calibrate_with_pixinsight
    monkeypatch.setattr(ci, "calibrate_with_pixinsight",
                        lambda lights, flat, dark, *a, **kw: (used.append((flat, [Path(l).name for l in lights])),
                                                              fake(lights, flat, dark, *a, **kw)))
    _run(light, out)
    assert len(used) == 2 and all(Path(f).name == "master.xisf" for f, _ in used)

    # the second frame of night 1 was taken after the camera got knocked: another flat
    other = tmp_path / "masterFlat_rotated.xisf"
    other.write_text("x")
    cal_dir = out / "T"
    ovr.set_masters(cal_dir, _lights(frames, "n1_0001"), flat=str(other))
    # it had been registered and triaged
    monkeypatch.setattr(ci, "light_dir_of", lambda t: light)
    monkeypatch.setattr(ci, "calibrated_dir_of", lambda t: cal_dir)
    monkeypatch.setattr(ci, "FLATS_DIR", out / "flats")
    monkeypatch.setattr(ci, "DARKS_DIR", out / "darks")
    forgotten = []
    monkeypatch.setattr(P, "forget_frames", lambda config, target, keys, reason: forgotten.extend(keys))

    used.clear()
    ci.run_calibration_for_target("T")

    assert used == [(other, [frames["n1_0001"].name])]          # only that light, with the chosen flat
    assert forgotten == [f"{NAME.format(n=1)}__19082026"]
    assert not ovr.pending(ovr.load(cal_dir))
    log = json.loads((cal_dir / "calibration_log.json").read_text())
    entry = log["19-08-2026"]["O"]["600.0"]
    assert entry["num calibrated"] == 2 and entry["other masters"][0]["flat_master"] == str(other)
    assert entry["other masters"][0]["num calibrated"] == 1

    used.clear()
    ci.run_calibration_for_target("T")                           # applied: not redone again
    assert used == []


def test_forget_frames_drops_what_came_from_the_old_file(tmp_path, monkeypatch):
    config = {"data_root": str(tmp_path)}
    monkeypatch.setattr(P, "DB_PATH", tmp_path / "skystack.db")
    paths = P.TargetPaths.from_config(config, "T")
    key = "LIGHT_0001__19082026"
    for d in (paths.registered_dir, paths.blinked_dir):
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{key}_c{P.REGISTERED_POSTFIX}.xisf").write_text("x")
    (paths.registered_dir / f"OTHER__19082026_c{P.REGISTERED_POSTFIX}.xisf").write_text("x")
    ledger.record(paths, {key: {"decision": "rejected", "by": "owner"}, "OTHER__19082026": {"decision": "kept"}})

    r = P.forget_frames(config, "T", [key], reason="test")

    assert r["files"] == 2 and r["decisions"] == 1
    assert ledger.decisions(paths) == {"OTHER__19082026": "kept"}
    assert ledger.load(paths)["forgotten"][0]["frame"] == key


def test_header_edit_changes_rotation_queues_recalibration_and_undoes(two_nights, tmp_path):
    from astropy.io import fits

    from skystack import header_edit

    light, out, frames, calls = two_nights
    cal_dir = out / "T"
    chosen = _lights(frames, "n1_0001", "n2_0000")

    r = header_edit.set_keyword(light, cal_dir, chosen, "rotatang", header_edit.parse_value("120.5"), by="owner")

    assert r == {"changed": 2, "unchanged": 0, "failed": []}
    hdr = fits.getheader(frames["n1_0001"])
    assert hdr["ROTATANG"] == 120.5 and "ROTATANG: 66.66 -> 120.5" in str(hdr["HISTORY"])
    waiting = ovr.pending(ovr.load(cal_dir))
    assert len(waiting) == 2 and all("flat" not in e for e in waiting)
    assert header_edit.set_keyword(light, cal_dir, chosen, "ROTATANG", 120.5)["unchanged"] == 2
    # changed again: the true value is still the camera's
    header_edit.set_keyword(light, cal_dir, chosen[:1], "ROTATANG", 121.0)
    assert header_edit.true_values(light, chosen[0]) == {"ROTATANG": 66.66}
    assert header_edit.changed_keys(light, chosen[0]) == {"ROTATANG": (66.66, 121.0)}

    assert header_edit.undo(light, cal_dir, chosen)["restored"] == 2
    assert fits.getheader(frames["n1_0001"])["ROTATANG"] == 66.66
    assert header_edit.changed_keys(light, chosen[0]) == {}
    # the log is permanent: every change and undo stays on record
    log = header_edit.load(light)
    assert [e["action"] for e in log] == ["set", "set", "set", "undo", "undo"]
    assert (light / header_edit.LOG).exists()


def test_header_log_finds_lights_that_moved(tmp_path):
    from skystack import header_edit

    header_edit._append(tmp_path, [{"action": "set", "light": "D:/old/L_1.fits", "date_obs": "2026-08-20T02:00:00",
                                    "key": "ROTATANG", "old": 66.66, "new": 120.5}])
    moved = {"light": str(tmp_path / "L_1.fits"), "date_obs": "2026-08-20T02:00:00.123"}
    assert header_edit.true_values(tmp_path, moved) == {"ROTATANG": 66.66}


def test_recalibration_request_keeps_a_flat_chosen_by_hand(tmp_path):
    light = {"light": str(tmp_path / "a.fits"), "date_obs": None}
    ovr.set_masters(tmp_path, [light], flat="F.xisf")
    ovr.mark_applied(tmp_path, [light["light"]])
    ovr.request_recalibration(tmp_path, [light], reason="header")
    e = ovr.for_light(ovr.load(tmp_path), light["light"])
    assert e["flat"] == "F.xisf" and e["applied"] is None
