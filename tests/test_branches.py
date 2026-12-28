"""Switching the server's git branch from the Test page: git, the request, and the way back."""
import json
import subprocess

import pytest

from skystack import admin, branches
from skystack.remote_access import Visitor

HERE = Visitor(None, None, "owner", True, on_this_pc=True)
REMOTE_OWNER = Visitor("me@example.com", "Me", "owner", False)
COLLAB = Visitor("ann@example.com", "Ann", "collaborator", False)


def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo, name, text, msg):
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", msg)


@pytest.fixture
def repos(tmp_path, monkeypatch):
    """origin (bare, like GitHub) with main, feat (has the Test page) and old (doesn't);
    work: a clone on main, like the server's checkout."""
    empty = tmp_path / "gitconfig"
    empty.write_text("")
    for k, v in {"GIT_CONFIG_GLOBAL": str(empty), "GIT_CONFIG_NOSYSTEM": "1",
                 "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                 "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}.items():
        monkeypatch.setenv(k, v)
    origin, seed, work = tmp_path / "origin.git", tmp_path / "seed", tmp_path / "work"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(seed))
    _commit(seed, "a.txt", "1", "first")
    _commit(seed, branches.MARKER, "# test page", "test page")
    _git(seed, "push", "-q", "origin", "main")
    _git(seed, "switch", "-q", "-c", "feat")
    _commit(seed, "b.txt", "feature", "feature work")
    _git(seed, "push", "-q", "origin", "feat")
    _git(seed, "switch", "-q", "-c", "old", "main~1")
    _commit(seed, "c.txt", "old", "old work")
    _git(seed, "push", "-q", "origin", "old")
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    return {"origin": origin, "seed": seed, "work": work}


def test_list_branches(repos):
    work = repos["work"]
    found = {b["name"]: b for b in branches.list_branches(work)}
    assert set(found) == {"main", "feat", "old"}
    assert found["main"]["current"] and found["main"]["local"] and found["main"]["remote"]
    assert not found["feat"]["local"] and found["feat"]["remote"]           # only on GitHub so far
    assert found["feat"]["ahead_main"] == 1 and found["feat"]["behind_main"] == 0
    assert found["old"]["behind_main"] == 1 and found["old"]["ahead_main"] == 1
    assert found["feat"]["has_test_page"] and not found["old"]["has_test_page"]
    assert branches.current_branch(work) == "main" and branches.uncommitted(work) == []


def test_switch_to_a_github_branch_and_pull_new_commits(repos):
    work, seed = repos["work"], repos["seed"]
    notes = branches.switch("feat", work)
    assert branches.current_branch(work) == "feat" and (work / "b.txt").exists()
    assert any("Switched to feat" in n for n in notes)
    _git(seed, "switch", "-q", "feat")
    _commit(seed, "b.txt", "feature v2", "more feature work")
    _git(seed, "push", "-q", "origin", "feat")
    notes = branches.switch("feat", work)                                   # same branch: an update
    assert (work / "b.txt").read_text() == "feature v2"
    assert any("Updated feat from GitHub" in n for n in notes)


def test_a_clashing_uncommitted_change_stops_the_switch(repos):
    work = repos["work"]
    (work / "c.txt").write_text("mine")                                    # untracked here, tracked in old
    (work / "a.txt").write_text("edited")
    assert branches.uncommitted(work) == ["a.txt"]
    with pytest.raises(branches.SwitchError):
        branches.switch("old", work)
    assert branches.current_branch(work) == "main" and (work / "a.txt").read_text() == "edited"
    branches.switch("feat", work)                                          # no clash: the change goes along
    assert branches.current_branch(work) == "feat" and (work / "a.txt").read_text() == "edited"


def test_request_switch(repos, tmp_path, monkeypatch):
    monkeypatch.setattr(admin.time, "sleep", lambda s: None)
    req, beat = tmp_path / "restart.json", tmp_path / "beat.json"
    kw = dict(repo=repos["work"], request=req, heartbeat=beat, admin_file=tmp_path / "admin.json",
              running_job=lambda: None)
    admin.write_heartbeat("2026-12-27T10:00:00", heartbeat=beat)
    with pytest.raises(PermissionError):
        branches.request_switch(COLLAB, "feat", **kw)
    with pytest.raises(ValueError, match="no branch"):
        branches.request_switch(HERE, "nope", **kw)
    with pytest.raises(RuntimeError, match="calibrate job is running"):
        branches.request_switch(HERE, "feat", **{**kw, "running_job": lambda: {"stage": "calibrate"}})
    assert not req.exists()
    admin.set_password(HERE, "pw", admin_file=kw["admin_file"])
    with pytest.raises(PermissionError, match="Wrong password"):
        branches.request_switch(REMOTE_OWNER, "feat", "bad", **kw)
    branches.request_switch(REMOTE_OWNER, "feat", "pw", **kw)
    assert json.loads(req.read_text())["branch"] == "feat"
    assert admin.take_restart_request(req)["requested_by"] == "me@example.com"


class FakeProc:
    pid = 4242


def _restart(repos, tmp_path, check=None, wait=None):
    started, state_file = [], tmp_path / "switch.json"

    def start():
        started.append(branches.current_branch(repos["work"]))
        return FakeProc()

    state = branches.restart_on_branch({"branch": "feat", "requested_by": "this PC"}, start, 8501,
                                       repo=repos["work"], state_file=state_file,
                                       check=check or (lambda repo: None), wait=wait or (lambda proc, port: None))
    assert json.loads(state_file.read_text())["status"] == state["status"]
    return state, started


def test_restart_on_a_working_branch(repos, tmp_path):
    state, started = _restart(repos, tmp_path)
    assert state["status"] == "ok" and state["from"] == "main" and started == ["feat"]


def test_a_branch_whose_dashboard_fails_to_render_is_left(repos, tmp_path):
    state, started = _restart(repos, tmp_path, check=lambda repo: "the dashboard fails to render: boom")
    assert state["status"] == "reverted" and started == ["main"]           # never started on feat
    assert branches.current_branch(repos["work"]) == "main"
    assert any("boom" in line for line in state["log"])


def test_a_branch_whose_server_doesnt_come_up_is_left(repos, tmp_path, monkeypatch):
    killed = []
    monkeypatch.setattr(branches, "kill_tree", lambda proc: killed.append(proc.pid))
    state, started = _restart(repos, tmp_path, wait=lambda proc, port: "exited at start (code 1)")
    assert state["status"] == "reverted" and started == ["feat", "main"] and killed == [4242]


def test_a_switch_git_refuses_restarts_on_the_same_branch(repos, tmp_path):
    (repos["work"] / "c.txt").write_text("mine")
    started, state_file = [], tmp_path / "switch.json"
    state = branches.restart_on_branch({"branch": "old"}, lambda: started.append(1) or FakeProc(), 8501,
                                       repo=repos["work"], state_file=state_file)
    assert state["status"] == "failed" and started == [1] and branches.current_branch(repos["work"]) == "main"
