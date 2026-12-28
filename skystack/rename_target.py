"""Renaming a target (the owner's, from the dashboard or `run_routine.py rename-target`).

The target's folder (Data/<name> or Client Data/<name>) is renamed, and everything that
records it follows:

    paths    in its own JSON files (target state, ledger, triage pages and decisions,
             calibration log), the triage server's registry, the regroup log and skystack.db
    name     skystack.db (targets, frame_metrics, frame_index), "target" in those files,
             job records (history and queued jobs), export logs, the daily result, each
             device's last-opened target, and its client (skystack/clients.py)

N.I.N.A. keeps sending the target's sessions under its old name, so the old name is kept
as an alias in <data_root>/target_aliases.json: new lights from Dropbox under LIGHT/<old
name>/ go to the renamed target (layout.transfer_destination). Renaming back drops it.

Not renamed: the client's folder in the Dropbox CLIENT DATA (shared with them; exports from
now on go to a folder of the new name), and file names that contain the old name.
A name "<target> for <client>" makes it a client target (it moves under Client Data/).
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

logger = logging.getLogger(__name__)

ALIASES = "target_aliases.json"
_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
NAME_FIELDS = ("target", "source", "dest", "into")   # JSON keys whose value is a target's name
ARGV_FLAGS = ("-t", "--target", "--into")


# ---------------------------------------------------------------------------
# Aliases: old names N.I.N.A. may still send lights under
# ---------------------------------------------------------------------------

def _aliases_path(config: Mapping[str, Any]) -> Optional[Path]:
    from skystack import layout

    root = layout.data_root(config)
    return Path(root) / ALIASES if root else None


def _load(config: Mapping[str, Any]) -> Dict[str, Any]:
    p = _aliases_path(config)
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p and p.exists() else {}
    except (OSError, ValueError):
        return {}


def _save_json(p: Path, data: Any) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
    tmp.replace(p)


def aliases(config: Mapping[str, Any]) -> Dict[str, str]:
    """{old name: current name}."""
    return dict(_load(config).get("aliases") or {})


def resolve(config: Mapping[str, Any], name: str) -> str:
    """The current name of a target that may have been renamed (case-insensitive, as
    Windows folders are)."""
    found = {k.casefold(): v for k, v in aliases(config).items()}
    return found.get(str(name).casefold(), name)


def former_names(config: Mapping[str, Any], target: str) -> List[str]:
    return sorted(k for k, v in aliases(config).items() if v == target)


# ---------------------------------------------------------------------------
# Checking a new name
# ---------------------------------------------------------------------------

def check_name(config: Mapping[str, Any], old: str, new: str) -> str:
    """The new name, cleaned; raises ValueError if it can't be used."""
    from skystack import layout

    new = " ".join(str(new or "").split())
    if not new:
        raise ValueError("The new name is empty.")
    if new == old:
        raise ValueError("That's its name already.")
    if _BAD.search(new):
        raise ValueError('A name can\'t have any of  < > : " / \\ | ? *')
    if new.endswith(".") or new in (".", "..") or new.split(".")[0].casefold() in _RESERVED:
        raise ValueError(f"{new!r} can't be a folder name on Windows.")
    if len(new) > 80:
        raise ValueError("Keep the name under 80 characters (Windows paths get too long).")
    root = layout.data_root(config)
    same = new.casefold() == old.casefold()   # only the case changes
    for group in (layout.DATA, layout.CLIENT_DATA):
        if not same and (Path(root) / group / new).exists():
            raise ValueError(f"There's a target named {new!r} already ({group}/).")
    owner = resolve(config, new)   # an earlier name of some target (fine if it's this one's)
    if owner != new and owner != old:
        raise ValueError(f"{new!r} was {owner}'s name; lights N.I.N.A. sends under it go to {owner}.")
    return new


# ---------------------------------------------------------------------------
# Renaming names stored in JSON and the database
# ---------------------------------------------------------------------------

def rename_fields(obj: Any, old: str, new: str) -> tuple:
    """(obj with every target name field equal to old set to new, how many)."""
    if isinstance(obj, dict):
        n, out = 0, {}
        for k, v in obj.items():
            if k in NAME_FIELDS and v == old:
                out[k], m = new, 1
            else:
                out[k], m = rename_fields(v, old, new)
            n += m
        return out, n
    if isinstance(obj, list):
        n, out = 0, []
        for i, v in enumerate(obj):
            if v == old and i > 0 and obj[i - 1] in ARGV_FLAGS:   # a job's argv: -t <target>
                out.append(new)
                n += 1
                continue
            v2, m = rename_fields(v, old, new)
            out.append(v2)
            n += m
        return out, n
    return obj, 0


def _rename_in_files(files: Iterable[Path], old: str, new: str, values_too: bool = False) -> int:
    total = 0
    for f in files:
        try:
            data = json.loads(Path(f).read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        if values_too and isinstance(data, dict):   # {device: target}
            data, n = {k: (new if v == old else v) for k, v in data.items()}, sum(v == old for v in data.values())
        else:
            data, n = rename_fields(data, old, new)
        if n:
            _save_json(Path(f), data)
            total += n
    return total


def _rename_in_db(db_path: Path, old: str, new: str) -> int:
    if not Path(db_path).exists():
        return 0
    conn = sqlite3.connect(db_path)
    total = 0
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table, col in (("targets", "name"), ("frame_metrics", "target"), ("frame_index", "target")):
            if table in tables:
                total += conn.execute(f"UPDATE OR REPLACE {table} SET {col} = ? WHERE {col} = ?", (new, old)).rowcount
        conn.commit()
    finally:
        conn.close()
    return total


# ---------------------------------------------------------------------------
# Renaming
# ---------------------------------------------------------------------------

def _rename_folder(src: Path, dest: Path) -> None:
    """Rename in place (Data/ and Client Data/ are on the same drive: instant). Never copy:
    shutil.move falls back to copying every file when Windows refuses the rename (a file in
    the folder is open), which for a target takes long enough to be stopped halfway, leaving
    a partial copy under the new name."""
    if dest.exists():
        raise FileExistsError(f"{dest} exists already")
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.rename(src, dest)
    except OSError as e:
        raise RuntimeError(
            f"Windows wouldn't rename {src.name} ({e.strerror or e}). A file in it is probably open: close it "
            "in PixInsight, Explorer or an image viewer (or stop the triage page / a running job on this "
            "target) and rename again. Nothing was changed.") from e


def rename(config: Mapping[str, Any], old: str, new: str, by: Optional[str] = None,
           db_path: Optional[Path] = None, jobs_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Rename a target (see the module notes). Returns {old, new, folder, paths, names}."""
    from skystack import clients, export_log, jobs, layout, regroup
    from skystack.pipeline import SKYSTACK_DIR

    root = layout.data_root(config)
    if root is None:
        raise RuntimeError("Renaming targets needs data_root in config.yaml (run `run_routine.py migrate-layout`)")
    if old not in layout.target_names(config):
        raise ValueError(f"No target named {old!r}")
    new = check_name(config, old, new)
    jobs_dir = Path(jobs_dir or jobs.DEFAULT_JOBS_DIR)
    db_path = Path(db_path or SKYSTACK_DIR / "skystack.db")

    src = layout.target_root(config, old)
    group = layout.CLIENT_DATA if (src.parent.name == layout.CLIENT_DATA or layout.named_for_client(new)) \
        else layout.DATA
    dest = Path(root) / group / new
    if src.parent == dest.parent and new.casefold() == old.casefold():   # only the case: via a spare name
        step = src.with_name(f"{old}.renaming")
        _rename_folder(src, step)
        _rename_folder(step, dest)
    else:
        _rename_folder(src, dest)
    logger.info("Renamed %s/%s to %s/%s", src.parent.name, old, group, new)

    # paths first (they're keyed by folder), then names
    fix = layout.PathMap([(src, dest)])
    counts = layout.rewrite_everywhere(fix, [dest], db_path)
    regroup_log = regroup.log_path(config)
    counts["json"] += layout.rewrite_json_files([regroup_log], fix)

    job_files = sorted(jobs_dir.glob("*.json")) if jobs_dir.exists() else []
    last_target = [f for f in job_files if f.name == "ui_last_target.json"]
    named = (layout.json_files_under(dest) + layout._registry_files() + [regroup_log]
             + [f for f in job_files if f not in last_target]
             + (sorted(export_log.log_dir(config).glob("*.json")) if export_log.log_dir(config).exists() else []))
    names = _rename_in_files(named, old, new) + _rename_in_files(last_target, old, new, values_too=True)
    names += _rename_in_db(db_path, old, new)

    data = _load(config)
    table = data.setdefault("aliases", {})
    for k, v in list(table.items()):
        if v == old:
            table[k] = new   # older names follow
    table[old] = new
    for k in [k for k in table if k.casefold() == new.casefold()]:
        table.pop(k)   # renamed back
    data.setdefault("renames", []).append({"old": old, "new": new, "by": by or "owner",
                                           "when": datetime.now().isoformat(timespec="seconds"),
                                           "folder": str(dest)})
    _save_json(_aliases_path(config), data)
    clients.forget_target(config, old, new)

    try:   # the dashboard's target list reads the stats row
        from skystack_db import SkyStackDatabase, compute_target_stats
        from skystack.pipeline import TargetPaths

        with SkyStackDatabase(db_path) as d:
            d.upsert_target_stats(new, compute_target_stats(new, paths=TargetPaths.from_config(config, new)))
    except Exception as e:
        logger.debug("Target stats catch up at the next rescan: %s", e)
    logger.info("%d stored paths and %d stored names updated; lights N.I.N.A. sends as %r go to %r",
                sum(counts.values()), names, old, new)
    return {"old": old, "new": new, "folder": str(dest), "paths": sum(counts.values()), "names": names}
