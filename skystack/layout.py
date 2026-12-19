"""Where everything lives on disk.

With ``data_root`` set in config.yaml (the current layout):

    <data_root>/
        Calibration/
            FLAT/ DARK/ BIAS/                 raw calibration frames, as transferred
            MASTERS/FLAT/ MASTERS/DARK/ MASTERS/BIAS/
        Data/<target>/                        SkyShare's own targets
        Client Data/<target>/                 client targets: same folders as Data/

    <target>/
        LIGHT/<session>/                      raw lights, as transferred
        CALIBRATED/                           calibrated lights (+ calibration_log.json)
        REFERENCE/                            the registration reference (+ .json geometry)
        WORK/                                 everything that can be rebuilt; deleted once a target is done
            registered/                       registered lights waiting for triage (WBPP: registered/<group>/)
            kept/  rejected/                  registered lights kept / rejected in triage
            ln/  drizzle/  color/             local normalization, drizzle data, colour work files
            master/  logs/                    WBPP's output (WBPP's output folder is the target's WORK/)
        TRIAGE/                               triage pages, manifests, returned decisions
        MASTERS/                              masterLight_* (+ previews/)
        PROCESSED/                            post-processed masters (BlurXTerminator, continuum/, color/)
        LOGS/                                 decisions ledger, one log per stack, integration summary
        target.json                           what each pipeline stage last did

A target is a client's when its folder is under Client Data/; moving it there (or
back) is ``move_target``. Without ``data_root`` the older layout is used, with the
LIGHT/, CALIBRATED/ and REGISTERED/ base folders named by their own config keys.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

CALIBRATION = "Calibration"
DATA = "Data"
CLIENT_DATA = "Client Data"
CALIBRATION_KINDS = ("FLAT", "DARK", "BIAS")
# dark flats are darks: a short master dark is the flats' (skystack/flat_darks.py)
KIND_ALIASES = {"DARKFLAT": "DARK", "FLATDARK": "DARK", "DARK FLAT": "DARK", "FLAT DARK": "DARK",
                "DARKFLATS": "DARK", "FLATDARKS": "DARK"}

# folders of a target (new layout), relative to the target's folder
TARGET_DIRS = {
    "light": "LIGHT",
    "calibrated": "CALIBRATED",
    "reference": "REFERENCE",
    "work": "WORK",
    "registered": "WORK/registered",
    "kept": "WORK/kept",
    "rejected": "WORK/rejected",
    "ln": "WORK/ln",
    "trails": "WORK/trails",
    "drizzle": "WORK/drizzle",
    "color_work": "WORK/color",
    "wbpp_master": "WORK/master",
    "wbpp_logs": "WORK/logs",
    "triage": "TRIAGE",
    "master": "MASTERS",
    "processed": "PROCESSED",
    "logs": "LOGS",
}
STATE_FILE = "target.json"

# the same, in the older layout: relative to REGISTERED/<target> unless noted
LEGACY_DIRS = {
    "reference": "reference",
    "work": ".",
    "registered": "registered",
    "kept": "BLINKED",
    "rejected": "REJECTED",
    "ln": "ln",
    "trails": "trails",
    "drizzle": "drizzle_data_tmp",
    "color_work": "color_work",
    "wbpp_master": "master",
    "wbpp_logs": "logs",
    "triage": "triage",
    "master": "master",
    "processed": "processed",
    "logs": "logs",
}
LEGACY_STATE_FILE = "pipeline_state.json"


def data_root(config: Mapping[str, Any]) -> Optional[Path]:
    root = config.get("data_root")
    return Path(root) if root else None


def legacy(config: Mapping[str, Any]) -> bool:
    return data_root(config) is None


# ---------------------------------------------------------------------------
# Calibration frames
# ---------------------------------------------------------------------------

def calibration_dir(root: Path, kind: str) -> Path:
    return Path(root) / CALIBRATION / kind.upper()


def master_calibration_dir(root: Path, kind: str) -> Path:
    return Path(root) / CALIBRATION / "MASTERS" / kind.upper()


def derive(config: Dict[str, Any]) -> Dict[str, Any]:
    """Fill in the calibration folder keys the stacking/calibration scripts read
    (flat_base_dir, flat_master_output, ...) from data_root. Called by load_config,
    so a config with data_root never carries stale copies of them."""
    root = data_root(config)
    if root is None:
        return config
    for kind in CALIBRATION_KINDS:
        k = kind.lower()
        config[f"{k}_base_dir"] = str(calibration_dir(root, kind))
        config[f"{k}_master_output"] = str(master_calibration_dir(root, kind))
    config["local_target"] = str(root)
    # per-target now: nothing may build <base>/<target> from these any more
    for key in ("light_base_dir", "calibrated_output_dir", "registered_output_dir", "masters_dir"):
        config.pop(key, None)
    return config


# ---------------------------------------------------------------------------
# Targets
# ---------------------------------------------------------------------------

def _legacy_registered_base(config: Mapping[str, Any]) -> Path:
    return Path(config.get("registered_output_dir") or config.get("masters_dir"))


def legacy_client_targets(config: Mapping[str, Any]) -> List[str]:
    return list((config.get("client_export", {}) or {}).get("client_targets") or [])


# "<target> for <client>" (e.g. "M42 for Client 1"): N.I.N.A.'s target name for a client's
# sessions. Such a target is always a client's.
_FOR_CLIENT = re.compile(r"\S\s+for\s+\S", re.IGNORECASE)


def named_for_client(target: str) -> bool:
    """The name has the word "for" in the middle: "M42 for Client 1"."""
    return bool(_FOR_CLIENT.search(str(target or "").strip()))


def target_root(config: Mapping[str, Any], target: str) -> Path:
    """The target's folder: under Client Data/ if it's there, else under Data/. A new target
    named "<target> for <client>" goes under Client Data/ (unless Data/ has it already)."""
    root = data_root(config)
    if root is None:
        return _legacy_registered_base(config) / target
    client = root / CLIENT_DATA / target
    own = root / DATA / target
    if client.exists() or (named_for_client(target) and not own.exists()):
        return client
    return own


def is_client(config: Mapping[str, Any], target: str) -> bool:
    """Under Client Data/ (or listed in client_export.client_targets in the older layout),
    or named "<target> for <client>", which is always a client's."""
    if named_for_client(target):
        return True
    root = data_root(config)
    if root is None:
        return target in legacy_client_targets(config)
    return (root / CLIENT_DATA / target).exists()


def target_names(config: Mapping[str, Any]) -> List[str]:
    """Every target with a LIGHT folder (both Data/ and Client Data/), sorted."""
    root = data_root(config)
    if root is None:
        base = Path(config["light_base_dir"])
        return sorted(p.name for p in base.iterdir() if p.is_dir()) if base.exists() else []
    names = set()
    for group in (DATA, CLIENT_DATA):
        base = root / group
        if base.exists():
            names |= {p.name for p in base.iterdir() if p.is_dir() and (p / "LIGHT").is_dir()}
    return sorted(names)


def light_dir(config: Mapping[str, Any], target: str) -> Path:
    if legacy(config):
        return Path(config["light_base_dir"]) / target
    return target_root(config, target) / TARGET_DIRS["light"]


def calibrated_dir(config: Mapping[str, Any], target: str) -> Path:
    if legacy(config):
        return Path(config["calibrated_output_dir"]) / target
    return target_root(config, target) / TARGET_DIRS["calibrated"]


def target_dir(config: Mapping[str, Any], target: str, name: str) -> Path:
    """One of the folders in TARGET_DIRS for this target, in either layout."""
    if legacy(config):
        rel = LEGACY_DIRS[name]
        return target_root(config, target) if rel == "." else target_root(config, target) / rel
    return target_root(config, target) / TARGET_DIRS[name]


def state_file(config: Mapping[str, Any], target: str) -> Path:
    return target_root(config, target) / (LEGACY_STATE_FILE if legacy(config) else STATE_FILE)


def transfer_destination(config: Mapping[str, Any], rel: Path) -> Path:
    """Where auto_transfer puts a file found at <dropbox_source>/<rel>:
    LIGHT/<target>/<rest> goes to the target's LIGHT/<rest> (Client Data/ if the target
    is a client's; a renamed target's old name goes to the renamed target),
    FLAT|DARK|BIAS/<rest> to Calibration/<kind>/<rest> (DARKFLAT/ etc. to DARK/)."""
    rel = Path(rel)
    root = data_root(config)
    if root is None:
        return Path(config["local_target"]) / rel
    top = rel.parts[0].upper()
    top = KIND_ALIASES.get(top, top)
    if top == "LIGHT" and len(rel.parts) >= 3:
        from skystack.rename_target import resolve

        return light_dir(config, resolve(config, rel.parts[1])) / Path(*rel.parts[2:])
    if top in CALIBRATION_KINDS:
        return calibration_dir(root, top) / Path(*rel.parts[1:])
    return root / rel


# ---------------------------------------------------------------------------
# Rewriting stored paths (after folders move)
# ---------------------------------------------------------------------------

def _norm(p: Any) -> str:
    return os.path.normcase(os.path.normpath(str(p)))


class PathMap:
    """old folder -> new folder; maps any path at or under an old folder, longest match first."""

    def __init__(self, pairs: Iterable[Tuple[Path, Path]]):
        self.pairs = sorted(((_norm(o), Path(n)) for o, n in pairs), key=lambda x: -len(x[0]))

    def __call__(self, value: str) -> Optional[str]:
        if not isinstance(value, str) or not value or ("/" not in value and "\\" not in value):
            return None
        v = _norm(value)
        for old, new in self.pairs:
            if v == old or v.startswith(old + os.sep):
                rest = os.path.normpath(str(value))[len(old):].lstrip("\\/")
                out = new / rest if rest else new
                return str(out).replace("\\", "/") if "/" in value and "\\" not in value else str(out)
        return None

    def __bool__(self):
        return bool(self.pairs)


def rewrite_obj(obj: Any, fix: Callable[[str], Optional[str]]) -> Tuple[Any, int]:
    """Every string in a JSON structure that's a path under a moved folder, rewritten."""
    if isinstance(obj, dict):
        n, out = 0, {}
        for k, v in obj.items():
            out[k], m = rewrite_obj(v, fix)
            n += m
        return out, n
    if isinstance(obj, list):
        n, out = 0, []
        for v in obj:
            v2, m = rewrite_obj(v, fix)
            out.append(v2)
            n += m
        return out, n
    new = fix(obj) if isinstance(obj, str) else None
    return (new, 1) if new is not None else (obj, 0)


def rewrite_json_files(files: Iterable[Path], fix: Callable[[str], Optional[str]], apply: bool = True) -> int:
    """Rewrite paths in JSON files. Returns how many values changed."""
    total = 0
    for f in files:
        try:
            data = json.loads(Path(f).read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        new, n = rewrite_obj(data, fix)
        if n and apply:
            Path(f).write_text(json.dumps(new, indent=2, default=str), encoding="utf-8")
        total += n
    return total


DB_PATH_COLUMNS = (
    ("light_frames", "local_file_path"),
    ("calibration_frames", "local_file_path"),
    ("master_calibrations", "file_path"),
    ("frame_metrics", "file_path"),
    ("frame_index", "raw_path"),
    ("frame_index", "calibrated_path"),
)


def rewrite_db(db_path: Path, fix: Callable[[str], Optional[str]], apply: bool = True) -> int:
    """Rewrite stored paths in skystack.db. Returns how many values changed."""
    import sqlite3

    if not Path(db_path).exists():
        return 0
    conn = sqlite3.connect(db_path)
    total = 0
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table, col in DB_PATH_COLUMNS:
            if table not in tables:
                continue
            changes = [(new, rowid) for rowid, value in conn.execute(f"SELECT rowid, {col} FROM {table}")
                       for new in [fix(value)] if new is not None]
            total += len(changes)
            if apply and changes:
                conn.executemany(f"UPDATE OR REPLACE {table} SET {col} = ? WHERE rowid = ?", changes)
        if apply:
            conn.commit()
    finally:
        conn.close()
    return total


def json_files_under(folder: Path) -> List[Path]:
    """The JSON files that may record paths: states, logs, triage manifests and decisions
    (not in WORK/, which holds only rebuildable files)."""
    folder = Path(folder)
    if not folder.exists():
        return []
    return sorted(p for p in folder.rglob("*.json")
                  if not any(part.lower() in ("work", "registered", "blinked", "rejected") for part in
                             p.relative_to(folder).parts[:-1]))


def _registry_files() -> List[Path]:
    from skystack import triage_server

    d = Path(triage_server.REGISTRY_DIR)
    return sorted(d.glob("*.json")) if d.exists() else []


def rewrite_everywhere(fix: PathMap, folders: Iterable[Path], db_path: Path, apply: bool = True) -> Dict[str, int]:
    """After moving folders: rewrite the paths stored in their JSON files, the triage
    server's session registry and skystack.db."""
    files = [f for d in folders for f in json_files_under(d)] + _registry_files()
    return {"json": rewrite_json_files(files, fix, apply), "db": rewrite_db(db_path, fix, apply)}


# ---------------------------------------------------------------------------
# Moving a target between Data/ and Client Data/
# ---------------------------------------------------------------------------

def move_target(config: Mapping[str, Any], target: str, client: bool, db_path: Optional[Path] = None) -> Path:
    """Make a target a client's (move it under Client Data/) or SkyShare's own (under
    Data/), rewriting the paths stored about it. Returns its new folder."""
    root = data_root(config)
    if root is None:
        raise RuntimeError("Moving targets needs data_root in config.yaml (run `run_routine.py migrate-layout`)")
    if not client and named_for_client(target):
        raise ValueError(f"{target!r} is named for a client (\"<target> for <client>\"): it stays a client target. "
                         "Rename it first to make it SkyShare's own.")
    src = target_root(config, target)
    dest = root / (CLIENT_DATA if client else DATA) / target
    if src == dest:
        return dest
    if not src.exists():
        raise FileNotFoundError(f"No folder for {target} under {root}")
    if dest.exists():
        raise FileExistsError(f"{dest} already exists")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dest))
    from skystack.pipeline import SKYSTACK_DIR

    counts = rewrite_everywhere(PathMap([(src, dest)]), [dest], Path(db_path or SKYSTACK_DIR / "skystack.db"))
    logger.info("Moved %s to %s (%d stored paths updated)", target, dest, sum(counts.values()))
    return dest
