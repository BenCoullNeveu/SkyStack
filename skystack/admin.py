"""Server administration from the dashboard: restart skystack_server.py, behind a password.

- The password is stored as a salted PBKDF2 hash in skystack_admin.json (not in
  git, not in config.yaml). By default there is none.
- It can only be set, changed or removed from the server PC itself (a direct,
  non-proxied visit: Visitor.local), without the current one. Visits from other
  devices can't change it at all -- set_password checks the visitor, so this
  doesn't rely on the page hiding the controls.
- A restart is a request file that skystack_server.py picks up within a
  second: it stops the dashboard and the triage server and starts itself again,
  so code changes take effect. Jobs are separate processes and keep running.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
ADMIN_FILE = REPO_ROOT / "skystack_admin.json"
RUN_DIR = REPO_ROOT / "pipeline_jobs"
RESTART_REQUEST = RUN_DIR / "restart_request.json"
HEARTBEAT = RUN_DIR / "server_heartbeat.json"
HEARTBEAT_MAX_AGE_S = 30
_ITERATIONS = 200_000


def _read(path: Path) -> Dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write(path: Path, data: Dict[str, Any], attempts: int = 10) -> None:
    """Atomic write. On Windows the replace fails while another process has the file
    open (the dashboard reading it, an indexer, antivirus), so retry briefly."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    for i in range(attempts):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(0.05 * (i + 1))


# ---------------------------------------------------------------------------
# Password
# ---------------------------------------------------------------------------

def _hash(password: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _ITERATIONS).hex()


def has_password(admin_file: Path = ADMIN_FILE) -> bool:
    return bool(_read(admin_file).get("restart_password_hash"))


def check_password(password: Optional[str], admin_file: Path = ADMIN_FILE) -> bool:
    """True if `password` is right, or if no password is set."""
    data = _read(admin_file)
    stored = data.get("restart_password_hash")
    if not stored:
        return True
    if not password:
        return False
    return hmac.compare_digest(_hash(password, bytes.fromhex(data["salt"])), stored)


def set_password(visitor, new_password: Optional[str], admin_file: Path = ADMIN_FILE) -> None:
    """Set (or, with an empty/None password, remove) the restart password.
    Only from the server PC itself; raises PermissionError for anyone else."""
    if not getattr(visitor, "local", False):
        raise PermissionError("The restart password can only be changed on the server computer.")
    data = _read(admin_file)
    if new_password:
        salt = secrets.token_bytes(16)
        data.update({"restart_password_hash": _hash(new_password, salt), "salt": salt.hex(),
                     "changed": datetime.now().isoformat(timespec="seconds")})
    else:
        data.pop("restart_password_hash", None)
        data.pop("salt", None)
        data["changed"] = datetime.now().isoformat(timespec="seconds")
    _write(admin_file, data)


def restart_needs_password(visitor, admin_file: Path = ADMIN_FILE) -> bool:
    """On the server PC no password is asked (it can be changed there without one anyway)."""
    return has_password(admin_file) and not getattr(visitor, "local", False)


# ---------------------------------------------------------------------------
# Restart
# ---------------------------------------------------------------------------

def server_status(heartbeat: Path = HEARTBEAT, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """The running skystack_server.py's heartbeat ({pid, started, ...}), or None if it isn't running."""
    beat = _read(heartbeat)
    if not beat or (now or time.time()) - float(beat.get("time", 0)) > HEARTBEAT_MAX_AGE_S:
        return None
    return beat


def write_heartbeat(started: str, heartbeat: Path = HEARTBEAT) -> bool:
    """Never raises: a status file mustn't be able to stop the server. False if it couldn't be written."""
    try:
        _write(heartbeat, {"pid": os.getpid(), "started": started, "time": time.time()})
        return True
    except OSError:
        return False


def request_restart(visitor, password: Optional[str] = None, request: Path = RESTART_REQUEST,
                    admin_file: Path = ADMIN_FILE, heartbeat: Path = HEARTBEAT,
                    extra: Optional[Dict[str, Any]] = None) -> None:
    """Ask skystack_server.py to restart. Raises PermissionError (wrong password)
    or RuntimeError (no server running to do it). extra goes into the request,
    e.g. {"branch": ...} to restart on another git branch (skystack/branches.py)."""
    if restart_needs_password(visitor, admin_file) and not check_password(password, admin_file):
        time.sleep(1.0)   # slows down guessing
        raise PermissionError("Wrong password.")
    if server_status(heartbeat) is None:
        raise RuntimeError("skystack_server.py isn't running, so there's nothing to restart from here. "
                           "Start it with: python skystack_server.py")
    who = getattr(visitor, "login", None) or ("this PC" if getattr(visitor, "local", False) else "unknown")
    _write(request, {**(extra or {}), "requested_by": who, "time": datetime.now().isoformat(timespec="seconds")})


def take_restart_request(request: Path = RESTART_REQUEST) -> Optional[Dict[str, Any]]:
    """For skystack_server.py: the pending request (removed), or None."""
    if not request.exists():
        return None
    data = _read(request)
    try:
        request.unlink(missing_ok=True)
    except OSError:   # still being written or read: pick it up on the next check
        return None
    return data or {"requested_by": "unknown"}
