"""Removing client zips older than client_export.cleanup.max_age_days."""
import json
import os
import time
from datetime import datetime

from skystack import zip_cleanup as Z


def _zip(root, target, folder, name, days_old):
    d = root / target / folder
    d.mkdir(parents=True, exist_ok=True)
    z, thumb = d / f"{name}.zip", d / f"{name}_preview.jpg"
    for f in (z, thumb):
        f.write_bytes(b"x" * 100)
        t = time.time() - days_old * 86400
        os.utime(f, (t, t))
    return z, thumb


def test_old_zips_and_their_thumbnails_go_and_empty_folders_too(tmp_path):
    root = tmp_path / "CLIENT DATA"
    config = {"client_export": {"output_dir": str(root), "cleanup": {"permanent": True}}}
    old, old_thumb = _zip(root, "M31", "20261101_recent", "M31_20261101", 45)
    summary = old.with_name("night_summary.json")
    summary.write_text(json.dumps({"version": 1, "zip": old.name}))
    new, new_thumb = _zip(root, "M31", "20261201_recent", "M31_20261201", 3)
    (root / "M31" / "notes.txt").write_text("not a zip")

    found = Z.old_zips(config)
    assert [f["zip"] for f in found] == [old] and found[0]["files"] == [old, old_thumb, summary]
    assert Z.old_zips(config, days=2)[-1]["zip"] == new
    assert Z.remove(config, dry_run=True)["removed"] == [str(old)] and old.exists()

    r = Z.remove(config, by="owner", jobs_dir=tmp_path / "jobs")
    assert r["removed"] == [str(old)] and r["bytes"] == 200 + len(json.dumps({"version": 1, "zip": old.name})) and r["how"] == "permanently"
    assert not old.exists() and not old_thumb.exists() and not old.parent.exists()
    assert new.exists() and new_thumb.exists() and (root / "M31" / "notes.txt").exists()
    assert Z.last_result(tmp_path / "jobs")["removed"] == [str(old)]


def test_remove_takes_only_the_zips_a_check_listed(tmp_path):
    root = tmp_path / "CLIENT DATA"
    config = {"client_export": {"output_dir": str(root), "cleanup": {"permanent": True}}}
    a, _ = _zip(root, "M31", "20261101_recent", "M31_20261101", 45)
    b, _ = _zip(root, "M33", "20261101_recent", "M33_20261101", 45)
    r = Z.remove(config, zips=[a], jobs_dir=tmp_path / "jobs")
    assert r["removed"] == [str(a)] and not a.exists() and b.exists()


def test_zips_straight_in_the_target_folder_count_too(tmp_path, monkeypatch):
    from skystack import export_log as L
    import zipfile

    monkeypatch.setattr(L.jobs, "DEFAULT_JOBS_DIR", tmp_path / "jobs")
    root = tmp_path / "CLIENT DATA"
    config = {"client_export": {"output_dir": str(root), "cleanup": {"permanent": True}}}
    flat = root / "NGC6888_GaryCarl" / "NGC6888_GaryCarl.zip"          # older exports: no date folder
    flat.parent.mkdir(parents=True)
    with zipfile.ZipFile(flat, "w") as zf:
        zf.writestr("NGC6888_GaryCarl/masters/a.fits", b"x")
    t = time.time() - 60 * 86400
    os.utime(flat, (t, t))
    dated, _ = _zip(root, "M31", "20261101_recent", "M31_20261101", 1)

    assert [z["target"] for z in Z.client_zips(config)] == ["M31", "NGC6888_GaryCarl"]
    assert [z["zip"] for z in Z.old_zips(config)] == [flat]
    Z.remove(config, jobs_dir=tmp_path / "jobs")
    assert not flat.exists() and flat.parent.exists()                     # the target folder stays
    assert L.logs(config) == []                                            # no log before, none made
