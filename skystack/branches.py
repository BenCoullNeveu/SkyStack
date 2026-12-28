"""Test a git branch from the dashboard: switch the server's checkout to it, and restart.

The dashboard's Test page (owner only) asks for a switch with request_switch(): a
restart request that names a branch (skystack/admin.py). skystack_server.py stops
the dashboard and the triage server as for any restart, then hands over to
restart_on_branch(), which runs in the old server process, from code it loaded
before the checkout changed:

  1. git switch <branch>, then git pull --ff-only if it tracks a branch on GitHub
  2. a smoke check: the new branch's dashboard renders its Test page without an error
  3. starts the server again and waits until its heartbeat and dashboard answer

If 2 or 3 fails, it switches back to the previous branch and starts that, so a
broken branch can't lock you out of the dashboard. Every step goes into
pipeline_jobs/branch_switch.json, shown on the Test page.

A branch made before this file existed has no Test page: on it, switch back on
this PC (git switch main, then Restart server in the sidebar).
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
RUN_DIR = REPO_ROOT / "pipeline_jobs"
STATE_FILE = RUN_DIR / "branch_switch.json"
REMOTE = "origin"
MAIN = "main"
MARKER = "skystack/branches.py"      # a branch with this file has the Test page (and can switch back)
GIT_TIMEOUT_S = 60
SMOKE_TIMEOUT_S = 240
START_TIMEOUT_S = 120

logger = logging.getLogger("skystack_server")


class SwitchError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# git
# ---------------------------------------------------------------------------

def git(*args: str, repo: Path = REPO_ROOT, timeout: float = GIT_TIMEOUT_S, check: bool = True,
        strip: bool = True) -> str:
    """Runs git in the repo; its stdout (stripped, unless strip=False). SwitchError with git's message when it fails."""
    try:
        r = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace",
                           env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})   # never wait on a password prompt
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SwitchError(f"git {' '.join(args)}: {e}") from e
    if check and r.returncode != 0:
        raise SwitchError((r.stderr or r.stdout).strip() or f"git {' '.join(args)} failed ({r.returncode})")
    return r.stdout.strip() if strip else r.stdout


def current_branch(repo: Path = REPO_ROOT) -> Optional[str]:
    """None when the checkout isn't on a branch (detached HEAD)."""
    name = git("rev-parse", "--abbrev-ref", "HEAD", repo=repo)
    return None if name == "HEAD" else name


def fetch(repo: Path = REPO_ROOT) -> None:
    git("fetch", "--prune", REMOTE, repo=repo, timeout=120)


def uncommitted(repo: Path = REPO_ROOT) -> List[str]:
    """Tracked files with changes not committed (they go along to the other branch, or stop the switch)."""
    out = git("status", "--porcelain", "--untracked-files=no", repo=repo, strip=False)   # " M x": keep the space
    return [line[3:] for line in out.splitlines() if line.strip()]


def _count(spec: str, repo: Path) -> List[int]:
    try:
        left, right = git("rev-list", "--left-right", "--count", spec, repo=repo).split()
        return [int(left), int(right)]
    except (SwitchError, ValueError):
        return [0, 0]


def list_branches(repo: Path = REPO_ROOT) -> List[Dict[str, Any]]:
    """Every branch here or on GitHub, newest commit first:
    {name, local, remote, current, date, subject, upstream, ahead, behind (vs its GitHub copy),
     ahead_main, behind_main, has_test_page}."""
    fmt = "%(refname)%09%(refname:short)%09%(committerdate:iso-strict)%09%(subject)%09%(upstream:short)"
    out = git("for-each-ref", f"--format={fmt}", "refs/heads", f"refs/remotes/{REMOTE}", repo=repo)
    current = current_branch(repo)
    found: Dict[str, Dict[str, Any]] = {}
    for line in out.splitlines():
        full, short, date, subject, upstream = (line.split("\t") + [""] * 5)[:5]
        if full.startswith("refs/remotes/"):
            name = short[len(REMOTE) + 1:]
            if name in ("", "HEAD"):
                continue
            ref_kind = "remote"
        else:
            name, ref_kind = short, "local"
        b = found.setdefault(name, {"name": name, "local": False, "remote": False, "upstream": None})
        b[ref_kind] = True
        if ref_kind == "local" or not b.get("date"):   # the local copy's commit when there is one
            b.update(date=date, subject=subject, ref=short)
        if ref_kind == "local":
            b["upstream"] = upstream or None
    main_ref = MAIN if MAIN in found and found[MAIN]["local"] else f"{REMOTE}/{MAIN}"
    for b in found.values():
        b["current"] = b["name"] == current
        b["behind"], b["ahead"] = _count(f"{b['upstream']}...{b['name']}", repo) if b["upstream"] else (0, 0)
        b["behind_main"], b["ahead_main"] = _count(f"{main_ref}...{b['ref']}", repo)
        b["has_test_page"] = has_test_page(b["ref"], repo)
    return sorted(found.values(), key=lambda b: b.get("date") or "", reverse=True)


def has_test_page(ref: str, repo: Path = REPO_ROOT) -> bool:
    try:
        git("cat-file", "-e", f"{ref}:{MARKER}", repo=repo)
        return True
    except SwitchError:
        return False


def switch(branch: str, repo: Path = REPO_ROOT, pull: bool = True) -> List[str]:
    """Checks out `branch` (a local one, or one only on GitHub: it gets a local copy that
    tracks it), then fast-forwards it to GitHub's. Returns notes for the log."""
    notes = []
    try:
        fetch(repo)
    except SwitchError as e:
        notes.append(f"Couldn't fetch from GitHub, using what's on this PC: {e}")
    if branch != current_branch(repo):
        git("switch", branch, repo=repo)
        notes.append(f"Switched to {branch} ({git('rev-parse', '--short', 'HEAD', repo=repo)})")
    if pull and git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}", repo=repo, check=False):
        before = git("rev-parse", "--short", "HEAD", repo=repo)
        try:
            git("merge", "--ff-only", "@{u}", repo=repo)
            after = git("rev-parse", "--short", "HEAD", repo=repo)
            if after != before:
                notes.append(f"Updated {branch} from GitHub: {before} -> {after}")
        except SwitchError as e:
            notes.append(f"Not updated from GitHub (it has diverged; left as it is here): {e}")
    return notes


# ---------------------------------------------------------------------------
# State (pipeline_jobs/branch_switch.json)
# ---------------------------------------------------------------------------

def last_switch(state_file: Path = STATE_FILE) -> Dict[str, Any]:
    from skystack import admin
    return admin._read(state_file)


def _record(state: Dict[str, Any], state_file: Path, status: str, note: str = "") -> None:
    from skystack import admin
    state["status"] = status
    if note:
        state.setdefault("log", []).append(f"{datetime.now():%H:%M:%S} {note}")
        (logger.warning if status in ("failed", "reverted", "broken") else logger.info)("Branch switch: %s", note)
    try:
        admin._write(state_file, state)
    except OSError as e:   # the switch goes on without its record
        logger.warning("Couldn't write %s: %s", state_file, e)


# ---------------------------------------------------------------------------
# Asking for a switch (the dashboard)
# ---------------------------------------------------------------------------

def request_switch(visitor, branch: str, password: Optional[str] = None, repo: Path = REPO_ROOT,
                   running_job: Optional[Callable[[], Any]] = None, **restart_kw) -> None:
    """Asks skystack_server.py to switch to `branch` and restart. PermissionError (not the
    owner, wrong password), ValueError (no such branch) or RuntimeError (a job is running,
    or no server to do it)."""
    from skystack import admin, jobs

    if getattr(visitor, "role", None) != "owner":
        raise PermissionError("Only the owner can switch branches.")
    names = {b["name"] for b in list_branches(repo)}
    if branch not in names:
        raise ValueError(f"There's no branch {branch!r} here or on GitHub.")
    job = (running_job or jobs.running_job)()
    if job:
        raise RuntimeError(f"A {job.get('stage')} job is running. Switch once it's done: it would carry on "
                           "with the other branch's scripts.")
    admin.request_restart(visitor, password, extra={"branch": branch}, **restart_kw)


# ---------------------------------------------------------------------------
# Doing it (skystack_server.py, after stopping the dashboard and triage server)
# ---------------------------------------------------------------------------

# Run with the new branch's files, from a string this (old) process holds: the
# checkout may no longer have this module. Renders the Test page as this PC.
SMOKE_SCRIPT = r'''
import os, sys
sys.path.insert(0, os.getcwd())
try:
    from skystack import remote_access as ra
    _real = ra.identify
    ra.identify = lambda h, a, act_as=None, address=None: _real({"host": "localhost"}, a, act_as=act_as,
                                                                 address=address)
except Exception:
    pass
try:
    from skystack import jobs
    jobs.start_next_queued = lambda *a, **k: None   # the check mustn't start anything
except Exception:
    pass
from streamlit.testing.v1 import AppTest
at = AppTest.from_file(os.path.join(os.getcwd(), "skystack_ui.py"), default_timeout=%d)
at.query_params["page"] = "test"
at.run()
if at.exception:
    e = at.exception[0]
    print(e.message)
    print("\n".join((e.stack_trace or [])[-6:]))
    sys.exit(1)
print("ok")
'''


def smoke_check(repo: Path = REPO_ROOT) -> Optional[str]:
    """None when the checked-out dashboard renders; else why not."""
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "SKYSTACK_LAST_TARGETS": str(Path(tmp) / "last_target.json"),
               "PYTHONIOENCODING": "utf-8"}
        try:
            r = subprocess.run([sys.executable, "-c", SMOKE_SCRIPT % (SMOKE_TIMEOUT_S - 20)], cwd=repo, env=env,
                               capture_output=True, text=True, timeout=SMOKE_TIMEOUT_S,
                               encoding="utf-8", errors="replace")
        except subprocess.TimeoutExpired:
            return f"the dashboard didn't render within {SMOKE_TIMEOUT_S} s"
    if r.returncode == 0:
        return None
    lines = [ln for ln in (r.stdout + "\n" + r.stderr).splitlines()
             if ln.strip() and "ScriptRunContext" not in ln]
    return "the dashboard fails to render: " + " | ".join(lines[-8:])[-1500:]


def _healthy(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/_stcore/health", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def wait_until_up(proc: subprocess.Popen, dashboard_port: int, timeout: float = START_TIMEOUT_S) -> Optional[str]:
    """None once the new server writes its heartbeat and its dashboard answers; else why not."""
    from skystack import admin

    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if proc.poll() is not None:
            return f"skystack_server.py exited at start (code {proc.returncode})"
        beat = admin.server_status()
        if beat and beat.get("pid") == proc.pid and _healthy(dashboard_port):
            return None
        time.sleep(1)
    return f"skystack_server.py didn't come up within {timeout:.0f} s"


def kill_tree(proc: subprocess.Popen) -> None:
    import psutil
    try:
        parent = psutil.Process(proc.pid)
        for p in [*parent.children(recursive=True), parent]:
            try:
                p.kill()
            except psutil.Error:
                pass
    except psutil.Error:
        pass
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        pass


def restart_on_branch(request: Dict[str, Any], start: Callable[[], subprocess.Popen], dashboard_port: int,
                      repo: Path = REPO_ROOT, state_file: Path = STATE_FILE,
                      check: Callable[[Path], Optional[str]] = smoke_check,
                      wait: Callable[..., Optional[str]] = wait_until_up) -> Dict[str, Any]:
    """Switch, check, start; back to the previous branch if the new one doesn't come up.
    `start` starts skystack_server.py again. Returns the final state (also in state_file)."""
    target = request["branch"]
    previous = current_branch(repo)
    state: Dict[str, Any] = {"from": previous, "to": target, "requested_by": request.get("requested_by"),
                             "time": datetime.now().isoformat(timespec="seconds"), "log": []}
    _record(state, state_file, "switching", f"{previous} -> {target}, asked by {request.get('requested_by')}")
    try:
        for note in switch(target, repo):
            _record(state, state_file, "switching", note)
    except SwitchError as e:
        _record(state, state_file, "failed", f"Couldn't switch, staying on {previous}: {e}")
        start()
        return state
    state["commit"] = git("rev-parse", "--short", "HEAD", repo=repo, check=False)

    _record(state, state_file, "checking", "Checking the dashboard renders")
    why = check(repo)
    proc = None
    if why is None:
        _record(state, state_file, "starting", "Starting the server")
        proc = start()
        why = wait(proc, dashboard_port)
    if why is None:
        _record(state, state_file, "ok", f"Running on {target} ({state['commit']})")
        return state

    _record(state, state_file, "reverting", f"{target} doesn't work: {why}")
    if proc is not None:
        kill_tree(proc)
    if previous is None:
        _record(state, state_file, "broken", "Can't switch back: the checkout wasn't on a branch before. "
                "Fix it on this PC (git switch main), then start skystack_server.py.")
        start()
        return state
    try:
        switch(previous, repo, pull=False)
    except SwitchError as e:
        _record(state, state_file, "broken", f"Couldn't switch back to {previous}: {e}. Fix it on this PC "
                f"(git switch {previous}), then start skystack_server.py.")
        start()
        return state
    start()
    _record(state, state_file, "reverted", f"Back on {previous}")
    return state
