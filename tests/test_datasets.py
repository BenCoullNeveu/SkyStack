"""skystack/datasets.py: which masters were current together before each re-stack."""
import json
import os
from datetime import datetime
from types import SimpleNamespace

from skystack import datasets as D

B = "masterLight_BIN-1_EXPOSURE-300.00s_FILTER-B"
L = "masterLight_BIN-1_EXPOSURE-300.00s_FILTER-L"


def _at(p, when):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"m")
    t = datetime.strptime(when, "%Y%m%d%H%M").timestamp()
    os.utime(p, (t, t))


def test_a_filter_not_restacked_keeps_its_master_in_the_set(tmp_path):
    paths = SimpleNamespace(master_dir=tmp_path / "MASTERS", wbpp_master_dir=tmp_path / "MASTERS",
                            logs_dir=tmp_path / "LOGS")
    sup = paths.master_dir / "superseded"
    _at(sup / f"{B}_20261113192311.xisf", "202611121008")   # first stack: B and L
    _at(sup / f"{L}_20261114153019.xisf", "202611121016")   # L not re-stacked until the 14th
    _at(sup / f"{B}_20261114153019.xisf", "202611131924")   # B re-stacked on the 13th
    _at(paths.master_dir / f"{B}.xisf", "202611141540")     # current
    _at(paths.master_dir / f"{L}.xisf", "202611141541")
    logs = paths.logs_dir / "stacks"
    logs.mkdir(parents=True)
    (logs / f"20261113-192600_{B}.json").write_text(json.dumps({
        "filter": "B", "exptime": "300.00", "rejection": "PercentileClip",
        "frames": [{"key": f"k{i}", "registered": f"r/k{i}_r.xisf"} for i in range(5)],
        "result": {"name": "B", "status": "ok", "n_frames": 5}}))

    found = D.superseded_datasets(paths)
    assert [d["id"] for d in found] == ["20261114153019", "20261113192311"]
    newest = {m["name"]: m["path"].name for m in found[0]["masters"]}
    assert newest == {f"{B}.xisf": f"{B}_20261114153019.xisf", f"{L}.xisf": f"{L}_20261114153019.xisf"}
    assert len(found[0]["frames"]) == 5 and found[0]["integration"][0]["output_path"] == f"{B}.xisf"
    first = {m["name"]: m["path"].name for m in found[1]["masters"]}
    assert first == {f"{B}.xisf": f"{B}_20261113192311.xisf", f"{L}.xisf": f"{L}_20261114153019.xisf"}


def _three_stacks(tmp_path):
    paths = SimpleNamespace(master_dir=tmp_path / "MASTERS", wbpp_master_dir=tmp_path / "MASTERS",
                            logs_dir=tmp_path / "LOGS")
    sup = paths.master_dir / "superseded"
    _at(sup / f"{B}_20261113192311.xisf", "202611121008")
    _at(sup / f"{L}_20261114153019.xisf", "202611121016")   # in both earlier sets
    _at(sup / f"{B}_20261114153019.xisf", "202611131924")
    _at(sup / "20261110-120000" / f"{B}.xisf", "202611091200")   # a redo's set
    _at(paths.master_dir / f"{B}.xisf", "202611141540")
    _at(paths.master_dir / f"{L}.xisf", "202611141541")
    return paths, sup


def test_remove_all_but_the_newest_keeps_files_it_shares(tmp_path):
    paths, sup = _three_stacks(tmp_path)
    assert [d["id"] for d in D.superseded_datasets(paths)] == ["20261114153019", "20261113192311",
                                                               "redo-20261110-120000"]
    done = D.remove(paths, keep=1, by="test", permanent=True)
    assert done["removed"] == 2   # the older B, and the redo's B; L is still in the newest set
    assert sorted(p.name for p in sup.rglob("*.xisf")) == [f"{B}_20261114153019.xisf", f"{L}_20261114153019.xisf"]
    assert not (sup / "20261110-120000").exists()
    assert [d["id"] for d in D.superseded_datasets(paths)] == ["20261114153019"]
    log = json.loads((paths.logs_dir / D.REMOVED_LOG).read_text())
    assert log[0]["by"] == "test" and [d["id"] for d in log[0]["datasets"]] == ["20261113192311", "redo-20261110-120000"]


def test_remove_all_leaves_the_current_masters(tmp_path, monkeypatch):
    import sys
    paths, sup = _three_stacks(tmp_path)
    (sup / "stray.txt").write_text("x")
    binned = []
    monkeypatch.setitem(sys.modules, "send2trash", SimpleNamespace(send2trash=lambda p: (binned.append(p), os.remove(p))))
    done = D.remove(paths, keep=0)
    assert done["removed"] == 5 and len(binned) == 5 and not sup.exists()
    assert sorted(p.name for p in paths.master_dir.iterdir()) == [f"{B}.xisf", f"{L}.xisf"]


def test_remove_picked_and_keep_setting(tmp_path):
    paths, sup = _three_stacks(tmp_path)
    done = D.remove(paths, ids=["redo-20261110-120000"], permanent=True)
    assert done["removed"] == 1 and len(D.superseded_datasets(paths)) == 2
    cfg = {"stacking": {"keep_superseded": 2}}
    assert D.keep_setting(cfg, {}) == 2
    assert D.keep_setting(cfg, {"keep_superseded": 0}) == 0
    assert D.keep_setting(cfg, {"keep_superseded": None}) is None
    assert D.keep_setting({}, {}) is None
