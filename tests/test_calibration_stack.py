"""Calibration masters: a batch PixInsight can't integrate is reported, the others still made."""
from datetime import datetime
from pathlib import Path

import pytest

import stack_calibration_frames as scf


def test_small_batches_are_reported_after_the_others(monkeypatch, tmp_path):
    """Flats: under flat_min_frames (5); darks: under PixInsight's 3."""
    made = []

    def fake_stack(files, out, instance=None):
        made.append((len(files), out.name))
        out.write_bytes(b"m")

    monkeypatch.setattr(scf, "stack_with_pixinsight", fake_stack)
    monkeypatch.setattr(scf, "read_image_header_info", lambda f, fmt="auto": {})
    monkeypatch.setattr(scf, "write_header_info", lambda *a, **k: None)

    def frames(name, n, day):
        d = tmp_path / name
        d.mkdir()
        out = []
        for i in range(n):
            f = d / f"{i}.fits"
            f.write_bytes(b"x")
            out.append((f, datetime(2026, 11, day)))
        return out

    monkeypatch.setitem(scf.config, "flat_min_frames", 5)
    monkeypatch.setattr(scf, "FLAT_DARK_MODE", "off")
    groups = {(("FILTER", "Ha"),): frames("ha", 5, 1), (("FILTER", "O"),): frames("o", 4, 2)}
    with pytest.raises(RuntimeError, match=r"1 flat batch.*fewer than 5.*remove-small-flats.*4 frame\(s\)"):
        scf.stack(groups, tmp_path / "out", "flat", {"FILTER": (str, "")}, instance=-1, update_index=False)
    assert made == [(5, "masterFlat_Ha__01112026.xisf")]
    assert len(list((tmp_path / "o").glob("*.fits"))) == 4   # left where they were

    made.clear()
    groups = {(("EXPTIME", 300),): frames("d3", 3, 3), (("EXPTIME", 600),): frames("d2", 2, 4)}
    with pytest.raises(RuntimeError, match=r"1 dark batch.*fewer than 3.*2 frame\(s\)"):
        scf.stack(groups, tmp_path / "out", "dark", {"EXPTIME": (int, "s")}, instance=-1, update_index=False)
    assert made == [(3, "masterDark_300s__03112026.xisf")]


def test_masters_stage_indexes_what_was_made_then_raises(monkeypatch):
    import subprocess
    from skystack import pipeline as P

    ran = []

    def fake_run(name):
        ran.append(name)
        if name == "stack_flats.py":
            raise subprocess.CalledProcessError(1, name)

    monkeypatch.setattr(P, "_run_script", fake_run)
    with pytest.raises(RuntimeError, match="stack_flats.py"):
        P.stage_masters({"master_index": "parquet", "create_index_files": True})
    assert ran == ["stack_darks.py", "stack_flats.py", "create_master_index_parquets.py"]


def test_flats_with_no_light_are_set_aside_not_stacked(monkeypatch, tmp_path):
    """The panel off: flats at the bias level (~84 ADU) would make a master that divides the
    lights by read noise. They go to EMPTY/ and the run reports it; good flats are stacked."""
    import numpy as np
    from astropy.io import fits

    made = []

    def fake_stack(files, out, instance=None):
        made.append(out.name)
        out.write_bytes(b"m")

    monkeypatch.setattr(scf, "stack_with_pixinsight", fake_stack)
    monkeypatch.setattr(scf, "read_image_header_info", lambda f, fmt="auto": {})
    monkeypatch.setattr(scf, "write_header_info", lambda *a, **k: None)

    def flats(name, level, day):
        d = tmp_path / name / "G"
        d.mkdir(parents=True)
        out = []
        for i in range(5):
            f = d / f"FLAT_G_{i}.fits"
            fits.writeto(f, np.full((64, 64), level, np.uint16))
            out.append((f, datetime(2026, 12, day)))
        return out

    groups = {(("FILTER", "G"), ("date", "dark")): flats("dark", 84, 6),
              (("FILTER", "G"), ("date", "lit")): flats("lit", 28000, 7)}
    with pytest.raises(RuntimeError, match=r"1 flat batch.*no light.*~84 ADU"):
        scf.stack(groups, tmp_path / "out", "flat", {"FILTER": (str, "")}, instance=-1, update_index=False)
    assert made == ["masterFlat_G__07122026.xisf"]
    assert len(list((tmp_path / "dark" / "G" / scf.EMPTY_DIR).glob("*.fits"))) == 5
    assert not list((tmp_path / "dark" / "G").glob("*.fits"))
    assert scf.group_by_settings(tmp_path / "dark", ["FILTER"]) == {}   # never picked up again


def _darks(*rows):
    """Master dark index rows: (name, gain, offset, exptime, set temp, night)."""
    import pandas as pd
    return [{"path": f"D:/MASTERS/DARK/{n}", "fmt": "xisf", "gain": g, "offset": o, "exptime": e, "temp": t,
             "date": pd.Timestamp(d)} for n, g, o, e, t, d in rows]


def test_a_flat_batch_takes_the_closest_matching_short_master_dark():
    from datetime import date

    from skystack import flat_darks as FD

    index = _darks(("a.xisf", 100, 8, 1.0, -10.0, "2026-12-01"),
                   ("b.xisf", 100, 8, 1.01, 20.0, "2026-12-07"),     # closer, but warm
                   ("c.xisf", 100, 8, 1.0, -10.0, "2026-12-05"),     # same temp, closest of those
                   ("d.xisf", 0, 8, 1.0, -10.0, "2026-12-07"),       # other gain
                   ("e.xisf", 100, 8, 2.0, -10.0, "2026-12-07"),     # other exposure
                   ("f.xisf", 100, 30, 1.0, -10.0, "2026-12-07"))    # other offset
    cfg = {}
    info = {"GAIN": 100, "OFFSET": 8, "EXPTIME": 1.0, "SET-TEMP": -10.0}
    assert FD.find_dark(cfg, info, date(2026, 12, 7), index=index).name == "c.xisf"
    assert FD.find_dark(cfg, {**info, "SET-TEMP": 20.0}, date(2026, 12, 7), index=index).name == "b.xisf"
    assert FD.find_dark(cfg, info, date(2027, 3, 1), index=index) is None              # none within 30 days
    assert FD.find_dark({"flat_dark_search_days": None}, info, date(2027, 3, 1), index=index).name == "c.xisf"
    assert FD.find_dark(cfg, {**info, "GAIN": 50}, date(2026, 12, 7), index=index) is None


def test_only_short_darks_are_darks_for_flats(monkeypatch, tmp_path):
    from skystack import flat_darks as FD
    from skystack_db import SkyStackDatabase

    folder = tmp_path / "DARK"
    folder.mkdir()
    rows = {"masterDark_1s_-10C_100gain__07122026.xisf": 1.0, "masterDark_300s_-10C_100gain__07122026.xisf": 300.0}
    for n in rows:
        (folder / n).write_bytes(b"m")
    monkeypatch.undo()   # the real dark_index

    import pandas as pd

    def frame(self, kind, master_dir=None):
        return pd.DataFrame(_darks(*[(n, 100, 8, e, -10.0, "2026-12-07") for n, e in rows.items()]))
    monkeypatch.setattr(SkyStackDatabase, "sync_master_calibrations", lambda self, d, k: {})
    monkeypatch.setattr(SkyStackDatabase, "master_calibrations_frame", frame)
    got = FD.dark_index({"dark_master_output": str(folder), "flat_dark_max_exptime": 30}, db_path=tmp_path / "s.db")
    assert [Path(r["path"]).name for r in got] == ["masterDark_1s_-10C_100gain__07122026.xisf"]


def test_the_flats_setting_and_a_targets_own():
    from skystack import flat_darks as FD

    assert FD.mode({}) == "auto" and FD.mode({"flats_use_darks": False}) == "off"
    assert FD.mode({"flats_use_darks": "required"}) == "required"
    assert FD.mode({"flats_use_darks": "required"}, {"flats_use_darks": "no"}) == "off"
    assert FD.mode({"flats_use_darks": "off"}, {"flats_use_darks": "yes"}) == "auto"
    assert FD.mode({"flats_use_darks": "required"}, {"flats_use_darks": "yes"}) == "required"
    assert FD.mode({"flats_use_darks": "off"}, {"flats_use_darks": "default"}) == "off"
    with pytest.raises(ValueError):
        FD.mode({"flats_use_darks": "sometimes"})


def _flat_batch(tmp_path, n=5):
    d = tmp_path / "FLAT" / "2026-12-07" / "G"
    d.mkdir(parents=True)
    out = []
    for i in range(n):
        f = d / f"FLAT_G_{i}.fits"
        f.write_bytes(b"x")
        out.append((f, datetime(2026, 12, 7)))
    return {(("FILTER", "G"),): out}, d


def _fake_calibrate(calls):
    def fake(files, flat, dark, out_dir, date_obs, instance=None, token=None, evaluate=True):
        calls.append((flat, Path(dark).name, token, evaluate))
        out_dir.mkdir(parents=True, exist_ok=True)
        for f in files:
            (out_dir / f"{Path(f).stem}__{token}_c.xisf").write_bytes(b"c")
    return fake


def test_flats_are_calibrated_with_the_short_master_dark_before_integrating(monkeypatch, tmp_path):
    import astro_utils.pixinsight_cli as cli
    from skystack import flat_darks as FD

    dark = "masterDark_1s_-10C_100gain__07122026.xisf"
    monkeypatch.setattr(FD, "dark_index", lambda config, db_path=None: _darks((dark, 100, 8, 1.0, -10.0, "2026-12-07")))
    groups, d = _flat_batch(tmp_path)
    calls, stacked, headers = [], [], {}

    def fake_stack(files, out, instance=None):
        stacked.extend(Path(f).name for f in files)
        out.write_bytes(b"m")

    monkeypatch.setattr(cli, "calibrate_with_pixinsight", _fake_calibrate(calls))
    monkeypatch.setattr(scf, "stack_with_pixinsight", fake_stack)
    monkeypatch.setattr(scf, "no_light", lambda batch: [])
    monkeypatch.setattr(scf, "read_image_header_info",
                        lambda f, fmt="auto": {"GAIN": 100, "OFFSET": 8, "EXPTIME": 1.0, "SET-TEMP": -10.0})
    monkeypatch.setattr(scf, "write_header_info", lambda p, h, fmt="auto": headers.update(h))
    scf.stack(groups, tmp_path / "out", "flat", {"FILTER": (str, "")}, instance=-1, update_index=False)

    assert calls == [(None, dark, "df", False)]
    assert stacked == [f"FLAT_G_{i}__df_c.xisf" for i in range(5)]       # the subtracted ones
    assert headers["DARKFLAT"] == dark
    assert not (d / FD.SUBTRACTED_DIR).exists()                           # cleaned up
    assert len(list((d / "USED").glob("*.fits"))) == 5                    # the raw flats are the used ones
    import json
    side = json.loads((tmp_path / "out" / "masterFlat_G__07122026.sources.json").read_text())
    assert side["darkflat"].endswith(dark) and all("USED" in f for f in side["frames"])


def test_without_a_dark_flats_stack_as_before_or_wait_when_required(monkeypatch, tmp_path):
    groups, d = _flat_batch(tmp_path)
    made = []

    def fake_stack(files, out, instance=None):
        made.append([Path(f).name for f in files])
        out.write_bytes(b"m")

    monkeypatch.setattr(scf, "stack_with_pixinsight", fake_stack)
    monkeypatch.setattr(scf, "no_light", lambda batch: [])
    monkeypatch.setattr(scf, "read_image_header_info", lambda f, fmt="auto": {})
    monkeypatch.setattr(scf, "write_header_info", lambda *a, **k: None)
    monkeypatch.setattr(scf, "FLAT_DARK_MODE", "required")
    with pytest.raises(RuntimeError, match="1 flat batch.*wait for a master dark"):
        scf.stack(dict(groups), tmp_path / "out", "flat", {"FILTER": (str, "")}, instance=-1, update_index=False)
    assert made == [] and len(list(d.glob("*.fits"))) == 5                # left for when the darks come

    monkeypatch.setattr(scf, "FLAT_DARK_MODE", "auto")
    groups = {(("FILTER", "G"),): [(f, datetime(2026, 12, 7)) for f in sorted(d.glob("*.fits"))]}
    scf.stack(groups, tmp_path / "out", "flat", {"FILTER": (str, "")}, instance=-1, update_index=False)
    assert made == [[f"FLAT_G_{i}.fits" for i in range(5)]]


def test_a_target_that_wants_the_other_kind_gets_a_variant_made_once(monkeypatch, tmp_path):
    """The library master was made with a dark; a client asked for none: a NO_DARK variant
    from the same raw flats, reused next time. And the other way round, with a dark."""
    import astro_utils.pixinsight_cli as cli
    import astro_utils.fits_helpers as fh
    from skystack import calibration_sources, flat_darks as FD

    lib = tmp_path / "MASTERS" / "FLAT"
    lib.mkdir(parents=True)
    with_dark = lib / "masterFlat_G_1s_100gain_10degrees__07122026.xisf"
    plain = lib / "masterFlat_O_1s_100gain_10degrees__07122026.xisf"
    for m in (with_dark, plain):
        m.write_bytes(b"m")
    raws = []
    for i in range(3):
        f = tmp_path / "FLAT" / "USED" / f"F{i}.fits"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"x")
        raws.append(f)
    headers = {with_dark.name: {"DARKFLAT": "masterDark_1s.xisf", "GAIN": 100, "OFFSET": 8, "EXPTIME": 1.0}}
    written, stacked, calls = {}, [], []
    monkeypatch.setattr(fh, "read_header_info", lambda p, fmt="auto": headers.get(Path(p).name, {"GAIN": 100,
                        "OFFSET": 8, "EXPTIME": 1.0, "FILTER": "O"}))
    monkeypatch.setattr(fh, "read_image_header_info", lambda p, fmt="auto": {"GAIN": 100, "OFFSET": 8,
                        "EXPTIME": 1.0, "SET-TEMP": -10.0})
    monkeypatch.setattr(fh, "write_header_info", lambda p, h, fmt="auto": written.update({Path(p).parent.name: h}))
    monkeypatch.setattr(calibration_sources, "raw_frames", lambda m, c, save=True: raws)

    def fake_stack(files, out, instance=None):
        stacked.append((out.parent.name, [Path(f).name for f in files]))
        out.write_bytes(b"v")
    monkeypatch.setattr(cli, "stack_with_pixinsight", fake_stack)
    monkeypatch.setattr(cli, "calibrate_with_pixinsight", _fake_calibrate(calls))

    assert FD.for_target({}, with_dark, "auto") == with_dark                 # already the right kind
    v = FD.for_target({}, with_dark, "off")
    assert v == lib / "NO_DARK" / with_dark.name and v.exists()
    assert stacked == [("NO_DARK", ["F0.fits", "F1.fits", "F2.fits"])] and "DARKFLAT" not in written["NO_DARK"]
    assert FD.for_target({}, with_dark, "off") == v and len(stacked) == 1    # made once

    assert FD.for_target({}, plain, "auto", index=[]) == plain              # no dark to subtract: as it is
    with pytest.raises(FD.FlatVariantError, match="required"):
        FD.for_target({}, plain, "required", index=[])
    dark = "masterDark_1s_-10C_100gain__07122026.xisf"
    v = FD.for_target({}, plain, "auto", index=_darks((dark, 100, 8, 1.0, -10.0, "2026-12-07")))
    assert v == lib / "WITH_DARK" / plain.name and written["WITH_DARK"]["DARKFLAT"] == dark
    assert stacked[-1] == ("WITH_DARK", ["F0__df_c.xisf", "F1__df_c.xisf", "F2__df_c.xisf"])
    assert not (raws[0].parent / FD.SUBTRACTED_DIR).exists()


def test_dark_flat_folders_go_to_dark(tmp_path):
    from skystack import layout

    config = layout.derive({"data_root": str(tmp_path)})
    for top in ("DARKFLAT", "FlatDark", "DARK"):
        assert layout.transfer_destination(config, Path(top, "2026-12-07", "a.fits")) == \
            tmp_path / "Calibration" / "DARK" / "2026-12-07" / "a.fits"
