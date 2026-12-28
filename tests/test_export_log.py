"""Export logs: what each client zip held, kept after the zip is cleaned up, to make it again."""
import json
import os
import time
import zipfile
from datetime import datetime, timedelta

from skystack import export_log as L
from skystack import pipeline as P
from skystack import zip_cleanup as Z
from tests.test_pipeline import TARGET, _stacked_once, tree  # noqa: F401  (fixture)


def _age(path, days):
    t = time.time() - days * 86400
    os.utime(path, (t, t))


def test_exports_are_logged_kept_when_cleaned_up_and_can_be_made_again(tree, tmp_path, monkeypatch):  # noqa: F811
    config, paths, *_ = tree
    monkeypatch.setattr(L.jobs, "DEFAULT_JOBS_DIR", tmp_path / "jobs")   # where logs go without data_root
    jobs_dir = tmp_path / "jobs"
    config = {**config, "client_export": {**config["client_export"], "cleanup": {"permanent": True}}}
    _stacked_once(config, paths, tmp_path)

    out = P.stage_export(config, TARGET, include_raw_lights="kept", include_rejected=True, separate_rejected=True)
    (log,) = L.logs(config, TARGET)
    assert log["zip"] == str(out) and log["settings"]["include_raw_lights"] == "kept"
    assert log["settings"]["include_rejected"] and log["settings"]["separate_rejected"]
    assert sorted(n for n, _ in log["files"]) == sorted(zipfile.ZipFile(out).namelist())
    assert all(src for name, src in log["files"] if not name.endswith(".csv"))
    assert log["command"][:4] == ["python", "run_routine.py", "export", "-t"] and "--rejected" in log["command"]

    # re-exporting to the same zip: the earlier log is marked replaced
    P.stage_export(config, TARGET, include_raw_lights="kept")
    logs = L.logs(config, TARGET)
    assert len(logs) == 2 and logs[1]["replaced"] and not logs[0]["replaced"]

    # the clean tool: 10 days by default, the zip goes, its log stays (marked deleted)
    _age(out, 9)
    assert Z.old_zips(config, jobs_dir=jobs_dir) == []
    _age(out, 11)
    r = Z.remove(config, by="owner", jobs_dir=jobs_dir)
    assert r["removed"] == [str(out)] and not out.exists()
    newest = L.logs(config, TARGET)[0]
    assert newest["deleted"] and newest["deleted_by"] == "owner"

    # made again from its log
    opts = L.recreate_options(config, newest)
    assert opts.pop("note") == "" and opts["include_raw_lights"] == "kept" and opts["dataset"] is None
    again = P.stage_export(config, TARGET, **opts)
    assert sorted(zipfile.ZipFile(again).namelist()) == sorted(n for n, _ in newest["files"])

    # logs go 180 days after their zip was deleted or replaced
    later = datetime.now() + timedelta(days=181)
    assert len(L.prune(config, 180, now=later)) == 2 and len(L.logs(config, TARGET)) == 1   # the live one stays


def test_the_zip_age_can_be_set_in_the_dashboard_and_put_back(tmp_path):
    jobs_dir = tmp_path / "jobs"
    config = {"client_export": {"cleanup": {"max_age_days": 10}}}
    assert Z.settings(config, jobs_dir)["max_age_days"] == 10 and not Z.settings(config, jobs_dir)["overridden"]
    Z.set_max_age(45, "owner", jobs_dir)
    s = Z.settings(config, jobs_dir)
    assert s["max_age_days"] == 45 and s["default_max_age_days"] == 10 and s["overridden"]["by"] == "owner"
    Z.set_max_age(None, "owner", jobs_dir)
    assert Z.settings(config, jobs_dir)["max_age_days"] == 10
    assert json.loads((jobs_dir / Z.STATE_FILE).read_text())["max_age_days"] is None
