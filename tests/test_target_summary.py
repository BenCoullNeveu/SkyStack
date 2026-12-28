"""Dashboard overviews: per-filter counts and integration times, the latest
session date, master previews, and copying masters to a personal folder."""
from __future__ import annotations

import json
import os
from pathlib import Path
from datetime import date

import pytest

from skystack import jobs
from skystack import pipeline as P
from skystack import target_summary as T
from tests.backends.fake_backend import FakeBackend
from tests.test_pipeline import TARGET, _decide, tree  # noqa: F401  (fixture)


def test_names_parse():
    from pathlib import Path
    assert T.filter_of(Path("LIGHT_O_CTB 1_600.00s_0.00C_gain100_0007__19082026_c_r.xisf")) == "O"
    assert T.master_filter_exposure(Path("masterLight_BIN-1_EXPOSURE-300.00s_FILTER-H.xisf")) == ("H", 300.0)
    assert T.master_filter_exposure(Path("masterLight_BIN-1_6248x4176_EXPOSURE-600.00s_FILTER-Ha_mono.xisf")) == ("Ha", 600.0)


def test_per_filter_summary_follows_frames_through_the_pipeline(tree, tmp_path):
    config, paths, *_ = tree
    rows = {r["Filter"]: r for r in T.per_filter_summary(config, TARGET)}
    assert (rows["L"]["Lights"], rows["L"]["Calibrated"], rows["L"]["Registered"], rows["L"]["Masters"]) == (8, 8, 0, 0)

    P.stage_register(config, TARGET, reference=P.calibrated_frames(paths)[0], backend=FakeBackend())
    tri = P.stage_triage_send(config, TARGET, deliver=False)
    reject = P.pending_registered_frames(paths)[0].relative_to(paths.root).as_posix()
    P.stage_apply_triage(config, TARGET, [_decide(tmp_path, tri["session_id"], [reject])])
    P.stage_stack(config, TARGET, backend=FakeBackend())

    (row,) = T.per_filter_summary(config, TARGET)
    assert (row["Registered"], row["Kept"], row["Rejected"], row["Waiting for triage"], row["Masters"]) == (8, 7, 1, 0, 1)
    assert row["Integration"] == "35m (7 × 300 s)" and row["Total integration"] == "35m"

    # a deleted reject: still counted as calibrated, no longer as registered
    next(paths.rejected_dir.glob("*.fits")).unlink()
    (row,) = T.per_filter_summary(config, TARGET)
    assert (row["Calibrated"], row["Registered"]) == (8, 7)


def test_latest_session(tmp_path):
    (tmp_path / "2025-01-01").mkdir()
    (tmp_path / "2026-08-19_ID0562").mkdir()
    odd = tmp_path / "misc"
    odd.mkdir()
    os.utime(odd, (0, 0))
    assert T.latest_session(tmp_path) == date(2026, 8, 19)
    assert T.latest_session(tmp_path / "nope") is None


def test_master_previews_are_made_and_reused(tree, tmp_path, monkeypatch):
    import QuickBlink
    import numpy as np
    from PIL import Image

    config, paths, *_ = tree
    paths.master_dir.mkdir(parents=True)
    master = paths.master_dir / "masterLight_BIN-1_EXPOSURE-300.00s_FILTER-L.xisf"
    master.write_bytes(b"x")
    monkeypatch.setattr(QuickBlink, "load_image", lambda p: np.random.default_rng(0).random((60, 90)).astype(np.float32))

    assert T.master_previews(paths) == {master: None}
    made = T.make_master_previews(paths, size=40)
    assert made == [T.preview_path(master)] and Image.open(made[0]).size[0] <= 40
    assert T.make_master_previews(paths) == []           # up to date: not redone


def test_share_masters_copies_xisf_once(tree, tmp_path):
    config, paths, *_ = tree
    paths.master_dir.mkdir(parents=True)
    (paths.master_dir / "masterLight_BIN-1_EXPOSURE-300.00s_FILTER-L.xisf").write_bytes(b"master")
    with pytest.raises(RuntimeError, match="personal_share_dir"):
        T.share_masters(config, TARGET)
    config = {**config, "personal_share_dir": str(tmp_path / "TO PROCESS")}

    first = T.share_masters(config, TARGET)
    second = T.share_masters(config, TARGET)

    assert first["copied"] == ["masterLight_BIN-1_EXPOSURE-300.00s_FILTER-L.xisf"] and second["copied"] == []
    assert (tmp_path / "TO PROCESS" / TARGET / "masterLight_BIN-1_EXPOSURE-300.00s_FILTER-L.xisf").read_bytes() == b"master"


def test_run_skip_flags_argv():
    assert jobs.pipeline_argv("run", "M 31", skip_calibrate=True, skip_register=True, triage_scope="all") == [
        "run", "-t", "M 31", "--skip-calibrate", "--skip-register", "--triage-scope", "all"]
    assert jobs.pipeline_argv("share-masters", "M 31", processed=True) == ["share-masters", "-t", "M 31", "--processed"]


def test_share_masters_keeps_corrected_masters_apart(tree, tmp_path):
    config, paths, *_ = tree
    name = "masterLight_BIN-1_EXPOSURE-300.00s_FILTER-L.xisf"
    paths.master_dir.mkdir(parents=True)
    paths.processed_dir.mkdir(parents=True)
    (paths.master_dir / name).write_bytes(b"master")
    (paths.processed_dir / name).write_bytes(b"corrected")     # same name, e.g. a manual deconvolution
    config = {**config, "personal_share_dir": str(tmp_path / "TO PROCESS")}

    info = T.share_masters(config, TARGET, include_processed=True)

    dest = tmp_path / "TO PROCESS" / TARGET
    assert sorted(info["copied"]) == [name, f"processed/{name}"]
    assert (dest / name).read_bytes() == b"master" and (dest / "processed" / name).read_bytes() == b"corrected"


def test_share_masters_writes_the_integration_summary(tree, tmp_path):
    config, paths, *_ = tree
    P.stage_register(config, TARGET, reference=P.calibrated_frames(paths)[0], backend=FakeBackend())
    tri = P.stage_triage_send(config, TARGET, deliver=False)
    P.stage_apply_triage(config, TARGET, [_decide(tmp_path, tri["session_id"], [])])
    P.stage_stack(config, TARGET, backend=FakeBackend(), options=P.stack_options(config, drizzle=True))
    config = {**config, "personal_share_dir": str(tmp_path / "TO PROCESS")}

    info = T.share_masters(config, TARGET)

    lines = Path(info["summary"]).read_text().splitlines()
    assert Path(info["summary"]).name == f"{TARGET}_integration_summary.csv"
    assert lines[0] == "FILTER,EXPOSURE,BINNING,REJECTION METHOD,NUM FRAMES,INT TIME (HRS),DATE CREATED"
    assert lines[1].startswith("L,300.00s,1,Winsorized Sigma Clipping,8,0.67,")   # 8 frames
    assert "# TOTAL INTEGRATION TIME: 40m" in lines
    assert any(l.startswith("# Drizzled master (2.0x, square kernel) of the same 8 frames:") for l in lines)


def test_summary_falls_back_to_wbpp_logs(tree, tmp_path):
    config, paths, *_ = tree
    (paths.root / "logs").mkdir(parents=True)
    (paths.root / "logs" / "20260429031051.log").write_text(
        "******************** IMAGE INTEGRATION ********************\n"
        "[2026-04-29 03:11:15] Group of 108 Light frames (91 active)\n"
        "[2026-04-29 03:11:15] BINNING  : 1\n"
        "[2026-04-29 03:11:15] Filter   : H\n"
        "[2026-04-29 03:11:15] Exposure : 600.00s\n"
        "[2026-04-29 03:11:15] Rejection method auto-selected: Linear Fit Clipping\n")
    out = T.write_integration_summary(paths, tmp_path, TARGET)
    assert "H,600.00s,1,Linear Fit Clipping,91,15.17,2026-04-29" in out.read_text()
    assert T.write_integration_summary(P.TargetPaths.from_config(config, "Nothing"), tmp_path, "Nothing") is None


def test_drizzled_and_autocropped_copies_are_one_integration(tmp_path):
    from pathlib import Path as _P
    wbpp = "masterLight_BIN-1_6248x4176_EXPOSURE-300.00s_FILTER-B_mono"
    assert T.canonical_master_stem(wbpp + "_drizzle_2x") == wbpp
    assert T.canonical_master_stem(wbpp + "_drizzle_2x_autocrop") == wbpp
    assert T.canonical_master_stem("masterLight_L_300s_drizzle2x") == "masterLight_L_300s"     # SkyStack's
    assert not T.is_variant(_P(wbpp + ".xisf")) and T.is_variant(_P(wbpp + "_drizzle_2x.xisf"))
    plain, dz = _P(wbpp + ".xisf"), _P(wbpp + "_drizzle_2x.xisf")
    only_dz = _P("masterLight_BIN-1_EXPOSURE-600.00s_FILTER-H_mono_drizzle_2x.xisf")
    # two angles of one filter are separate integrations: both stay
    a1, a2 = _P("masterLight_FILTER-L_ANGLE-10.xisf"), _P("masterLight_FILTER-L_ANGLE-190.xisf")
    assert T.primary_masters([dz, plain, only_dz, a1, a2]) == sorted([plain, only_dz, a1, a2], key=lambda m: m.name)


def test_per_filter_counts_a_drizzled_copy_once(tree):
    config, paths, *_ = tree
    paths.master_dir.mkdir(parents=True)
    name = "masterLight_BIN-1_EXPOSURE-300.00s_FILTER-L"
    for stem in (name, name + "_drizzle_2x"):
        (paths.master_dir / f"{stem}.xisf").write_bytes(b"m")
    (paths.root / "integration_summary.json").write_text(json.dumps([{
        "status": "ok", "output_path": str(paths.master_dir / f"{name}.xisf"),
        "drizzle_path": str(paths.master_dir / f"{name}_drizzle_2x.xisf"), "n_frames": 12, "exptime": 300.0}]))
    (row,) = [r for r in T.per_filter_summary(config, TARGET) if r["Filter"] == "L"]
    assert row["Masters"] == 1 and row["Total integration"] == "1h" and "+ 1 drizzled copy" in row["Integration"]
    assert [m.name for m in T.master_previews(paths)] == [f"{name}.xisf"]


def test_share_masters_can_copy_frames_and_calibration_masters(tree, tmp_path):
    config, paths, *_ = tree
    P.stage_register(config, TARGET, reference=P.calibrated_frames(paths)[0], backend=FakeBackend())
    tri = P.stage_triage_send(config, TARGET, deliver=False)
    pending = P.pending_registered_frames(paths)
    P.stage_apply_triage(config, TARGET, [_decide(tmp_path, tri["session_id"],
                                                  [pending[0].relative_to(paths.root).as_posix()])])
    P.stage_stack(config, TARGET, backend=FakeBackend())
    config = {**config, "personal_share_dir": str(tmp_path / "TO PROCESS")}

    info = T.share_masters(config, TARGET, include_raw_lights="all", include_calibrated_lights="kept",
                           include_calibration_masters=True)

    assert (info["n_raw"], info["n_calibrated"], info["n_calibration_masters"]) == (8, 7, 2)
    dest = tmp_path / "TO PROCESS" / TARGET
    assert len([p for p in (dest / "raw_lights").rglob("*") if p.is_file()]) == 8
    assert len([p for p in (dest / "calibrated_lights").rglob("*") if p.is_file()]) == 7
    assert any((dest / "calibration" / "flats").rglob("*.xisf"))
    assert any((dest / "calibration" / "darks").rglob("*.xisf"))
    argv = jobs.pipeline_argv("share-masters", "M 31", raw_lights="kept", calibrated_lights="all",
                              with_calibration=True, processed=False)
    assert argv == ["share-masters", "-t", "M 31", "--raw-lights", "kept", "--calibrated-lights", "all",
                    "--with-calibration"]


def test_colour_images_go_in_the_zip_and_the_dropbox_copy(tree, tmp_path):
    config, paths, *_ = tree
    P.stage_register(config, TARGET, reference=P.calibrated_frames(paths)[0], backend=FakeBackend())
    tri = P.stage_triage_send(config, TARGET, deliver=False)
    P.stage_apply_triage(config, TARGET, [_decide(tmp_path, tri["session_id"], [])])
    P.stage_stack(config, TARGET, backend=FakeBackend())
    colour = paths.processed_dir / "color"
    colour.mkdir(parents=True)
    (colour / f"{TARGET}_LRGB.jpg").write_bytes(b"jpg")
    (colour / f"{TARGET}_LRGB.xisf").write_bytes(b"xisf")
    (colour / f"{TARGET}_RGB.jpg").write_bytes(b"jpg")          # no XISF kept for this one

    import zipfile
    names = zipfile.ZipFile(P.stage_export(config, TARGET)).namelist()     # on by default
    assert sorted(n for n in names if "/color/" in n) == [
        f"{TARGET}/color/{TARGET}_LRGB.jpg", f"{TARGET}/color/{TARGET}_LRGB.xisf", f"{TARGET}/color/{TARGET}_RGB.jpg"]
    out = P.stage_export(config, TARGET, include_color=False)
    assert not any("/color/" in n for n in zipfile.ZipFile(out).namelist())
    thumb = out.with_name(f"{out.stem}_preview.jpg")                       # unzipped, next to the zip
    assert thumb.exists() and P.load_state(paths)["export"]["preview"] == str(thumb)
    (colour / f"{TARGET}_LRGB.jpg").write_bytes(b"lrgb")
    P.stage_export(config, TARGET)
    assert thumb.read_bytes() == b"lrgb"                                   # auto: LRGB before RGB
    P.stage_export(config, TARGET, preview="RGB")
    assert thumb.read_bytes() == b"jpg"
    P.stage_export(config, TARGET, preview="none")
    assert not thumb.exists() and P.load_state(paths)["export"]["preview"] is None
    assert jobs.pipeline_argv("finish", "M 31", decisions=["d"], preview="LRGB")[-3:-1] == ["--preview", "LRGB"]

    config = {**config, "personal_share_dir": str(tmp_path / "TO PROCESS")}
    assert T.share_masters(config, TARGET)["n_color"] == 0                  # off by default here
    info = T.share_masters(config, TARGET, include_color=True)
    assert info["n_color"] == 3 and (tmp_path / "TO PROCESS" / TARGET / "color" / f"{TARGET}_LRGB.xisf").exists()
    assert jobs.pipeline_argv("export", "M 31", color_images=False)[-1] == "--no-color-images"
    assert jobs.pipeline_argv("share-masters", "M 31", color_images=True)[-1] == "--color-images"


def test_integration_time_reads_as_hours_and_minutes():
    from skystack.client_export import format_hours

    assert [format_hours(h) for h in (1.5, 2, 0.75, 1 + 5 / 60, 0, None, 10.999)] == [
        "1h30m", "2h", "45m", "1h05m", "0m", "0m", "11h"]


def test_summary_splits_a_filter_by_exposure_and_totals_hours(tmp_path, monkeypatch):
    import pandas as pd

    lights = [tmp_path / f"LIGHT_L_T_{e}s_0.00C_gain100_{i:04d}.fits" for e, i in
              [("120.00", 1), ("120.00", 2), ("300.00", 3)]] + [tmp_path / "LIGHT_R_T_300.00s_0.00C_0001.fits"]
    monkeypatch.setattr(T.P, "_images_under", lambda d, exclude_dirs=(): lights if d == "L" else [])
    monkeypatch.setattr(T.P, "calibrated_frames", lambda p: [])
    monkeypatch.setattr(T.P, "pending_registered_frames", lambda p: [])
    monkeypatch.setattr(T.P.TargetPaths, "from_config", staticmethod(lambda c, t: type(
        "Paths", (), {"light_dir": "L", "blinked_dir": "B", "rejected_dir": "R"})()))
    m = lambda f, e, h: {"master": f"m{f}{e}", "filter": f, "exptime": e, "n_frames": 1, "hours": h,  # noqa: E731
                         "approximate": False}
    monkeypatch.setattr(T, "master_integrations",
                        lambda p: [m("L", 120.0, 1.0), m("L", 300.0, 1 + 1 / 3), m("R", 300.0, 2.25)])
    monkeypatch.setattr(T, "primary_masters", lambda ms: ms)

    rows = T.per_filter_summary({}, "T")

    assert [(r["Exposure"], r["Filter"]) for r in rows] == [("120 s", "L"), ("300 s", "L"), ("300 s", "R")]
    assert [r["Lights"] for r in rows] == [2, 1, 1]
    assert [r["Total integration"] for r in rows] == ["1h", "1h20m", "2h15m"]
    assert T.format_hours(sum(r["_hours"] for r in rows)) == "4h35m"
