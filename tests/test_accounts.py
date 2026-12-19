"""SkyStack accounts: who may manage them, passwords, and remembered devices."""
import pytest

from skystack import accounts as A
from skystack.remote_access import Visitor

HERE = Visitor(None, None, "owner", True, on_this_pc=True)
REMOTE_OWNER = Visitor("me@example.com", "Me", "owner", False, address="100.64.0.20")
PAL = Visitor("pal", "Pal", "collaborator", False, address="100.64.0.9")


@pytest.fixture
def f(tmp_path, monkeypatch):
    monkeypatch.setattr(A.time, "sleep", lambda s: None)
    return tmp_path / "users.json"


def test_only_the_server_pc_manages_accounts(f):
    for who in (REMOTE_OWNER, PAL):
        with pytest.raises(PermissionError, match="server computer"):
            A.add_user(who, "eve", "password123", path=f)
    A.add_user(HERE, "Pal", "password123", "Pal", path=f)
    assert A.users(f) == {"pal": {"name": "Pal", "role": "collaborator", "auto_run": False,
                                  "created": A.users(f)["pal"]["created"]}}
    assert "password123" not in f.read_text()                       # a salted hash only
    with pytest.raises(PermissionError):
        A.update_user(REMOTE_OWNER, "pal", path=f, role="owner")
    A.update_user(HERE, "pal", path=f, auto_run=True)
    assert A.get_user("PAL", f)["auto_run"] is True
    with pytest.raises(PermissionError):
        A.remove_user(PAL, "pal", path=f)


def test_account_rules(f):
    with pytest.raises(ValueError, match="at least 8"):
        A.add_user(HERE, "pal", "short", path=f)
    with pytest.raises(ValueError, match="Username"):
        A.add_user(HERE, "has space", "password123", path=f)
    with pytest.raises(ValueError, match="Role"):
        A.add_user(HERE, "pal", "password123", role="admin", path=f)


def test_passwords(f):
    A.add_user(HERE, "pal", "password123", path=f)
    assert A.check_password("pal", "password123", f) and A.check_password("PAL ", "password123", f)
    assert not A.check_password("pal", "wrong-pass", f) and not A.check_password("nobody", "password123", f)
    with pytest.raises(PermissionError, match="current password"):
        A.set_password(PAL, "pal", "newpassword1", current="wrong-pass", path=f)
    with pytest.raises(PermissionError, match="own password"):
        A.set_password(REMOTE_OWNER, "pal", "newpassword1", current="password123", path=f)
    A.set_password(PAL, "pal", "newpassword1", current="password123", path=f)
    assert A.check_password("pal", "newpassword1", f) and not A.check_password("pal", "password123", f)
    A.set_password(HERE, "pal", "reset-by-owner", path=f)         # the server PC resets without it
    assert A.check_password("pal", "reset-by-owner", f)


def test_devices(f):
    A.add_user(HERE, "pal", "password123", path=f)
    with pytest.raises(PermissionError, match="Wrong username or password"):
        A.sign_in("pal", "nope-nope", "100.64.0.9", path=f)
    with pytest.raises(PermissionError, match="address"):
        A.sign_in("pal", "password123", None, path=f)
    A.sign_in("pal", "password123", "100.64.0.9", "pal@tailnet", path=f)
    A.sign_in("pal", "password123", "100.64.0.10", path=f)
    assert {d["address"] for d in A.devices("pal", f)} == {"100.64.0.9", "100.64.0.10"}
    assert A.device_user("100.64.0.9", "pal@tailnet", path=f) == "pal"
    assert A.device_user("100.64.0.10", "anyone@tailnet", path=f) == "pal"   # no login recorded at sign-in
    A.remove_user(HERE, "pal", path=f)                               # its devices go with it
    assert A.devices(path=f) == [] and A.device_user("100.64.0.9", path=f) is None
