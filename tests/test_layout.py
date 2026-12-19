"""The data_root layout: paths, migration from the older layout (and back), the
decisions ledger, WORK/ cleanup and restoring kept frames."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from skystack import layout, ledger
from skystack import migrate_layout as M
from skystack import pipeline as P
from tests.backends.fake_backend import FakeBackend
from tests.test_pipeline import TARGET, _decide, _write, tree  # noqa: F401  (fixture)


@pytest.fixture(autouse=True)
def no_registry(monkeypatch, tmp_path):
    from skystack import triage_server
    monkeypatch.setattr(triage_server, "REGISTRY_DIR", tmp_path / "registry")


def _new_config(root: Path, **extra):
    return layout.derive({"data_root": str(root), "remote_triage": {"preview_size": 32, "workers": 1}, **extra})


def test_target_paths_in_the_new_layout(tmp_path):
    config = _new_config(tmp_path)
    paths = P.TargetPaths.from_config(config, "M 31")
    t = tmp_path / "Data" / "M 31"
    assert (paths.light_dir, paths.calibrated_dir, paths.root) == (t / "LIGHT", t / "CALIBRATED", t)
    assert paths.registered_dir == t / "WORK" / "registered" and paths.blinked_dir == t / "WORK" / "kept"
    assert paths.master_dir == t / "MASTERS" and paths.state_file == t / "target.json"
    assert paths.summary_file == t / "LOGS" / "integration_summary.json"
    assert config["flat_master_output"] == str(tmp_path / "Calibration" / "MASTERS" / "FLAT")
    assert "light_base_dir" not in config

    (tmp_path / "Client Data" / "M 33" / "LIGHT").mkdir(parents=True)
    (t / "LIGHT").mkdir(parents=True)
    assert layout.target_names(config) == ["M 31", "M 33"]
    assert layout.is_client(config, "M 33") and not layout.is_client(config, "M 31")
    assert P.TargetPaths.from_config(config, "M 33").root == tmp_path / "Client Data" / "M 33"


def test_transfer_destinations(tmp_path):
    config = _new_config(tmp_path)
    (tmp_path / "Client Data" / "M 33").mkdir(parents=True)
    rel = Path("LIGHT/M 31/2026-01-01/LIGHT/L/a.fits")
    assert layout.transfer_destination(config, rel) == tmp_path / "Data/M 31/LIGHT/2026-01-01/LIGHT/L/a.fits"
    assert layout.transfer_destination(config, Path("LIGHT/M 33/s/a.fits")) == tmp_path / "Client Data/M 33/LIGHT/s/a.fits"
    assert layout.transfer_destination(config, Path("FLAT/2026-01-01/f.fits")) == tmp_path / "Calibration/FLAT/2026-01-01/f.fits"


def test_target_name_from_a_new_layout_path():
    from astro_utils.file_ops import get_target_name
    assert get_target_name(Path("D:/x/Data/M 31/LIGHT/2026-01-01/a.fits")) == "M 31"
    assert get_target_name(Path("D:/x/LIGHT/M 31/2026-01-01/a.fits")) == "M 31"


def test_path_map_keeps_the_rest_and_the_slash_style(tmp_path):
    fix = layout.PathMap([(Path("D:/A/LIGHT/M 31"), Path("D:/A/Data/M 31/LIGHT"))])
    assert fix("D:/A/LIGHT/M 31/s/a.fits") == "D:/A/Data/M 31/LIGHT/s/a.fits"
    assert fix(r"D:\A\LIGHT\M 31\s\a.fits") == r"D:\A\Data\M 31\LIGHT\s\a.fits"
    assert fix(r"d:\a\light\m 31") == r"D:\A\Data\M 31\LIGHT"
    assert fix("D:/A/LIGHT/M 310/a.fits") is None and fix("no path") is None


def _legacy_tree(tree, tmp_path):
    """The pipeline fixture, run through register/triage/stack, plus WBPP logs and a comet stack."""
    config, paths, flat, dark = tree
    config = {**config, "local_target": str(tmp_path)}
    P.stage_reference(config, TARGET, reference_frame=P.calibrated_frames(paths)[0].name)
    P.stage_register(config, TARGET, backend=FakeBackend())
    tri = P.stage_triage_send(config, TARGET, deliver=False)
    reject = P.pending_registered_frames(paths)[0].relative_to(paths.root).as_posix()
    P.stage_apply_triage(config, TARGET, [_decide(tmp_path, tri["session_id"], [reject])])
    P.stage_stack(config, TARGET, backend=FakeBackend())
    (paths.root / "logs").mkdir(exist_ok=True)
    (paths.root / "logs" / "20260101.log").write_text("WBPP log")
    _write(paths.root / "COMET STACKS" / "final.fits")
    _write(tmp_path / "FLAT" / "2025-01-01" / "flat_0001.fits")
    (tmp_path / "TRASH DARKS").mkdir()
    db = tmp_path / "skystack.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE frame_index (target TEXT, frame_key TEXT, raw_path TEXT, calibrated_path TEXT)")
    raw = next(paths.light_dir.rglob("*.fits"))
    conn.execute("INSERT INTO frame_index VALUES (?, ?, ?, ?)", (TARGET, "k", str(raw), str(paths.calibrated_dir / "x_c.fits")))
    conn.execute("CREATE TABLE master_calibrations (file_path TEXT UNIQUE)")
    conn.execute("INSERT INTO master_calibrations VALUES (?)", (str(flat),))
    conn.commit()
    conn.close()
    cfg = tmp_path / "config.yaml"
    cfg.write_text("# === General Settings ===\nlog_level: 'INFO'\n", encoding="utf-8")
    return config, paths, db, cfg


def test_migrate_apply_and_undo(tree, tmp_path):
    config, old, db, cfg = _legacy_tree(tree, tmp_path)
    kept = sorted(p.name for p in old.blinked_dir.glob("*.fits"))
    plan = M.dry_run(config, db_path=db)
    left = {p.name for p in plan["left"]}
    assert plan["clients"] == [TARGET] and "TRASH DARKS" in left and not left & {"LIGHT", "REGISTERED", TARGET}
    assert plan["rewrites"]["db"] == 3   # raw, calibrated, master flat and plan["rewrites"]["json"] > 0
    assert old.light_dir.exists()                                      # a dry run moves nothing

    log = M.apply(config, cfg, db_path=db, check_idle=False)
    assert not log["errors"]
    assert "data_root:" in cfg.read_text()
    from astro_utils.config_loader import load_config
    new_config = {**load_config(cfg), **{k: v for k, v in config.items() if k not in (
        "light_base_dir", "calibrated_output_dir", "registered_output_dir", "local_target")}}
    paths = P.TargetPaths.from_config(new_config, TARGET)
    assert paths.root == tmp_path / "Client Data" / TARGET and P.is_client_target(new_config, TARGET)
    assert sorted(p.name for p in paths.blinked_dir.glob("*.fits")) == kept
    assert (paths.root / "OTHER" / "COMET STACKS" / "final.fits").exists()
    assert (paths.logs_dir / "wbpp" / "20260101.log").exists()
    assert (tmp_path / "Calibration" / "MASTERS" / "FLAT" / "masterFlat_L.xisf").exists()
    assert (tmp_path / "Calibration" / "FLAT" / "2025-01-01" / "flat_0001.fits").exists()
    for gone in ("LIGHT", "CALIBRATED", "REGISTERED", "FLAT", "MASTERS"):
        assert not (tmp_path / gone).exists(), gone

    state = P.load_state(paths)                                        # stored paths follow the files
    assert Path(state["stack"]["groups"][0]["output_path"]).parent == paths.master_dir
    assert Path(state["triage"]["manifest"]).exists()
    calib = json.loads((paths.calibrated_dir / "calibration_log.json").read_text())
    assert Path(calib["02-01-2025"]["L"]["300.0"]["flat_master"]).exists()
    conn = sqlite3.connect(db)
    assert Path(conn.execute("SELECT raw_path FROM frame_index").fetchone()[0]).exists()
    assert Path(conn.execute("SELECT file_path FROM master_calibrations").fetchone()[0]).exists()
    conn.close()
    assert P.pending_registered_frames(paths) == []                    # nothing triaged again
    assert P.stage_register(new_config, TARGET, backend=FakeBackend())["registered"] == 0

    info = M.undo(config, cfg, db_path=db, check_idle=False)
    assert not info["errors"] and "data_root" not in cfg.read_text()
    assert sorted(p.name for p in old.blinked_dir.glob("*.fits")) == kept
    assert (old.root / "COMET STACKS" / "final.fits").exists() and (old.root / "logs" / "20260101.log").exists()
    assert not (tmp_path / "Data").exists() and not (tmp_path / "Client Data").exists()
    assert Path(json.loads(old.state_file.read_text())["triage"]["manifest"]).exists()
    conn = sqlite3.connect(db)
    assert Path(conn.execute("SELECT raw_path FROM frame_index").fetchone()[0]).exists()
    conn.close()


@pytest.fixture
def new_tree(tree, tmp_path):
    """The pipeline fixture's frames in the new layout."""
    config, old, *_ = tree
    root = tmp_path / "root"
    config = _new_config(root, registration={"drizzle_data": True})
    paths = P.TargetPaths.from_config(config, TARGET)
    paths.root.mkdir(parents=True)
    old.light_dir.rename(paths.light_dir)
    old.calibrated_dir.rename(paths.calibrated_dir)
    return config, paths


def _triaged_and_stacked(config, paths, tmp_path, reject_first=True):
    P.stage_reference(config, TARGET, reference_frame=P.calibrated_frames(paths)[0].name)
    assert P.stage_register(config, TARGET, backend=FakeBackend())["registered"] == 8
    tri = P.stage_triage_send(config, TARGET, deliver=False)
    reject = [P.pending_registered_frames(paths)[0].relative_to(paths.root).as_posix()] if reject_first else []
    P.stage_apply_triage(config, TARGET, [_decide(tmp_path, tri["session_id"], reject)])
    return P.stage_stack(config, TARGET, backend=FakeBackend())


def test_decisions_and_stack_logs(new_tree, tmp_path):
    config, paths = new_tree
    results = _triaged_and_stacked(config, paths, tmp_path)
    d = ledger.decisions(paths)
    assert len(d) == 8 and sorted(d.values()).count("rejected") == 1
    assert next(v for v in ledger.load(paths)["frames"].values() if v["decision"] == "rejected")["reason"] == "by eye"
    log = json.loads(Path(results[0]["stack_log"]).read_text())
    assert len(log["frames"]) == 7 and log["reference"]["id"].startswith("frame:")
    assert log["options"]["weighting"] and Path(log["master"]).parent == paths.master_dir
    assert set(ledger.latest_stack_logs(paths)) == {Path(log["master"]).name}


def test_clean_work_then_restack_restores_kept_frames(new_tree, tmp_path):
    config, paths = new_tree
    first = _triaged_and_stacked(config, paths, tmp_path)
    master = paths.master_dir / "masterLight_BIN-1_EXPOSURE-300.00s_FILTER-L.xisf"
    assert ledger.work_status(paths)["ok"]

    info = ledger.clean_work(config, TARGET)
    assert info["files"] > 0 and not paths.work_dir.exists()
    assert master.exists() and ledger.ledger_path(paths).exists()
    # cleaned frames are neither new nor waiting for triage
    assert P.stage_register(config, TARGET, backend=FakeBackend())["registered"] == 0
    assert P.pending_registered_frames(paths) == [] and P.triage_todo(config, [TARGET]) == []
    from skystack_db import compute_target_stats
    stats = compute_target_stats(TARGET, paths=paths)
    assert (stats["registered_frames"], stats["calibrated_blinked_frames"]) == (8, 7)

    again = P.stage_stack(config, TARGET, backend=FakeBackend())        # the 7 kept frames come back
    assert again[0]["n_frames"] == first[0]["n_frames"] == 7
    assert P.load_state(paths)["stack"]["restored"]["restored"] == 7
    assert len(list(paths.blinked_dir.glob("*.fits"))) == 7 and not list(paths.rejected_dir.glob("*"))


def test_clean_work_refuses_until_done(new_tree, tmp_path):
    config, paths = new_tree
    P.stage_reference(config, TARGET, reference_frame=P.calibrated_frames(paths)[0].name)
    P.stage_register(config, TARGET, backend=FakeBackend())
    with pytest.raises(RuntimeError, match="waiting for triage"):
        ledger.clean_work(config, TARGET)
    assert paths.registered_dir.exists()


def test_new_frames_after_cleanup_are_registered_and_triaged(new_tree, tmp_path):
    config, paths = new_tree
    _triaged_and_stacked(config, paths, tmp_path)
    ledger.clean_work(config, TARGET)
    extra = _write(paths.calibrated_dir / "LIGHT_L_M 31_300.00s_2025-01-09_0000__10012025_c.fits",
                   FILTER="L", EXPTIME=300.0, **{"DATE-OBS": "2025-01-10T02:00:00"})
    assert P.stage_register(config, TARGET, backend=FakeBackend())["registered"] == 1
    assert [P.frame_key(p) for p in P.pending_registered_frames(paths)] == [P.frame_key(extra)]


def test_wbpp_output_is_found_and_adopted(new_tree, tmp_path):
    config, paths = new_tree
    _write(paths.wbpp_master_dir / "masterLight_BIN-1_6248x4176_EXPOSURE-300.00s_FILTER-L_mono.xisf")
    (paths.wbpp_logs_dir).mkdir(parents=True)
    (paths.wbpp_logs_dir / "20260101.log").write_text("log")
    assert [m.parent for m in P.stacked_masters(paths)] == [paths.wbpp_master_dir]
    ledger.clean_work(config, TARGET)
    assert [m.parent for m in P.stacked_masters(paths)] == [paths.master_dir]
    assert (paths.logs_dir / "wbpp" / "20260101.log").exists()


def test_move_target_between_data_and_client_data(new_tree, tmp_path):
    config, paths = new_tree
    _triaged_and_stacked(config, paths, tmp_path)
    db = tmp_path / "empty.db"
    dest = layout.move_target(config, TARGET, client=True, db_path=db)
    assert dest == tmp_path / "root" / "Client Data" / TARGET and P.is_client_target(config, TARGET)
    moved = P.TargetPaths.from_config(config, TARGET)
    manifest = Path(P.load_state(moved)["triage"]["manifest"])          # stored paths follow the move
    assert manifest.exists() and moved.triage_dir in manifest.parents
    layout.move_target(config, TARGET, client=False, db_path=db)
    assert not P.is_client_target(config, TARGET)


@pytest.mark.parametrize("name,expected", [
    ("M42 for Client 1", True), ("NGC 7000 FOR Terry", True), ("M42", False),
    ("For the record", False), ("Waiting for", False), ("Fox Fur Nebula", False), ("Before M42", False),
])
def test_named_for_client(name, expected):
    assert layout.named_for_client(name) is expected


def test_target_named_for_a_client_is_a_client_target(tmp_path):
    config = layout.derive({"data_root": str(tmp_path)})
    assert layout.is_client(config, "M42 for Client 1")
    assert layout.target_root(config, "M42 for Client 1") == tmp_path / "Client Data" / "M42 for Client 1"
    assert layout.transfer_destination(config, Path("LIGHT/M42 for Client 1/2026-11-22/a.fits")) == \
        tmp_path / "Client Data" / "M42 for Client 1" / "LIGHT" / "2026-11-22" / "a.fits"
    (tmp_path / "Client Data" / "M42 for Client 1" / "LIGHT").mkdir(parents=True)
    with pytest.raises(ValueError, match="named for a client"):
        layout.move_target(config, "M42 for Client 1", client=False)
