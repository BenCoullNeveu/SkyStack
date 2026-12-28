"""Server restart from the dashboard: password rules and the request/heartbeat files."""
import json
import time

import pytest

from skystack import admin
from skystack.remote_access import Visitor

HERE = Visitor(None, None, "owner", True, on_this_pc=True)                       # the server PC
REMOTE = Visitor("ann@example.com", "Ann", "collaborator", False)                 # over Tailscale
TEST_AS = Visitor("ann@example.com", "ann (test)", "collaborator", False, on_this_pc=True)   # ?as= on this PC


@pytest.fixture
def files(tmp_path):
    return {"admin_file": tmp_path / "admin.json"}


def test_no_password_by_default(files):
    assert not admin.has_password(**files)
    assert admin.check_password(None, **files) and admin.check_password("anything", **files)
    assert not admin.restart_needs_password(REMOTE, **files)


def test_only_the_server_pc_can_change_the_password(files):
    for visitor in (REMOTE, TEST_AS):
        with pytest.raises(PermissionError):
            admin.set_password(visitor, "x", **files)
    assert not files["admin_file"].exists()
    admin.set_password(HERE, "s3cret", **files)
    assert admin.has_password(**files)
    assert "s3cret" not in files["admin_file"].read_text()   # stored as a salted hash
    assert admin.check_password("s3cret", **files) and not admin.check_password("nope", **files)
    assert not admin.check_password(None, **files)
    admin.set_password(HERE, "other", **files)                   # no current password needed here
    assert admin.check_password("other", **files) and not admin.check_password("s3cret", **files)
    with pytest.raises(PermissionError):
        admin.set_password(REMOTE, None, **files)                # can't remove it either
    admin.set_password(HERE, None, **files)
    assert not admin.has_password(**files)


def test_restart_request(files, tmp_path, monkeypatch):
    monkeypatch.setattr(admin.time, "sleep", lambda s: None)
    req, beat = tmp_path / "restart.json", tmp_path / "beat.json"
    kw = dict(request=req, heartbeat=beat, **files)
    with pytest.raises(RuntimeError, match="isn't running"):
        admin.request_restart(HERE, **kw)
    admin.write_heartbeat("2026-11-03T15:00:00", heartbeat=beat)
    assert admin.server_status(beat)["started"] == "2026-11-03T15:00:00"
    assert admin.server_status(beat, now=time.time() + 120) is None   # stale heartbeat

    admin.set_password(HERE, "pw", **files)
    assert admin.restart_needs_password(REMOTE, **files) and not admin.restart_needs_password(HERE, **files)
    with pytest.raises(PermissionError, match="Wrong password"):
        admin.request_restart(REMOTE, "bad", **kw)
    assert not req.exists()
    admin.request_restart(REMOTE, "pw", **kw)
    assert json.loads(req.read_text())["requested_by"] == "ann@example.com"
    assert admin.take_restart_request(req)["requested_by"] == "ann@example.com"
    assert not req.exists() and admin.take_restart_request(req) is None
    admin.request_restart(HERE, **kw)                            # no password asked on the server PC
    assert admin.take_restart_request(req)["requested_by"] == "this PC"


def test_heartbeat_write_never_raises(tmp_path, monkeypatch):
    beat = tmp_path / "beat.json"
    calls = []
    real_replace = type(beat).replace

    def flaky_replace(self, target):
        calls.append(1)
        if len(calls) < 3:   # the dashboard has it open for a moment
            raise PermissionError(5, "Access is denied")
        return real_replace(self, target)

    monkeypatch.setattr(type(beat), "replace", flaky_replace)
    monkeypatch.setattr(admin.time, "sleep", lambda s: None)
    assert admin.write_heartbeat("t", heartbeat=beat) and len(calls) == 3   # retried, then written
    assert admin.server_status(beat)["started"] == "t"

    def always_denied(self, target):
        raise PermissionError(5, "Access is denied")

    monkeypatch.setattr(type(beat), "replace", always_denied)
    assert admin.write_heartbeat("t2", heartbeat=beat) is False            # gives up quietly
