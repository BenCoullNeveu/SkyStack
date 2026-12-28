"""SkyStack sign-in: accounts, and devices remembered by their address.

Remote visitors (through `tailscale serve`, or another device on the network) must
sign in with a SkyStack account. The device's address is then remembered -- on a
tailnet that's the device's fixed Tailscale IP -- so it isn't asked again for
remote_access.remember_days (90). One account can be signed in on several devices;
each is remembered separately and can be signed out on its own. When a remembered
address shows up with a different Tailscale login than at sign-in, it has to sign
in again. The server PC itself (a direct local visit) is the owner and never signs in.

Accounts live in skystack_users.json (not in git): username, display name, role
(owner | collaborator), auto_run (collaborators: their jobs start without the
owner's approval), manage_schedule (may turn the daily Dropbox transfer on/off)
and a salted PBKDF2 password hash. Only the server PC can create
or remove accounts (add_user/remove_user check the visitor, not just the page);
signed-in users can change their own password.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
USERS_FILE = Path(os.environ.get("SKYSTACK_USERS_FILE") or REPO_ROOT / "skystack_users.json")   # tests: elsewhere
ROLES = ("owner", "collaborator")
REMEMBER_DAYS = 90
_ITERATIONS = 200_000
_USERNAME = re.compile(r"^[A-Za-z0-9._@+-]{2,64}$")


def _read(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data.setdefault("users", {})
    data.setdefault("devices", {})
    return data


def _write(path: Path, data: Dict[str, Any]) -> None:
    from skystack.admin import _write as atomic_write   # retried if the file is busy
    atomic_write(Path(path), data)


def _hash(password: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _ITERATIONS).hex()


def _now() -> datetime:
    return datetime.now()


def _local_only(visitor) -> None:
    if not getattr(visitor, "local", False):
        raise PermissionError("Accounts can only be managed on the server computer.")


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------

def users(path: Path = USERS_FILE) -> Dict[str, Dict[str, Any]]:
    """{username: {name, role, auto_run, created}} -- without the password hashes."""
    return {u: {k: v for k, v in e.items() if k not in ("hash", "salt")} for u, e in _read(path)["users"].items()}


def get_user(username: Optional[str], path: Path = USERS_FILE) -> Optional[Dict[str, Any]]:
    return users(path).get((username or "").lower()) if username else None


def add_user(visitor, username: str, password: str, name: str = "", role: str = "collaborator",
             auto_run: bool = False, path: Path = USERS_FILE) -> None:
    """Create (or replace) an account. Server PC only."""
    _local_only(visitor)
    username = (username or "").strip().lower()
    if not _USERNAME.match(username):
        raise ValueError("Username: 2-64 letters, digits or . _ @ + -")
    if role not in ROLES:
        raise ValueError(f"Role must be one of {ROLES}")
    if len(password or "") < 8:
        raise ValueError("Password: at least 8 characters")
    data = _read(path)
    salt = secrets.token_bytes(16)
    data["users"][username] = {"name": (name or "").strip() or username, "role": role, "auto_run": bool(auto_run),
                               "hash": _hash(password, salt), "salt": salt.hex(),
                               "created": _now().isoformat(timespec="seconds")}
    _write(path, data)


def update_user(visitor, username: str, path: Path = USERS_FILE, **changes) -> None:
    """Change name / role / auto_run / manage_schedule. Server PC only."""
    _local_only(visitor)
    data = _read(path)
    e = data["users"].get(username.lower())
    if e is None:
        raise KeyError(username)
    if "role" in changes and changes["role"] not in ROLES:
        raise ValueError(f"Role must be one of {ROLES}")
    e.update({k: v for k, v in changes.items() if k in ("name", "role", "auto_run", "manage_schedule")})
    _write(path, data)


def remove_user(visitor, username: str, path: Path = USERS_FILE) -> None:
    """Delete an account and sign out all its devices. Server PC only."""
    _local_only(visitor)
    data = _read(path)
    data["users"].pop(username.lower(), None)
    data["devices"] = {ip: d for ip, d in data["devices"].items() if d.get("user") != username.lower()}
    _write(path, data)


def check_password(username: str, password: str, path: Path = USERS_FILE) -> bool:
    e = _read(path)["users"].get((username or "").strip().lower())
    if not e or not password:
        _hash("x" * 8, b"0" * 16)   # same work either way, so timing doesn't reveal usernames
        return False
    return hmac.compare_digest(_hash(password, bytes.fromhex(e["salt"])), e["hash"])


def set_password(visitor, username: str, new_password: str, current: Optional[str] = None,
                 path: Path = USERS_FILE) -> None:
    """The user themselves (with their current password) or the server PC (without)."""
    username = username.lower()
    if not getattr(visitor, "local", False):
        if (getattr(visitor, "login", None) or "").lower() != username:
            raise PermissionError("You can only change your own password.")
        if not check_password(username, current or "", path):
            time.sleep(1.0)
            raise PermissionError("The current password is wrong.")
    if len(new_password or "") < 8:
        raise ValueError("Password: at least 8 characters")
    data = _read(path)
    if username not in data["users"]:
        raise KeyError(username)
    salt = secrets.token_bytes(16)
    data["users"][username].update(hash=_hash(new_password, salt), salt=salt.hex())
    _write(path, data)


# ---------------------------------------------------------------------------
# Devices (remembered sign-ins, by address)
# ---------------------------------------------------------------------------

def sign_in(username: str, password: str, address: Optional[str], tailscale_login: Optional[str] = None,
            path: Path = USERS_FILE) -> Dict[str, Any]:
    """Check the password and remember this device's address. Raises PermissionError."""
    if not address:
        raise PermissionError("This device's address is unknown, so it can't be remembered; ask the owner.")
    username = (username or "").strip().lower()
    if not check_password(username, password, path):
        time.sleep(1.0)   # slows down guessing
        raise PermissionError("Wrong username or password.")
    data = _read(path)
    now = _now().isoformat(timespec="seconds")
    data["devices"][address] = {"user": username, "tailscale_login": (tailscale_login or "").lower() or None,
                                "signed_in": now, "last_seen": now}
    _write(path, data)
    return users(path)[username]


def device_user(address: Optional[str], tailscale_login: Optional[str] = None, remember_days: int = REMEMBER_DAYS,
                path: Path = USERS_FILE, touch: bool = True) -> Optional[str]:
    """The account this address is signed in as, or None (never signed in, expired,
    account gone, or now carrying another Tailscale login)."""
    if not address:
        return None
    data = _read(path)
    d = data["devices"].get(address)
    if not d or d.get("user") not in data["users"]:
        return None
    seen = datetime.fromisoformat(d.get("last_seen") or d.get("signed_in"))
    stored, now_login = d.get("tailscale_login"), (tailscale_login or "").lower() or None
    if _now() - seen > timedelta(days=remember_days) or (stored and now_login and stored != now_login):
        data["devices"].pop(address, None)
        _write(path, data)
        return None
    if touch and _now() - seen > timedelta(hours=1):   # sliding expiry, written at most hourly
        d["last_seen"] = _now().isoformat(timespec="seconds")
        _write(path, data)
    return d["user"]


def sign_out(address: Optional[str], path: Path = USERS_FILE) -> None:
    data = _read(path)
    if data["devices"].pop(address or "", None) is not None:
        _write(path, data)


def devices(username: Optional[str] = None, path: Path = USERS_FILE) -> List[Dict[str, Any]]:
    """Remembered devices (all, or one account's), most recent first."""
    out = [{"address": ip, **d} for ip, d in _read(path)["devices"].items() if username in (None, d.get("user"))]
    return sorted(out, key=lambda d: d.get("last_seen") or "", reverse=True)
