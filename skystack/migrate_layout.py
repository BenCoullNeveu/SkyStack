"""Move the older folder layout (LIGHT/<target>, CALIBRATED/<target>,
REGISTERED/<target>/..., FLAT/, DARK/, BIAS/, MASTERS/) to the data_root layout
(skystack/layout.py), in place under the same root.

    plan(config)            what would move where (nothing is touched)
    apply(config)           move it, rewrite the stored paths (JSON files, skystack.db,
                            the triage server's sessions), set data_root in config.yaml
    undo(config)            move everything back from the move log, and unset data_root

Folders are renamed, not copied (same drive): it takes seconds whatever the size.
Every move goes in <root>/layout_migration.json first, so a failed or unwanted
migration can always be undone.
"""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from skystack import layout

logger = logging.getLogger(__name__)

MOVE_LOG = "layout_migration.json"
CONFIG_MARK = "# set by `run_routine.py migrate-layout`"

# REGISTERED/<target>/<name> -> <target folder>/<new name>. Only these rebuildable folders go into
# WORK/ (which clean-work deletes); anything else (final images, comet stacks, ...) into OTHER/
REGISTERED_CHILDREN = {
    "reference": "REFERENCE",
    "registered": "WORK/registered",
    "blinked": "WORK/kept",
    "rejected": "WORK/rejected",
    "triage": "TRIAGE",
    "ln": "WORK/ln",
    "master": "MASTERS",
    "processed": "PROCESSED",
    "pipeline_state.json": layout.STATE_FILE,
    "integration_summary.json": "LOGS/integration_summary.json",
    "color_work": "WORK/color",
    "drizzle_data_tmp": "WORK/drizzle",
    "weights": "WORK/weights",            # WBPP's weights
}
# REGISTERED/<target>/logs/: WBPP's logs, and the ledger/stack logs if they were made there
LOG_CHILDREN = {"decisions.json": "LOGS/decisions.json", "stacks": "LOGS/stacks"}


def _root(config: Mapping[str, Any]) -> Path:
    if config.get("data_root"):
        return Path(config["data_root"])
    return Path(config["local_target"])


def _old_bases(config: Mapping[str, Any]) -> Dict[str, Path]:
    root = Path(config["local_target"])
    return {
        "light": Path(config.get("light_base_dir") or root / "LIGHT"),
        "calibrated": Path(config.get("calibrated_output_dir") or root / "CALIBRATED"),
        "registered": Path(config.get("registered_output_dir") or config.get("masters_dir") or root / "REGISTERED"),
    }


def plan(config: Mapping[str, Any]) -> Dict[str, Any]:
    """{"root", "moves": [(src, dest)], "targets", "clients", "left": [paths left as they are]}."""
    if config.get("data_root"):
        raise RuntimeError(f"data_root is already set ({config['data_root']}): the layout was migrated.")
    root = _root(config)
    bases = _old_bases(config)
    clients = set(layout.legacy_client_targets(config))
    moves: List[Tuple[Path, Path]] = []
    left: List[Path] = []

    names = sorted({p.name for b in bases.values() if b.exists() for p in b.iterdir() if p.is_dir()})
    for t in names:
        dest = root / (layout.CLIENT_DATA if t in clients else layout.DATA) / t
        for kind, sub in (("light", "LIGHT"), ("calibrated", "CALIBRATED")):
            if (bases[kind] / t).is_dir():
                moves.append((bases[kind] / t, dest / sub))
        reg = bases["registered"] / t
        if not reg.is_dir():
            continue
        for child in sorted(reg.iterdir()):
            name = child.name.lower()
            if name == "logs" and child.is_dir():
                for log in sorted(child.iterdir()):
                    moves.append((log, dest / LOG_CHILDREN.get(log.name.lower(), "LOGS/wbpp/" + log.name)))
                continue
            moves.append((child, dest / REGISTERED_CHILDREN.get(name, "OTHER/" + child.name)))

    for kind in layout.CALIBRATION_KINDS:
        raw = Path(config.get(f"{kind.lower()}_base_dir") or Path(config["local_target"]) / kind)
        if raw.is_dir():
            moves.append((raw, layout.calibration_dir(root, kind)))
        master = Path(config.get(f"{kind.lower()}_master_output") or Path(config["local_target"]) / "MASTERS" / kind)
        if master.is_dir():
            moves.append((master, layout.master_calibration_dir(root, kind)))

    moved_from = {layout._norm(s) for s, _ in moves}
    moved_from |= {layout._norm(s.parent) for s, _ in moves}   # REGISTERED/<target>/, emptied entry by entry
    moved_from |= {layout._norm(s.parent.parent) for s, _ in moves if s.parent.name.lower() == "logs"}
    covered = {layout._norm(b) for b in bases.values()} | {layout._norm(Path(config["local_target"]) / "MASTERS")}
    for base in [*bases.values(), Path(config["local_target"]) / "MASTERS"]:
        if base.is_dir():
            left += [p for p in sorted(base.iterdir()) if layout._norm(p) not in moved_from]
    if root.is_dir():
        new = {layout.CALIBRATION.lower(), layout.DATA.lower(), layout.CLIENT_DATA.lower(), MOVE_LOG.lower()}
        left += [p for p in sorted(root.iterdir())
                 if layout._norm(p) not in moved_from | covered and p.name.lower() not in new]
    return {"root": root, "moves": moves, "targets": names, "clients": sorted(clients & set(names)), "left": left}


def _fixer(moves: List[Tuple[Path, Path]], reverse: bool = False) -> layout.PathMap:
    return layout.PathMap([(d, s) if reverse else (s, d) for s, d in moves])


def _json_folders(moves: List[Tuple[Path, Path]], after: bool) -> List[Path]:
    """Folders whose JSON files may record paths (targets' folders, the masters')."""
    out = []
    for s, d in moves:
        p = d if after else s
        if "WORK" in d.parts:   # registered frames and other rebuildable files only
            continue
        if p.is_dir():
            out.append(p)
        elif p.suffix.lower() == ".json":
            out.append(p.parent)
    return list(dict.fromkeys(out))


def _rewrite(config: Mapping[str, Any], moves, fix, folders, apply_: bool, db_path: Optional[Path]) -> Dict[str, int]:
    from skystack.pipeline import SKYSTACK_DIR

    files = [f for d in folders for f in (layout.json_files_under(d) if d.is_dir() else [])]
    files += [d for s, d in moves if d.suffix.lower() == ".json" and d.is_file()]   # pipeline_state -> target.json
    files += layout._registry_files()
    files = list(dict.fromkeys(files))
    return {"json": layout.rewrite_json_files(files, fix, apply_),
            "db": layout.rewrite_db(Path(db_path or SKYSTACK_DIR / "skystack.db"), fix, apply_)}


def dry_run(config: Mapping[str, Any], db_path: Optional[Path] = None) -> Dict[str, Any]:
    p = plan(config)
    p["rewrites"] = _rewrite(config, p["moves"], _fixer(p["moves"]), _json_folders(p["moves"], after=False),
                             False, db_path)
    p["conflicts"] = [(s, d) for s, d in p["moves"] if d.exists()]
    return p


def _move(src: Path, dest: Path, done: List[List[str]]) -> None:
    """Rename src to dest; into an existing folder, one entry at a time."""
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.rename(src, dest)
        done.append([str(src), str(dest)])
        return
    if src.is_dir() and dest.is_dir():
        for child in sorted(src.iterdir()):
            _move(child, dest / child.name, done)
        try:
            src.rmdir()
        except OSError:
            pass
        return
    raise FileExistsError(f"{dest} already exists")


def _save_log(root: Path, log: Dict[str, Any]) -> None:
    p = root / MOVE_LOG
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(log, indent=2), encoding="utf-8")
    tmp.replace(p)


def _check_idle() -> None:
    from skystack import jobs

    job = jobs.running_job()
    if job:
        raise RuntimeError(f"A pipeline job is running ({' '.join(job.get('argv', []))}); "
                           "wait for it to finish before moving folders.")


def apply(config: Mapping[str, Any], config_path: Optional[Path] = None, db_path: Optional[Path] = None,
          check_idle: bool = True) -> Dict[str, Any]:
    """Move everything, rewrite stored paths, set data_root. Returns the move log."""
    if check_idle:
        _check_idle()
    p = plan(config)
    root = p["root"]
    root.mkdir(parents=True, exist_ok=True)
    log = {"started": datetime.now().isoformat(timespec="seconds"), "root": str(root), "moves": [],
           "errors": [], "config": str(config_path) if config_path else None}
    _save_log(root, log)
    for src, dest in p["moves"]:
        try:
            _move(src, dest, log["moves"])
        except OSError as e:
            log["errors"].append({"src": str(src), "dest": str(dest), "error": str(e)})
            logger.error("Couldn't move %s -> %s: %s", src, dest, e)
        _save_log(root, log)
    for base in _old_bases(config).values():   # the old base folders, now empty
        _remove_empty_tree(base)
    _remove_if_empty(Path(config["local_target"]) / "MASTERS")

    moves = [(Path(s), Path(d)) for s, d in log["moves"]]
    log["rewrites"] = _rewrite(config, moves, _fixer(moves), _json_folders(moves, after=True), True, db_path)
    if config_path:
        set_data_root(Path(config_path), root)
    log["finished"] = datetime.now().isoformat(timespec="seconds")
    _save_log(root, log)
    logger.info("Moved %d folders/files (%d errors); %d stored paths rewritten in JSON files, %d in skystack.db",
                len(log["moves"]), len(log["errors"]), log["rewrites"]["json"], log["rewrites"]["db"])
    return log


def undo(config: Mapping[str, Any], config_path: Optional[Path] = None, db_path: Optional[Path] = None,
         check_idle: bool = True) -> Dict[str, Any]:
    """Move everything in the move log back, rewrite the paths back, unset data_root."""
    if check_idle:
        _check_idle()
    root = _root(config)
    p = root / MOVE_LOG
    if not p.exists():
        raise FileNotFoundError(f"No move log at {p}: nothing to undo.")
    log = json.loads(p.read_text(encoding="utf-8"))
    moves = [(Path(s), Path(d)) for s, d in log["moves"]]
    fix = _fixer(moves, reverse=True)
    rewrites = _rewrite(config, moves, fix, _json_folders(moves, after=True), True, db_path)   # before moving back
    errors = []
    for src, dest in reversed(moves):
        try:
            src.parent.mkdir(parents=True, exist_ok=True)
            os.rename(dest, src)
        except OSError as e:
            errors.append({"src": str(dest), "dest": str(src), "error": str(e)})
            logger.error("Couldn't move %s back to %s: %s", dest, src, e)
    for d in sorted({d for _, d in moves} | {d.parent for _, d in moves}, key=lambda x: -len(x.parts)):
        _remove_empty_tree(d)
    for top in (layout.DATA, layout.CLIENT_DATA, layout.CALIBRATION):
        _remove_empty_tree(root / top)
    if config_path:
        set_data_root(Path(config_path), None)
    if not errors:
        p.replace(p.with_name(f"layout_migration_undone_{datetime.now():%Y%m%d%H%M%S}.json"))
    return {"moved_back": len(moves) - len(errors), "errors": errors, "rewrites": rewrites}


def _remove_if_empty(d: Path) -> None:
    try:
        if d.is_dir() and not any(d.iterdir()):
            d.rmdir()
    except OSError:
        pass


def _remove_empty_tree(d: Path) -> None:
    if not d.is_dir():
        return
    for sub in sorted((p for p in d.rglob("*") if p.is_dir()), key=lambda x: -len(x.parts)):
        _remove_if_empty(sub)
    _remove_if_empty(d)


def set_data_root(config_path: Path, root: Optional[Path]) -> None:
    """Add (or with None remove) the data_root line in config.yaml, keeping everything else as written."""
    text = Path(config_path).read_text(encoding="utf-8")
    text = re.sub(rf"^data_root:.*{re.escape(CONFIG_MARK)}\n", "", text, flags=re.MULTILINE)
    if root is not None:
        line = f"data_root: '{root}'  {CONFIG_MARK}\n"
        m = re.search(r"^# === General Settings ===\n", text, flags=re.MULTILINE)
        text = text[:m.end()] + line + text[m.end():] if m else line + text
    Path(config_path).write_text(text, encoding="utf-8")


def describe(p: Dict[str, Any], limit: int = 12) -> str:
    """The dry run, as text."""
    lines = [f"Root: {p['root']}",
             f"{len(p['targets'])} targets ({len(p['clients'])} to Client Data: {', '.join(p['clients']) or '-'})",
             f"{len(p['moves'])} folders/files to move (renamed in place, nothing copied):"]
    for s, d in p["moves"][:limit]:
        lines.append(f"  {s}  ->  {d}")
    if len(p["moves"]) > limit:
        lines.append(f"  ... and {len(p['moves']) - limit} more")
    if p.get("rewrites"):
        lines.append(f"Stored paths to rewrite: {p['rewrites']['json']} in JSON files, {p['rewrites']['db']} in skystack.db")
    if p.get("conflicts"):
        lines.append(f"{len(p['conflicts'])} destinations already exist (merged into, entry by entry):")
        lines += [f"  {d}" for _, d in p["conflicts"][:limit]]
    if p["left"]:
        lines.append(f"Left where they are ({len(p['left'])}):")
        lines += [f"  {x}" for x in p["left"][:limit]]
    return "\n".join(lines)
