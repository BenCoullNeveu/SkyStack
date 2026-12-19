"""End-to-end test of skystack/pipeline.py stages register -> triage ->
apply-triage -> stack -> export, on a synthetic directory tree with the
FakeBackend standing in for PixInsight (identity registration, mean stack).
"""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

import numpy as np
import pytest
from astropy.io import fits

from skystack import pipeline as P
from skystack.client_export import calibration_masters_for, raw_stem_of
from skystack.triage import DECISIONS_FORMAT
from tests.backends.fake_backend import FakeBackend

TARGET = "M 31"


def _write(path: Path, value=100.0, **header):
    path.parent.mkdir(parents=True, exist_ok=True)
    hdu = fits.PrimaryHDU(np.full((20, 30), value, dtype=np.float32))
    for k, v in header.items():
        hdu.header[k] = v
    hdu.writeto(path)
    return path


@pytest.fixture
def tree(tmp_path):
    """Raw lights in two sessions, their calibrated versions, a calibration log."""
    light, cal, reg = tmp_path / "LIGHT", tmp_path / "CALIBRATED", tmp_path / "REGISTERED"
    flat = _write(tmp_path / "MASTERS" / "FLAT" / "masterFlat_L.xisf")
    dark = _write(tmp_path / "MASTERS" / "DARK" / "masterDark_300s.xisf")
    sessions = {"2025-01-01": "2025-01-02T02:00:00", "2025-01-05": "2025-01-06T02:00:00"}
    for session, date_obs in sessions.items():
        for i in range(4):
            stem = f"LIGHT_L_{TARGET}_300.00s_{session}_{i:04d}"
            hdr = dict(FILTER="L", EXPTIME=300.0, **{"DATE-OBS": date_obs})
            _write(light / TARGET / session / "LIGHT" / "L" / f"{stem}.fits", **hdr)
            ddmmyyyy = date_obs[8:10] + date_obs[5:7] + date_obs[:4]
            _write(cal / TARGET / f"{stem}__{ddmmyyyy}_c.fits", value=100.0 + i, **hdr)
    log = {"Target name": TARGET}
    for date_obs in sessions.values():
        log[f"{date_obs[8:10]}-{date_obs[5:7]}-{date_obs[:4]}"] = {
            "L": {"300.0": {"flat_master": str(flat), "dark_master": str(dark), "num calibrated": 4}}
        }
    (cal / TARGET / "calibration_log.json").write_text(json.dumps(log))

    config = {
        "light_base_dir": str(light), "calibrated_output_dir": str(cal),
        "registered_output_dir": str(reg),
        "remote_triage": {"preview_size": 32, "workers": 1},
        "client_export": {"client_targets": [TARGET], "output_dir": str(tmp_path / "CLIENT"),
                          "master_format": "xisf"},
    }
    return config, P.TargetPaths.from_config(config, TARGET), flat, dark


def _decide(tmp_path, session_id, discarded):
    p = tmp_path / "decisions.json"
    p.write_text(json.dumps({"format": DECISIONS_FORMAT, "session_id": session_id,
                             "reviewer": "t", "discarded": discarded}))
    return p


def test_raw_stem_strips_calibration_and_registration_suffixes():
    assert P.raw_stem(Path("LIGHT_L_0001__01012025_c_r.xisf")) == "LIGHT_L_0001"
    assert raw_stem_of(Path("LIGHT_L_0001__01012025_c.xisf")) == "LIGHT_L_0001"


def test_calibrated_frames_can_be_limited_to_a_session(tree):
    config, paths, *_ = tree
    assert len(P.calibrated_frames(paths)) == 8
    only = P.calibrated_frames(paths, ["2025-01-05"])
    assert len(only) == 4 and all("2025-01-05" in f.name for f in only)
    with pytest.raises(FileNotFoundError):
        P.calibrated_frames(paths, ["1999-01-01"])


@pytest.mark.parametrize("n, expected", [(3, "PercentileClip"), (8, "WinsorizedSigmaClip"),
                                         (19, "WinsorizedSigmaClip"), (20, "LinearFit")])
def test_rejection_by_frame_count(n, expected):
    assert P.choose_rejection(n) == expected


def test_reference_stage_honours_a_user_selected_frame(tree):
    config, paths, *_ = tree
    frames = P.calibrated_frames(paths)
    ref = P.stage_reference(config, TARGET, reference_frame=frames[2].name)
    assert ref == frames[2]
    assert P.load_state(paths)["reference"]["mode"] == "frame"


def test_full_flow_register_triage_stack_export(tree, tmp_path):
    config, paths, flat, dark = tree
    reference = P.calibrated_frames(paths)[0]

    reg = P.stage_register(config, TARGET, reference=reference, backend=FakeBackend())
    assert reg["registered"] == 8 and reg["failed"] == []
    # second run registers nothing new
    assert P.stage_register(config, TARGET, reference=reference, backend=FakeBackend())["registered"] == 0

    tri = P.stage_triage_send(config, TARGET, deliver=False)
    assert Path(tri["package"]).exists() and tri["n_frames"] == 8

    pending = P.pending_registered_frames(paths)
    rejected = [p.relative_to(paths.root).as_posix() for p in (pending[0], pending[5])]   # page keys
    summary = P.stage_apply_triage(config, TARGET, [_decide(tmp_path, tri["session_id"], rejected)])
    assert (summary["kept"], summary["rejected"]) == (6, 2)
    assert len(list(paths.blinked_dir.glob("*.fits"))) == 6
    assert len(list(paths.rejected_dir.glob("*.fits"))) == 2
    assert P.pending_registered_frames(paths) == []
    assert P.load_state(paths)["triage"]["applied"] is True

    results = P.stage_stack(config, TARGET, backend=FakeBackend())
    assert [r["status"] for r in results] == ["ok"]
    assert results[0]["n_frames"] == 6 and results[0]["rejection"] == "PercentileClip"
    master = paths.master_dir / "masterLight_BIN-1_EXPOSURE-300.00s_FILTER-L.xisf"
    assert master.exists()

    assert P.is_client_target(config, TARGET)
    out = P.stage_export(config, TARGET, include_raw_lights="kept", include_calibration_masters=True)
    names = zipfile.ZipFile(out).namelist()
    assert f"{TARGET}/masters/{TARGET}_L_300s.xisf" in names   # clean name
    assert f"{TARGET}/integration_summary.csv" in names
    assert sum(n.startswith(f"{TARGET}/raw_lights/") for n in names) == 6
    assert f"{TARGET}/calibration/flats/{flat.stem}/{flat.name}" in names
    assert f"{TARGET}/calibration/darks/{dark.stem}/{dark.name}" in names

    # calibrated lights only (kept), with the flats/darks but no raws
    out = P.stage_export(config, TARGET, include_raw_lights="none", include_calibrated_lights="kept",
                         include_calibration_masters=True)
    names = zipfile.ZipFile(out).namelist()
    assert not any(n.startswith(f"{TARGET}/raw_lights/") for n in names)
    assert sum(n.startswith(f"{TARGET}/calibrated_lights/") for n in names) == 6
    assert f"{TARGET}/calibration/flats/{flat.stem}/{flat.name}" in names
    out = P.stage_export(config, TARGET, include_calibrated_lights="all")
    assert sum(n.startswith(f"{TARGET}/calibrated_lights/") for n in zipfile.ZipFile(out).namelist()) == 8
    # only the flats/darks: those of the kept frames
    out = P.stage_export(config, TARGET, include_calibration_masters=True)
    names = zipfile.ZipFile(out).namelist()
    assert f"{TARGET}/calibration/darks/{dark.stem}/{dark.name}" in names
    assert not any("_lights/" in n for n in names)
    assert P.load_state(paths)["export"]["n_calibration_masters"] == 2

    # the raw flats/darks the masters were made from: alone, or with the masters to compare
    from skystack.calibration_sources import write_sources
    raw_flats = [_write(flat.parent.parent.parent / "FLAT" / "2025-01-01" / "L" / "USED" / f"FLAT_L_{i}.fits",
                        IMAGETYP="Flat Frame") for i in range(3)]
    write_sources(flat, raw_flats)
    out = P.stage_export(config, TARGET, include_calibration_frames=True)
    names = zipfile.ZipFile(out).namelist()
    assert sorted(n for n in names if "/frames/" in n) == [
        f"{TARGET}/calibration/flats/{flat.stem}/frames/FLAT_L_{i}.fits" for i in range(3)]
    assert not any(n.endswith(flat.name) for n in names)
    assert P.load_state(paths)["export"]["n_calibration_frames"] == 3
    raw_flats[2].unlink()   # gone since: left out
    out = P.stage_export(config, TARGET, include_calibration_masters=True, include_calibration_frames=True)
    names = zipfile.ZipFile(out).namelist()
    assert sum("/frames/" in n for n in names) == 2
    assert f"{TARGET}/calibration/flats/{flat.stem}/{flat.name}" in names

    # its size, before compression, for the "this is large" question
    info = P.export_size(config, TARGET, include_calibration_masters=True, include_calibration_frames=True)
    assert info["parts"]["raw flats/darks"] == sum(f.stat().st_size for f in raw_flats[:2])
    assert info["parts"]["master flats/darks"] == flat.stat().st_size + dark.stat().st_size
    assert info["bytes"] == sum(info["parts"].values()) and "raw lights" not in info["parts"]
    assert "GB in" in P.size_text(info)
    assert P.warn_size_bytes(config) == 10e9
    assert P.warn_size_bytes({"client_export": {"warn_size_gb": 0}}) == float("inf")

    # the frames rejected in triage: with the kept ones, or apart under rejected/
    out = P.stage_export(config, TARGET, include_raw_lights="kept", include_calibrated_lights="kept",
                         include_rejected=True)
    names = zipfile.ZipFile(out).namelist()
    assert sum(n.startswith(f"{TARGET}/raw_lights/") for n in names) == 8
    assert sum(n.startswith(f"{TARGET}/calibrated_lights/") for n in names) == 8
    assert P.load_state(paths)["export"]["n_rejected"] == 4
    out = P.stage_export(config, TARGET, include_raw_lights="kept", include_calibrated_lights="kept",
                         include_rejected=True, separate_rejected=True)
    names = zipfile.ZipFile(out).namelist()
    rejected_stems = {P.raw_stem(f) for f in paths.rejected_dir.glob("*.fits")}
    assert sum(n.startswith(f"{TARGET}/raw_lights/") for n in names) == 6
    assert sorted(Path(n).stem for n in names if n.startswith(f"{TARGET}/rejected/raw_lights/"))         == sorted(rejected_stems)
    assert sum(n.startswith(f"{TARGET}/rejected/calibrated_lights/") for n in names) == 2
    out = P.stage_export(config, TARGET, include_raw_lights="all", separate_rejected=True)   # "all", split
    names = zipfile.ZipFile(out).namelist()
    assert (sum(n.startswith(f"{TARGET}/raw_lights/") for n in names),
            sum(n.startswith(f"{TARGET}/rejected/raw_lights/") for n in names)) == (6, 2)
    out = P.stage_export(config, TARGET, include_raw_lights="kept")   # not asked for: kept only
    assert not any("rejected/" in n for n in zipfile.ZipFile(out).namelist())
    info = P.export_size(config, TARGET, include_raw_lights="kept", include_rejected=True, separate_rejected=True)
    assert info["parts"]["rejected frames"] > 0

    # frames ASTAP couldn't plate solve are left out by default (raw and calibrated)
    cal = P.calibrated_frames(paths)
    cal[0].with_suffix(".ini").write_text("PLTSOLVD=F" + chr(10))
    cal[1].with_suffix(".ini").write_text("PLTSOLVD=T" + chr(10) + "CRVAL1=10" + chr(10))
    assert P.unsolved_frame_keys(paths) == {P.frame_key(cal[0])}
    out = P.stage_export(config, TARGET, include_raw_lights="all", include_calibrated_lights="all")
    names = zipfile.ZipFile(out).namelist()
    assert sum(n.startswith(f"{TARGET}/calibrated_lights/") for n in names) == 7
    assert sum(n.startswith(f"{TARGET}/raw_lights/") for n in names) == 7
    assert not any(P.raw_stem(cal[0]) in n for n in names if "_lights/" in n)
    assert P.load_state(paths)["export"]["n_unsolved"] == 1
    out = P.stage_export(config, TARGET, include_raw_lights="all", include_calibrated_lights="all", only_solved=False)
    assert sum(n.startswith(f"{TARGET}/calibrated_lights/") for n in zipfile.ZipFile(out).namelist()) == 8


def test_restacking_keeps_the_previous_master(tree, tmp_path):
    config, paths, *_ = tree
    P.stage_register(config, TARGET, reference=P.calibrated_frames(paths)[0], backend=FakeBackend())
    tri = P.stage_triage_send(config, TARGET, deliver=False)
    P.stage_apply_triage(config, TARGET, [_decide(tmp_path, tri["session_id"], [])])

    P.stage_stack(config, TARGET, backend=FakeBackend())
    P.stage_stack(config, TARGET, backend=FakeBackend())
    assert len(list((paths.master_dir / "superseded").iterdir())) == 1


def test_each_stack_keeps_its_pixinsight_log_and_asks_for_rejection_maps(tree, tmp_path):
    from skystack import ledger

    config, paths, *_ = tree
    P.stage_register(config, TARGET, reference=P.calibrated_frames(paths)[0], backend=FakeBackend())
    tri = P.stage_triage_send(config, TARGET, deliver=False)
    P.stage_apply_triage(config, TARGET, [_decide(tmp_path, tri["session_id"], [])])
    backend = FakeBackend()
    results = P.stage_stack(config, TARGET, backend=backend)
    assert all(g["rejection_maps"] for g in backend.integrations)
    assert all(g["range_low"] == P.RANGE_LOW for g in backend.integrations)   # just above 0, not 0
    logs = ledger.console_logs(paths)
    assert logs and all(p.parent == paths.logs_dir / "stacks" for p in logs)
    ok = [r for r in results if r.get("status") == "ok"]
    assert {Path(r["console_log"]) for r in ok} == set(logs)
    assert not (paths.master_dir / "stacking").exists()          # staging cleaned up, logs moved out
    recipe = next(iter(ledger.latest_stack_logs(paths).values()))
    assert ledger.rejection_total(recipe["result"]["console_log"]) == "0.677% (0.008% low + 0.669% high)"

    assert ledger.delete_console_logs(paths, [logs[0]])[0] == 1
    assert ledger.delete_console_logs(paths, [paths.logs_dir / "decisions.json"])[0] == 0   # never anything else
    assert ledger.delete_console_logs(paths)[0] == len(logs) - 1 and not ledger.console_logs(paths)
    assert ledger.latest_stack_logs(paths)                       # the recipes stay
    assert ledger.rejection_total(recipe["result"]["console_log"]) is None   # gone: nothing to show

    off = {**config, "stacking": {**(config.get("stacking") or {}), "rejection_maps": False}}
    backend = FakeBackend()
    P.stage_stack(off, TARGET, backend=backend)
    assert not any(g["rejection_maps"] for g in backend.integrations)


def test_range_low_setting():
    assert P.range_low({}) == P.RANGE_LOW and P.range_low({"range_low": 0}) == 0.0
    assert P.range_low({"range_low": 1e-5}) == 1e-5
    with pytest.raises(ValueError):
        P.range_low({"range_low": 0.5})


def test_a_target_set_to_keep_no_earlier_stacks_removes_them_after_each_stack(tree, tmp_path):
    config, paths, *_ = tree
    config = {**config, "stacking": {**(config.get("stacking") or {}), "remove_superseded_permanently": True}}
    P.stage_register(config, TARGET, reference=P.calibrated_frames(paths)[0], backend=FakeBackend())
    tri = P.stage_triage_send(config, TARGET, deliver=False)
    P.stage_apply_triage(config, TARGET, [_decide(tmp_path, tri["session_id"], [])])
    P.save_state(paths, {**P.load_state(paths), "keep_superseded": 0})
    P.stage_stack(config, TARGET, backend=FakeBackend())
    P.stage_stack(config, TARGET, backend=FakeBackend())
    assert not (paths.master_dir / "superseded").exists() and P.stacked_masters(paths)
    assert (paths.logs_dir / "removed_stacks.json").exists()


def test_nothing_big_enough_to_stack_is_an_error(tree, tmp_path):
    config, paths, *_ = tree
    config = {**config, "stacking": {"min_frames": 50}}
    P.stage_register(config, TARGET, reference=P.calibrated_frames(paths)[0], backend=FakeBackend())
    tri = P.stage_triage_send(config, TARGET, deliver=False)
    P.stage_apply_triage(config, TARGET, [_decide(tmp_path, tri["session_id"], [])])
    with pytest.raises(RuntimeError, match="Nothing to stack.*FILTER-L: 8"):
        P.stage_stack(config, TARGET, backend=FakeBackend())


def test_min_frames_cannot_go_below_what_pixinsight_needs(tree, tmp_path):
    config, paths, *_ = tree
    config = {**config, "stacking": {"min_frames": 1}}
    P.stage_register(config, TARGET, reference=P.calibrated_frames(paths)[0], backend=FakeBackend())
    tri = P.stage_triage_send(config, TARGET, deliver=False)
    discard = [f.relative_to(paths.root).as_posix() for f in P.pending_registered_frames(paths)[2:]]
    P.stage_apply_triage(config, TARGET, [_decide(tmp_path, tri["session_id"], discard)])   # 2 kept
    with pytest.raises(RuntimeError, match="fewer than 3 kept frames"):
        P.stage_stack(config, TARGET, backend=FakeBackend())


def test_calibration_masters_only_for_matching_dates(tree):
    config, paths, flat, dark = tree
    raws = sorted((paths.light_dir / "2025-01-05").rglob("*.fits"))
    assert calibration_masters_for(raws, paths.calibrated_dir / "calibration_log.json") == {flat, dark}
    assert calibration_masters_for(raws, paths.calibrated_dir / "missing.json") == set()


def test_changed_reference_re_registers_everything_and_keeps_triage(tree, tmp_path):
    """Frames registered against an older reference must not be mixed with new ones."""
    config, paths, *_ = tree
    first, second = P.calibrated_frames(paths)[0], P.calibrated_frames(paths)[1]
    P.stage_reference(config, TARGET, reference_frame=first.name)
    assert P.stage_register(config, TARGET, backend=FakeBackend())["registered"] == 8
    tri = P.stage_triage_send(config, TARGET, deliver=False)
    reject = P.pending_registered_frames(paths)[0].relative_to(paths.root).as_posix()
    P.stage_apply_triage(config, TARGET, [_decide(tmp_path, tri["session_id"], [reject])])
    kept_before = sorted(p.name for p in paths.blinked_dir.glob("*.fits"))

    # same reference again: nothing to do
    P.stage_reference(config, TARGET, reference_frame=first.name)
    assert P.stage_register(config, TARGET, backend=FakeBackend())["registered"] == 0

    # a different reference: everything is registered again, triaged frames stay where they were
    P.stage_reference(config, TARGET, reference_frame=second.name)
    info = P.stage_register(config, TARGET, backend=FakeBackend())
    assert (info["registered"], info["replaced_triaged"], info["forced"]) == (8, 8, True)
    assert sorted(p.name for p in paths.blinked_dir.glob("*.fits")) == kept_before
    assert len(list(paths.rejected_dir.glob("*.fits"))) == 1
    assert P.pending_registered_frames(paths) == []          # no duplicates left in registered/
    assert P.stage_register(config, TARGET, backend=FakeBackend())["registered"] == 0


# ---- redo from scratch ---------------------------------------------------------------

def _masters_report(ok=True, missing=(), gone=()):
    return {"lights": 8, "masters": {"m.xisf": 8}, "missing": list(missing), "gone": list(gone),
            "previous_gone": [], "ok": ok}


def test_redo_preflight_blocks_when_a_light_would_lose_its_master(tree, monkeypatch):
    import calibrate_images

    config, paths, *_ = tree
    monkeypatch.setattr(calibrate_images, "check_masters_for_target", lambda t: _masters_report(
        ok=False, missing=[{"light": "x.fits", "need": "flat", "filter": "L", "exptime": 300, "night": "2025-01-01"}]))
    report = P.redo_preflight(config, TARGET)
    assert not report["ok"] and "1 light(s) would get no master: flat for L 300s" in report["blocking"][0]

    monkeypatch.setattr(calibrate_images, "check_masters_for_target",
                        lambda t: _masters_report(ok=False, gone=["D:/MASTERS/FLAT/masterFlat_L.xisf"]))
    assert "masterFlat_L.xisf" in P.redo_preflight(config, TARGET)["blocking"][0]


def test_redo_clears_registration_and_moves_masters_aside(tree, tmp_path, monkeypatch):
    import calibrate_images

    config, paths, *_ = tree
    monkeypatch.setattr(calibrate_images, "check_masters_for_target", lambda t: _masters_report())
    reference = P.calibrated_frames(paths)[0]
    P.stage_register(config, TARGET, reference=reference, backend=FakeBackend())
    tri = P.stage_triage_send(config, TARGET, deliver=False)
    P.stage_apply_triage(config, TARGET, [_decide(tmp_path, tri["session_id"], [])])
    P.stage_stack(config, TARGET, backend=FakeBackend())

    report = P.redo_preflight(config, TARGET)
    assert report["ok"] and report["remove"]["blinked_dir"] == 16 and report["move_aside"]["master_dir"] == 1   # 8 frames + their .xdrz

    info = P.clear_registration(config, TARGET)
    assert info["removed"] >= 8 and info["moved_aside"] == 1
    assert not paths.blinked_dir.exists() and not paths.registered_dir.exists()
    assert P.stacked_masters(paths) == [] and len(list(Path(info["aside_dir"]).iterdir())) == 1
    assert "triage" not in P.load_state(paths) and len(P.calibrated_frames(paths)) == 8


def _stacked_once(config, paths, tmp_path):
    P.stage_register(config, TARGET, reference=P.calibrated_frames(paths)[0], backend=FakeBackend())
    tri = P.stage_triage_send(config, TARGET, deliver=False)
    rejected = [p.relative_to(paths.root).as_posix() for p in P.pending_registered_frames(paths)[:2]]
    P.stage_apply_triage(config, TARGET, [_decide(tmp_path, tri["session_id"], rejected)])   # 6 kept
    P.stage_stack(config, TARGET, backend=FakeBackend())
    return paths.master_dir / "masterLight_BIN-1_EXPOSURE-300.00s_FILTER-L.xisf"


def test_a_failed_stack_leaves_the_current_masters(tree, tmp_path):
    config, paths, *_ = tree
    master = _stacked_once(config, paths, tmp_path)
    before = master.read_bytes()

    class Broken(FakeBackend):
        def integrate(self, groups, work_dir, **params):
            raise RuntimeError("PixInsight went away")

    with pytest.raises(RuntimeError, match="went away"):
        P.stage_stack(config, TARGET, backend=Broken())
    assert master.read_bytes() == before
    assert not (paths.master_dir / "superseded").exists()


def test_an_earlier_dataset_exports_with_the_frames_it_was_stacked_from(tree, tmp_path):
    import os
    from datetime import datetime, timedelta

    from skystack import datasets
    from skystack.ledger import stack_log_dir

    config, paths, *_ = tree
    master = _stacked_once(config, paths, tmp_path)
    earlier = datetime.now() - timedelta(days=1)   # as if stacked yesterday
    os.utime(master, (earlier.timestamp(), earlier.timestamp()))
    (log,) = stack_log_dir(paths).glob("*.json")
    log.rename(log.with_name(f"{earlier:%Y%m%d-%H%M%S}_{master.stem}.json"))

    P.stage_stack(config, TARGET, backend=FakeBackend())
    import shutil
    shutil.rmtree(paths.blinked_dir)   # the export's frames must come from the dataset's stack log

    (d,) = datasets.superseded_datasets(paths)
    assert [m["name"] for m in d["masters"]] == [master.name] and len(d["frames"]) == 6
    assert "6 frames" in datasets.label(d)

    out = P.stage_export(config, TARGET, include_raw_lights="kept", dataset=d["id"])
    assert out.name == f"{TARGET}_{earlier:%Y%m%d}_dataset-{d['id']}.zip"
    assert out.parent.name == f"{earlier:%Y%m%d}_superseded"
    names = zipfile.ZipFile(out).namelist()
    assert f"{TARGET}/masters/{TARGET}_L_300s.xisf" in names   # clean name   # under its own name, not the superseded one
    assert sum(n.startswith(f"{TARGET}/raw_lights/") for n in names) == 6
    summary = zipfile.ZipFile(out).read(f"{TARGET}/integration_summary.csv").decode()
    assert ",6," in summary
    state = P.load_state(paths)
    assert state["export_dataset"]["dataset"] == d["id"] and "export" not in state
    with pytest.raises(ValueError, match="No superseded dataset"):
        P.stage_export(config, TARGET, dataset="nope")


def test_each_export_gets_its_own_folder_and_older_ones_become_superseded(tree, tmp_path):
    import os
    from datetime import datetime, timedelta

    config, paths, *_ = tree
    master = _stacked_once(config, paths, tmp_path)
    earlier = datetime.now() - timedelta(days=2)
    os.utime(master, (earlier.timestamp(), earlier.timestamp()))
    first = P.stage_export(config, TARGET)
    assert first.parent.name == f"{earlier:%Y%m%d}_recent"
    assert P.stage_export(config, TARGET).parent == first.parent   # same masters: same folder
    (first.parent / f"{first.stem}_preview.jpg").write_bytes(b"old thumb")

    P.stage_stack(config, TARGET, backend=FakeBackend())          # new masters, made today
    second = P.stage_export(config, TARGET)
    assert second.parent.name == f"{datetime.now():%Y%m%d}_recent"
    old = second.parent.parent / f"{earlier:%Y%m%d}_superseded"
    assert not first.parent.exists() and (old / first.name).exists()
    assert (old / f"{first.stem}_preview.jpg").read_bytes() == b"old thumb"   # its own preview kept


def test_export_after_stack_only_for_client_targets_by_default(monkeypatch):
    monkeypatch.setattr(P, "is_client_target", lambda config, target: target == "Client")
    assert P.is_export_after_stack({}, "Client")
    assert not P.is_export_after_stack({}, "Own")
    assert P.is_export_after_stack({"client_export": {"after_stack": True}}, "Own")


def test_a_stack_records_its_frames_calibrated_without_a_dark(tree, tmp_path):
    import calibrate_images

    config, paths, *_ = tree
    cal = P.calibrated_frames(paths)
    calibrate_images.save_no_dark(paths.calibrated_dir, {P.frame_key(cal[1]): {"light": "x", "need": "dark"}})
    P.stage_register(config, TARGET, reference=cal[0], backend=FakeBackend())
    tri = P.stage_triage_send(config, TARGET, deliver=False)
    P.stage_apply_triage(config, TARGET, [_decide(tmp_path, tri["session_id"], [])])
    results = P.stage_stack(config, TARGET, backend=FakeBackend())

    flagged = [r for r in results if r.get("no_dark_frames")]
    assert len(flagged) == 1 and flagged[0]["no_dark_frames"] == [P.frame_key(cal[1])]
    status = P.dark_status(config, TARGET)
    assert status["stacks"][0]["no_dark"] == 1 and status["waiting"] == 0
    calibrate_images.save_no_dark(paths.calibrated_dir, {})                 # recalibrated with a dark since
    assert P.dark_status(config, TARGET)["stacks"][0]["fixed"] == 1
