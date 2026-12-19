"""Transfer from Dropbox: a file that's still in Dropbox but already at the destination
is left from a transfer that didn't finish, so the Dropbox copy replaces it."""
from __future__ import annotations

import pytest

import auto_transfer as at
from astro_utils import file_ops


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    src, dst = tmp_path / "dropbox", tmp_path / "local"
    (src / "LIGHT" / "T").mkdir(parents=True)
    monkeypatch.setattr(at.layout, "legacy", lambda config: True)   # dest/<rel path>
    monkeypatch.setattr(file_ops, "ensure_local", lambda f: None)
    monkeypatch.setattr(at, "REVERSE_TRANSFER", False)
    return src, dst


def _transfer(src, dst):
    at.transfer_files(src, dst, ["LIGHT"], delete_after_transfer=True, cleanup_sources=False,
                      specific_dir_keywords=None)


def test_incomplete_earlier_copy_is_replaced(dirs):
    src, dst = dirs
    (src / "LIGHT" / "T" / "a.fits").write_bytes(b"complete frame")
    (src / "LIGHT" / "T" / "b.fits").write_bytes(b"new frame")
    partial = dst / "LIGHT" / "T" / "a.fits"
    partial.parent.mkdir(parents=True)
    partial.write_bytes(b"compl")

    _transfer(src, dst)

    assert partial.read_bytes() == b"complete frame"
    assert (dst / "LIGHT" / "T" / "b.fits").read_bytes() == b"new frame"
    assert not list(src.rglob("*.fits"))                 # moved: gone from Dropbox
    assert not list(dst.rglob("*.part"))


def test_reverse_transfer_keeps_existing(dirs, monkeypatch):
    src, dst = dirs
    monkeypatch.setattr(at, "REVERSE_TRANSFER", True)
    (src / "LIGHT" / "T" / "a.fits").write_bytes(b"local")
    existing = dst / "LIGHT" / "T" / "a.fits"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"in dropbox")

    _transfer(src, dst)

    assert existing.read_bytes() == b"in dropbox"


def test_interrupted_copy_leaves_no_file_under_the_real_name(tmp_path, monkeypatch):
    src, dst = tmp_path / "a.fits", tmp_path / "out" / "a.fits"
    src.write_bytes(b"data")
    dst.parent.mkdir()
    monkeypatch.setattr(file_ops, "ensure_local", lambda f: None)

    def broken_copy(a, b):
        open(b, "wb").write(b"da")
        raise OSError("network drive went away")

    monkeypatch.setattr(file_ops.shutil, "copy2", broken_copy)
    monkeypatch.setattr(file_ops.time, "sleep", lambda s: None)
    with pytest.raises(OSError):
        file_ops.move_with_retry(src, dst, delete_after_transfer=True, retries=2)
    assert not dst.exists() and src.exists()             # nothing half-written; Dropbox copy kept
