import json
import sqlite3

import numpy as np
import pytest
from astropy.io import fits

from skystack import layout, ledger
from skystack import pipeline as P
from skystack import regroup as R
from skystack_db import SkyStackDatabase


def _config(root):
    return layout.derive({"data_root": str(root)})


def _light(path, ra, dec, rot):
    path.parent.mkdir(parents=True, exist_ok=True)
    h = fits.Header({"RA": ra, "DEC": dec, "OBJCTROT": rot, "XPIXSZ": 3.76, "FOCALLEN": 554.0})
    fits.writeto(path, np.zeros((40, 60), np.uint16), h)


def _target(root, group, name, frames, db):
    """frames: [(session, filter, n, ra, dec, rot)] -> raw, calibrated (+ .ini), kept files,
    decisions and measurements, like the pipeline leaves them."""
    t = root / group / name
    keys = []
    rows_m, rows_i = [], []
    for session, filt, n, ra, dec, rot in frames:
        night = "".join(reversed(session[:10].split("-")))
        for i in range(n):
            stem = f"LIGHT_{filt}_{name}_600.00s_{i:04d}"
            raw = t / "LIGHT" / session / "LIGHT" / filt / f"{stem}.fits"
            _light(raw, ra, dec, rot)
            key = f"{stem}__{night}"
            cal = t / "CALIBRATED" / f"{key}_c.xisf"
            cal.parent.mkdir(parents=True, exist_ok=True)
            cal.write_bytes(b"cal")
            cal.with_suffix(".ini").write_text("x")
            kept = t / "WORK" / "kept" / f"{key}_c_r.xisf"
            kept.parent.mkdir(parents=True, exist_ok=True)
            kept.write_bytes(b"reg")
            keys.append(key)
            rows_m.append({"raw_stem": key, "file_path": str(cal), "stars": 100 + i})
            rows_i.append({"frame_key": key, "raw_path": str(raw), "calibrated_path": str(cal)})
    paths = P.TargetPaths.from_config(_config(root), name)
    ledger.record(paths, {k: {"decision": "kept", "by": "test"} for k in keys})
    with SkyStackDatabase(db) as d:
        d.upsert_frame_metrics(name, rows_m)
        d.record_frames(name, rows_i)
    return keys


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "data"
    db = tmp_path / "skystack.db"
    SkyStackDatabase(db)
    old = [("2026-11-17_ID1", "H", 3, 86.0, 28.0, 90.0)]
    new = [("2026-11-18_ID2", "H", 2, 87.5, 28.3, 140.0), ("2026-11-19_ID3", "O", 2, 87.5, 28.3, 320.0)]  # flip
    keys = _target(root, "Data", "Spaghetti", old + new, db)
    return _config(root), root, db, keys


def _metrics(db, target):
    with sqlite3.connect(db) as c:
        return {r[0] for r in c.execute("SELECT raw_stem FROM frame_metrics WHERE target = ?", (target,))}


def test_framings_group_by_pointing_and_angle(tree):
    config, root, db, keys = tree
    groups = R.framings(R.frames_of(config, "Spaghetti", db))
    assert [len(g["frames"]) for g in groups] == [4, 3]   # a meridian flip (140 / 320) is the same framing
    assert groups[0]["nights"] == ["2026-11-18_ID2", "2026-11-19_ID3"]
    assert groups[0]["filters"] == {"H": 2, "O": 2}
    assert groups[1]["overlap"] < 0.5 and groups[1]["offset"] > 1


def test_split_then_undo(tree):
    config, root, db, keys = tree
    frames = R.frames_of(config, "Spaghetti", db)
    old = R.framings(frames)[1]["frames"]
    op = R.split(config, "Spaghetti", "Spaghetti 2", old, by="test", db_path=db)
    src, dst = root / "Data" / "Spaghetti", root / "Data" / "Spaghetti 2"
    moved = {f.key for f in old}
    # raw, calibrated (both files) moved; registered files set aside; decisions and metrics follow
    assert len(list((dst / "LIGHT").rglob("*.fits"))) == 3 and len(list((src / "LIGHT").rglob("*.fits"))) == 4
    assert len(list((dst / "CALIBRATED").iterdir())) == 6
    assert not any(k in p.name for p in (src / "WORK" / "kept").iterdir() for k in moved)
    assert len(list((src / "WORK" / "regrouped" / op["id"]).rglob("*.xisf"))) == 3
    assert set(ledger.decisions(P.TargetPaths.from_config(config, "Spaghetti 2"))) == moved
    assert _metrics(db, "Spaghetti 2") == moved and not (_metrics(db, "Spaghetti") & moved)
    log = json.loads((root / R.LOG_FILE).read_text())
    assert log["operations"][0]["state"] == "done" and len(log["operations"][0]["frames"]) == 3

    R.undo(config, op["id"], by="test", db_path=db)
    assert not dst.exists()   # the split made it, and nothing is left in it
    assert len(list((src / "LIGHT").rglob("*.fits"))) == 7
    assert len(list((src / "WORK" / "kept").iterdir())) == 7
    assert set(ledger.decisions(P.TargetPaths.from_config(config, "Spaghetti"))) == set(keys)
    assert _metrics(db, "Spaghetti") == set(keys)
    assert R.operations(config)[0]["undone"]["moved_back"] == 3


def test_undo_takes_back_calibrated_files_made_after_the_split(tree):
    config, root, db, keys = tree
    old = R.framings(R.frames_of(config, "Spaghetti", db))[1]["frames"]
    op = R.split(config, "Spaghetti", "Spaghetti 2", old, db_path=db)
    dst = root / "Data" / "Spaghetti 2"
    for f in (dst / "CALIBRATED").glob("*.xisf"):   # recalibrated, and registered against the new reference
        f.write_bytes(b"recalibrated")
        (dst / "WORK" / "kept").mkdir(parents=True, exist_ok=True)
        (dst / "WORK" / "kept" / (f.stem + "_r.xisf")).write_bytes(b"reg2")
    R.undo(config, op["id"], db_path=db)
    cal = root / "Data" / "Spaghetti" / "CALIBRATED"
    assert sum(1 for f in cal.glob("*.xisf") if f.read_bytes() == b"recalibrated") == 3
    assert not dst.exists()   # only rebuildable files were left in the target the split made


def test_combine_client_copies_and_undo_deletes_copies(tree, tmp_path):
    config, root, db, _ = tree
    ck = _target(root, "Client Data", "Client M", [("2026-11-20_ID9", "H", 2, 87.5, 28.3, 140.0)], db)
    assert R.default_combine_mode(config, "Client M") == R.COPY
    op = R.combine(config, "Client M", "Spaghetti", db_path=db)
    client, own = root / "Client Data" / "Client M", root / "Data" / "Spaghetti"
    assert len(list((client / "LIGHT").rglob("*.fits"))) == 2           # theirs stays theirs
    assert len(list((own / "LIGHT").rglob("*.fits"))) == 9
    assert len(list((client / "WORK" / "kept").iterdir())) == 2
    assert set(ck) <= _metrics(db, "Spaghetti") and set(ck) <= _metrics(db, "Client M")
    with pytest.raises(ValueError, match="has all 2"):
        R.combine(config, "Client M", "Spaghetti", db_path=db)        # copied already
    # they send more: combining again copies only the new frame
    _target(root, "Client Data", "Client M", [("2026-11-21_ID10", "H", 1, 87.5, 28.3, 140.0)], db)
    op2 = R.combine(config, "Client M", "Spaghetti", db_path=db)
    assert len(op2["frames"]) == 1 and op2["skipped"] == 2
    R.undo(config, op2["id"], db_path=db)
    R.undo(config, op["id"], db_path=db)
    assert len(list((own / "LIGHT").rglob("*.fits"))) == 7
    assert len(list((client / "LIGHT").rglob("*.fits"))) == 3
    assert not (set(ck) & _metrics(db, "Spaghetti"))


def test_combine_move_archives_the_source_and_undo_restores_it(tree):
    config, root, db, _ = tree
    _target(root, "Data", "Spaghetti B", [("2026-11-22_ID4", "H", 2, 87.5, 28.3, 140.0)], db)
    (root / "Data" / "Spaghetti B" / "MASTERS").mkdir()
    (root / "Data" / "Spaghetti B" / "MASTERS" / "masterLight_H.xisf").write_bytes(b"m")
    op = R.combine(config, "Spaghetti B", "Spaghetti", db_path=db)
    assert op["mode"] == R.MOVE and op["archived"]
    assert "Spaghetti B" not in layout.target_names(config)
    assert (root / R.ARCHIVE_DIR / f"{op['id']} Spaghetti B" / "MASTERS" / "masterLight_H.xisf").exists()
    R.undo(config, op["id"], db_path=db)
    assert "Spaghetti B" in layout.target_names(config)
    assert (root / "Data" / "Spaghetti B" / "MASTERS" / "masterLight_H.xisf").exists()
    assert len(list((root / "Data" / "Spaghetti B" / "LIGHT").rglob("*.fits"))) == 2
    assert len(list((root / "Data" / "Spaghetti" / "LIGHT").rglob("*.fits"))) == 7


def test_undo_refuses_while_a_later_operation_moved_the_same_frames(tree):
    config, root, db, _ = tree
    old = R.framings(R.frames_of(config, "Spaghetti", db))[1]["frames"]
    first = R.split(config, "Spaghetti", "Spaghetti 2", old, db_path=db)
    R.split(config, "Spaghetti 2", "Spaghetti 3", R.frames_of(config, "Spaghetti 2", db), db_path=db)
    with pytest.raises(ValueError, match="first"):
        R.undo(config, first["id"], db_path=db)


def test_split_refuses_clashing_frames(tree):
    config, root, db, _ = tree
    frames = R.frames_of(config, "Spaghetti", db)
    R.split(config, "Spaghetti", "Other", frames[:1], db_path=db)
    raw = root / "Data" / "Other" / "LIGHT" / frames[1].rel
    raw.parent.mkdir(parents=True, exist_ok=True)
    raw.write_bytes(b"x")
    with pytest.raises(FileExistsError):
        R.split(config, "Spaghetti", "Other", frames[1:2], db_path=db)
    assert frames[1].raw.exists()


def test_framing_projects_follow_the_log(tree):
    config, root, db, _ = tree
    old = R.framings(R.frames_of(config, "Spaghetti", db))[1]["frames"]
    op = R.split(config, "Spaghetti", "Spaghetti framing 2", old, db_path=db)
    assert R.framing_projects(config) == {"Spaghetti": ["Spaghetti", "Spaghetti framing 2"]}
    R.undo(config, op["id"], db_path=db)
    assert R.framing_projects(config) == {}


def test_sessions_list_each_nights_settings(tree):
    config, root, db, keys = tree
    raw = next((root / "Data" / "Spaghetti" / "LIGHT" / "2026-11-18_ID2").rglob("*_0001.fits"))
    with fits.open(raw, mode="update") as h:   # the last frame of that night was shot at gain 0
        h[0].header.update({"GAIN": 0, "EXPTIME": 300.0})
    for f in (root / "Data" / "Spaghetti" / "LIGHT").rglob("*.fits"):
        if f != raw:
            with fits.open(f, mode="update") as h:
                h[0].header.update({"GAIN": 100, "EXPTIME": 600.0, "OFFSET": 8})
    rows = R.sessions(config, R.frames_of(config, "Spaghetti", db))
    assert [r["Session"] for r in rows] == ["2026-11-17_ID1", "2026-11-18_ID2", "2026-11-19_ID3"]
    assert [r["Frames"] for r in rows] == [3, 2, 2]
    assert rows[0]["Night"] == "17112026" and rows[2]["Filters"] == {"O": 2}
    assert rows[0]["Gain"] == "100" and rows[0]["Exposure (s)"] == "600"
    assert rows[1]["Gain"] == "0 / 100" and rows[1]["Exposure (s)"] == "300 / 600"
    assert rows[0]["Binning"] is None   # not in these headers


def test_split_nights_of_a_client_target_keeps_its_client(tmp_path):
    from skystack import clients

    root, db = tmp_path / "data", tmp_path / "skystack.db"
    SkyStackDatabase(db)
    nights = [("2026-11-17_ID1", "H", 2, 86.0, 28.0, 90.0), ("2026-11-18_ID2", "H", 2, 86.0, 28.0, 90.0)]
    _target(root, "Client Data", "M33 for Jesse Fowl", nights, db)
    config = _config(root)
    name = R.numbered_name(config, "M33 for Jesse Fowl")
    assert name == "M33 for Jesse Fowl 1"
    frames = [f for f in R.frames_of(config, "M33 for Jesse Fowl", db) if f.session == "2026-11-18_ID2"]
    op = R.split(config, "M33 for Jesse Fowl", name, frames, db_path=db)
    assert (root / "Client Data" / name / "LIGHT" / "2026-11-18_ID2").exists()
    assert op["client"] == "Jesse Fowl"
    assert clients.client_of(config, name) == "Jesse Fowl"   # not "Jesse Fowl 1"
    assert clients.groups(config, layout.target_names(config)) == {
        "Jesse Fowl": ["M33 for Jesse Fowl", name]}
    assert R.numbered_name(config, "M33 for Jesse Fowl") == "M33 for Jesse Fowl 2"

    R.undo(config, op["id"], db_path=db)
    assert not (root / "Client Data" / name).exists()
    assert name not in clients.assigned(config)
