"""Renaming a target: its folder, the paths and names stored about it, and its old name
kept for lights N.I.N.A. still sends under it."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from skystack import clients, jobs, layout
from skystack import pipeline as P
from skystack import rename_target as R
from tests.test_layout import _triaged_and_stacked, new_tree  # noqa: F401  (fixture)
from tests.test_pipeline import TARGET, tree  # noqa: F401  (fixture)


def _db(path: Path, target: str) -> Path:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE targets (id INTEGER PRIMARY KEY, name TEXT UNIQUE)")
    conn.execute("CREATE TABLE frame_metrics (target TEXT, raw_stem TEXT, file_path TEXT, PRIMARY KEY (target, raw_stem))")
    conn.execute("INSERT INTO targets (name) VALUES (?)", (target,))
    conn.execute("INSERT INTO frame_metrics VALUES (?, 'a', ?)", (target, "x"))
    conn.commit()
    conn.close()
    return path


def test_rename_moves_the_folder_and_everything_follows(new_tree, tmp_path):
    config, paths = new_tree
    _triaged_and_stacked(config, paths, tmp_path)
    db = _db(tmp_path / "s.db", TARGET)
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    (jobs_dir / "1.json").write_text(json.dumps({"argv": ["stack", "-t", TARGET], "target": TARGET}))
    (jobs_dir / "ui_last_target.json").write_text(json.dumps({"this-pc": TARGET, "other": "M 33"}))

    done = R.rename(config, TARGET, "Andromeda Galaxy", by="owner", db_path=db, jobs_dir=jobs_dir)
    new = P.TargetPaths.from_config(config, "Andromeda Galaxy")
    assert Path(done["folder"]) == new.root and new.root.exists() and not paths.root.exists()
    assert layout.target_names(config) == ["Andromeda Galaxy"]
    manifest = Path(P.load_state(new)["triage"]["manifest"])             # stored paths follow
    assert manifest.exists() and new.triage_dir in manifest.parents
    assert P.stacked_masters(new)
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT name FROM targets").fetchall() == [("Andromeda Galaxy",)]
    assert conn.execute("SELECT target FROM frame_metrics").fetchall() == [("Andromeda Galaxy",)]
    conn.close()
    job = json.loads((jobs_dir / "1.json").read_text())
    assert job["target"] == "Andromeda Galaxy" and job["argv"] == ["stack", "-t", "Andromeda Galaxy"]
    assert json.loads((jobs_dir / "ui_last_target.json").read_text()) == {"this-pc": "Andromeda Galaxy",
                                                                          "other": "M 33"}
    # N.I.N.A. still sends it as the old name
    assert layout.transfer_destination(config, Path("LIGHT", TARGET, "2026-12-01", "a.fits")) == \
        new.light_dir / "2026-12-01" / "a.fits"
    assert R.former_names(config, "Andromeda Galaxy") == [TARGET]

    # again, then back: older names follow, and the name it has again is no alias
    R.rename(config, "Andromeda Galaxy", "M31", db_path=db, jobs_dir=jobs_dir)
    assert R.aliases(config) == {TARGET: "M31", "Andromeda Galaxy": "M31"}
    R.rename(config, "M31", TARGET, db_path=db, jobs_dir=jobs_dir)
    assert R.aliases(config) == {"Andromeda Galaxy": TARGET, "M31": TARGET}
    assert P.TargetPaths.from_config(config, TARGET).root.exists()


def test_names_that_cant_be_used(tmp_path):
    config = layout.derive({"data_root": str(tmp_path)})
    for group, n in (("Data", "M 31"), ("Data", "M 33"), ("Client Data", "M42 for Bob")):
        (tmp_path / group / n / "LIGHT").mkdir(parents=True)
    for bad, why in (("", "empty"), ("M 31", "its name"), ("M 33", "already"), ("m42 FOR bob", "already"),
                     ("M31: Andromeda", "can't have"), ("Andromeda.", "Windows"), ("CON", "Windows")):
        with pytest.raises(ValueError, match=why):
            R.check_name(config, "M 31", bad)
    assert R.check_name(config, "M 31", "  Andromeda   Galaxy ") == "Andromeda Galaxy"
    assert R.check_name(config, "M 31", "m 31") == "m 31"                  # only the case


def test_an_earlier_name_of_another_target_is_taken(tmp_path):
    config = layout.derive({"data_root": str(tmp_path)})
    for n in ("M 31", "M 33"):
        (tmp_path / "Data" / n / "LIGHT").mkdir(parents=True)
    R.rename(config, "M 33", "Triangulum", db_path=tmp_path / "none.db", jobs_dir=tmp_path / "jobs")
    with pytest.raises(ValueError, match="was Triangulum's name"):
        R.check_name(config, "M 31", "M 33")
    assert R.check_name(config, "Triangulum", "M 33") == "M 33"            # its own: renaming back


def test_case_only_rename_and_a_client_target_keeps_its_client(tmp_path):
    config = layout.derive({"data_root": str(tmp_path)})
    (tmp_path / "Client Data" / "M42 for Bob" / "LIGHT").mkdir(parents=True)
    (tmp_path / "Data" / "m 31" / "LIGHT").mkdir(parents=True)
    R.rename(config, "m 31", "M 31", db_path=tmp_path / "none.db", jobs_dir=tmp_path / "jobs")
    assert layout.target_names(config) == ["M 31", "M42 for Bob"]
    R.rename(config, "M42 for Bob", "Orion Nebula", db_path=tmp_path / "none.db", jobs_dir=tmp_path / "jobs")
    assert (tmp_path / "Client Data" / "Orion Nebula").is_dir()            # still a client target
    assert clients.client_of(config, "Orion Nebula") == "Bob"


def test_a_name_for_a_client_makes_it_a_client_target(tmp_path):
    config = layout.derive({"data_root": str(tmp_path)})
    (tmp_path / "Data" / "M 45" / "LIGHT").mkdir(parents=True)
    R.rename(config, "M 45", "M 45 for Chad", db_path=tmp_path / "none.db", jobs_dir=tmp_path / "jobs")
    assert layout.is_client(config, "M 45 for Chad") and (tmp_path / "Client Data" / "M 45 for Chad").is_dir()


def test_a_refused_rename_never_copies(tmp_path, monkeypatch):
    """A file open in the folder: stop at once with nothing changed (shutil.move used to copy
    every file instead, and a stopped job left a partial copy under the new name)."""
    config = layout.derive({"data_root": str(tmp_path)})
    (tmp_path / "Data" / "M 45" / "LIGHT").mkdir(parents=True)
    (tmp_path / "Data" / "M 45" / "LIGHT" / "a.fits").write_bytes(b"x")

    def refuse(src, dest):
        raise PermissionError(5, "Access is denied")
    monkeypatch.setattr(R.os, "rename", refuse)
    with pytest.raises(RuntimeError, match="probably open"):
        R.rename(config, "M 45", "M 45 for Chad", db_path=tmp_path / "none.db", jobs_dir=tmp_path / "jobs")
    assert (tmp_path / "Data" / "M 45" / "LIGHT" / "a.fits").exists()
    assert not (tmp_path / "Client Data" / "M 45 for Chad").exists()
    assert R.aliases(config) == {}


def test_job_argv():
    assert jobs.pipeline_argv("rename-target", "M 31", new_name=" Andromeda ") == \
        ["rename-target", "-t", "M 31", "--to", "Andromeda"]
    with pytest.raises(ValueError):
        jobs.pipeline_argv("rename-target", "M 31")
