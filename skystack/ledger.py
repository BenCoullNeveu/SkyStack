"""What makes a target's masters repeatable once WORK/ is gone.

Registered frames are rebuilt from CALIBRATED/ in minutes, so they live in WORK/ and
can be deleted when a target is done (clean_work). What can't be rebuilt is kept in
LOGS/:

    decisions.json        the triage decision for every frame, by frame key (kept or
                          rejected, by eye or by metric cuts, who, when): frames already
                          decided are never sent to triage again, even with no file left
    stacks/<when>_<master>.json
                          one per master made: the reference it was registered against,
                          the stacking options, rejection, weighting, and every frame in it
    stacks/<when>_<group>.pixinsight.log
                          PixInsight's console output while making it (rejection counts,
                          weights, warnings); can be deleted (delete_console_logs)

When stacking needs kept frames whose registered files were cleaned up, they're
registered again from CALIBRATED/ against the target's current reference
(restore_kept): the same frames, the same geometry, the same master.
"""
from __future__ import annotations

import json
import logging
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

LEDGER = "decisions.json"
KEPT, REJECTED = "kept", "rejected"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def ledger_path(paths) -> Path:
    return paths.logs_dir / LEDGER


def load(paths) -> Dict[str, Any]:
    p = ledger_path(paths)
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            logger.error("Can't read %s: %s", p, e)
            raise
    return {"target": paths.target, "frames": {}}


def _save(paths, ledger: Dict[str, Any]) -> None:
    p = ledger_path(paths)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(ledger, indent=2, default=str), encoding="utf-8")
    tmp.replace(p)


def record(paths, decisions: Mapping[str, Mapping[str, Any]]) -> int:
    """decisions: {frame key: {"decision": "kept"|"rejected", "reason", "by", "session", ...}}.
    A frame decided again keeps its earlier decision in "history"."""
    if not decisions:
        return 0
    ledger = load(paths)
    frames = ledger.setdefault("frames", {})
    when = _now()
    for key, d in decisions.items():
        new = {"when": when, **d}
        old = frames.get(key)
        if old and old.get("decision") != new.get("decision"):
            new["history"] = [*old.get("history", []), {k: v for k, v in old.items() if k != "history"}]
        elif old and old.get("history"):
            new["history"] = old["history"]
        frames[key] = new
    _save(paths, ledger)
    return len(decisions)


def forget(paths, keys, reason: str) -> int:
    """Take frames off the record (they'll be triaged again), keeping what was
    decided under "forgotten". Returns how many had a decision."""
    ledger = load(paths)
    frames = ledger.setdefault("frames", {})
    gone = [k for k in keys if k in frames]
    if not gone:
        return 0
    when = _now()
    ledger.setdefault("forgotten", []).extend({"frame": k, "when": when, "reason": reason, **frames.pop(k)}
                                              for k in gone)
    _save(paths, ledger)
    return len(gone)


def decisions(paths) -> Dict[str, str]:
    """{frame key: "kept" | "rejected"}."""
    return {k: v.get("decision") for k, v in (load(paths).get("frames") or {}).items()}


def keys(paths, decision: Optional[str] = None) -> set:
    return {k for k, v in decisions(paths).items() if decision is None or v == decision}


def record_folder(paths, folder: Path, decision: str, by: str) -> int:
    """Put frames found in kept/ or rejected/ (moved there by hand, or before the
    ledger existed) on record, unless the ledger already has them."""
    from skystack.pipeline import REGISTERED_POSTFIX, _images_under, frame_key

    known = decisions(paths)
    found = {frame_key(p): {"decision": decision, "by": by, "reason": "found in " + folder.name}
             for p in _images_under(folder, exclude_dirs=()) if p.stem.endswith(REGISTERED_POSTFIX)}
    return record(paths, {k: v for k, v in found.items() if k not in known})


def counts_with_cleaned(paths, registered: int, kept: int) -> Tuple[int, int]:
    """Frame counts for the targets table, adding frames on record whose files WORK/
    cleanup removed."""
    from skystack.pipeline import _images_under, frame_key

    on_disk = {frame_key(p) for d in (paths.registered_dir, paths.blinked_dir, paths.rejected_dir)
               for p in _images_under(d, exclude_dirs=())}
    try:
        record_ = decisions(paths)
    except (OSError, ValueError):
        return registered, kept
    gone = {k: v for k, v in record_.items() if k not in on_disk}
    return registered + len(gone), kept + sum(1 for v in gone.values() if v == KEPT)


# ---------------------------------------------------------------------------
# Stack logs
# ---------------------------------------------------------------------------

def stack_log_dir(paths) -> Path:
    return paths.logs_dir / "stacks"


def write_stack_log(paths, group: Mapping[str, Any], result: Mapping[str, Any], options: Mapping[str, Any],
                    reference: Mapping[str, Any]) -> Path:
    """One master's recipe: what it took to make it, frame by frame."""
    from skystack.pipeline import frame_key

    out = Path(result.get("output_path") or group["output_path"])
    log = {
        "format": "skystack-stack-log/1",
        "target": paths.target,
        "made": _now(),
        "master": str(out),
        "drizzled_master": str(group["drizzle"]["output_path"]) if group.get("drizzle") else None,
        "group": group["name"], "filter": group.get("filter"), "exptime": group.get("exptime"),
        "reference": {k: reference.get(k) for k in ("id", "reference", "mode", "source_frame")},
        "options": dict(options),
        "rejection": group.get("rejection"), "rejection_params": group.get("rejection_params"),
        "weighting": group.get("weighting"),
        "trail_masking": group.get("trails") is not None,
        "frames": [{"key": frame_key(src), "registered": str(src),
                    **({"weight": group["weights"].get(f)} if group.get("weights") else {}),
                    **({"trails": group["trails"][src.name], "stacked_from": str(f)}
                       if (group.get("trails") or {}).get(src.name) else {})}
                   for src, f in zip(map(Path, group.get("source_files") or group["files"]),
                                     map(Path, group["files"]))],
        "result": {k: v for k, v in result.items() if k not in ("files",)},
    }
    d = stack_log_dir(paths)
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{datetime.now():%Y%m%d-%H%M%S}_{out.stem}.json"
    p.write_text(json.dumps(log, indent=2, default=str), encoding="utf-8")
    return p


def stack_logs(paths) -> List[Dict[str, Any]]:
    """Every stack log, newest first."""
    d = stack_log_dir(paths)
    out = []
    for p in sorted(d.glob("*.json"), reverse=True) if d.exists() else []:
        try:
            out.append({**json.loads(p.read_text(encoding="utf-8")), "log": str(p)})
        except (OSError, ValueError):
            continue
    return out


CONSOLE_SUFFIX = ".pixinsight.log"


def keep_console_log(paths, made: Path, group: str) -> Path:
    """Move a stack's PixInsight console log into LOGS/stacks/."""
    d = stack_log_dir(paths)
    d.mkdir(parents=True, exist_ok=True)
    dest = d / f"{datetime.now():%Y%m%d-%H%M%S}_{group}{CONSOLE_SUFFIX}"
    shutil.move(str(made), dest)
    return dest


TRAILS_SUFFIX = ".trails.jpg"


def trail_image_path(stack_log) -> Path:
    """Where a stack's trail image goes: beside its stack log."""
    p = Path(stack_log)
    return p.with_name(p.stem + TRAILS_SUFFIX)


def make_trail_image(stack_log) -> Optional[Path]:
    """The image of the frames a stack masked trails in (skystack/trails.py overview), from
    its stack log. None when it masked none, or none of those frames is still there."""
    from skystack import trails

    log = json.loads(Path(stack_log).read_text(encoding="utf-8"))
    frames = [(Path(f["registered"]).name, Path(f["registered"]), f["trails"])
              for f in log.get("frames", []) if f.get("trails")]
    if not frames:
        return None
    title = (f"{log.get('target', '')}, filter {log.get('filter', '')}: trails masked in {len(frames)} of "
             f"{len(log.get('frames', []))} frames (stacked {str(log.get('made', ''))[:16].replace('T', ' ')})")
    return trails.overview(frames, trail_image_path(stack_log), title=title)


def trail_images(paths) -> List[Path]:
    d = stack_log_dir(paths)
    return sorted(d.glob(f"*{TRAILS_SUFFIX}"), reverse=True) if d.exists() else []


def console_logs(paths) -> List[Path]:
    """The PixInsight console logs kept with the stack logs, newest first."""
    d = stack_log_dir(paths)
    return sorted(d.glob(f"*{CONSOLE_SUFFIX}"), reverse=True) if d.exists() else []


def rejection_total(console_log) -> Optional[str]:
    """ImageIntegration's total rejection from a console log, e.g. "0.907% (0.046% low + 0.862% high)",
    or None (no log, or no rejection counts in it). The final integration's is the last one."""
    import re

    try:
        text = Path(console_log).read_text(encoding="utf-8", errors="replace")
    except (OSError, TypeError):
        return None
    found = re.findall(r"Total\s*:\s*\d+\s+([\d.]+%)\s*\(.*?=\s*([\d.]+%)\s*\+\s*([\d.]+%)\)", text)
    if not found:
        return None
    total, low, high = found[-1]
    return f"{total} ({low} low + {high} high)"


def delete_console_logs(paths, which: Optional[Iterable[Path]] = None) -> Tuple[int, int]:
    """Delete PixInsight console logs and trail images (all of the target's, or `which`):
    (files, bytes). The stack logs (the recipe of each master) stay."""
    d = stack_log_dir(paths).resolve()
    n = size = 0
    for p in ((console_logs(paths) + trail_images(paths)) if which is None else [Path(p) for p in which]):
        p = p.resolve()
        if p.parent != d or not p.name.endswith((CONSOLE_SUFFIX, TRAILS_SUFFIX)) or not p.is_file():
            continue   # only console logs and trail images in this target's LOGS/stacks/
        size += p.stat().st_size
        p.unlink()
        n += 1
    return n, size


def latest_stack_logs(paths) -> Dict[str, Dict[str, Any]]:
    """{master file name: the log that made the current file}."""
    latest: Dict[str, Dict[str, Any]] = {}
    for log in stack_logs(paths):
        latest.setdefault(Path(log["master"]).name, log)
    return latest


# ---------------------------------------------------------------------------
# Restoring kept frames, cleaning WORK/
# ---------------------------------------------------------------------------

def missing_kept(paths) -> List[str]:
    """Frame keys on record as kept whose registered file isn't in kept/."""
    from skystack.pipeline import _images_under, frame_key

    present = {frame_key(p) for p in _images_under(paths.blinked_dir, exclude_dirs=())}
    return sorted(keys(paths, KEPT) - present)


def restore_kept(config: Mapping[str, Any], paths, backend=None) -> Dict[str, Any]:
    """Register the kept frames whose files were cleaned up again, from CALIBRATED/,
    against the target's current reference, straight into kept/."""
    from skystack import pipeline as P

    missing = set(missing_kept(paths))
    if not missing:
        return {"restored": 0, "unavailable": []}
    calibrated = {P.frame_key(c): c for c in P.calibrated_frames(paths)}
    sources = [calibrated[k] for k in sorted(missing) if k in calibrated]
    unavailable = sorted(k for k in missing if k not in calibrated)
    if unavailable:
        logger.warning("%d kept frames can't be restored: their calibrated file is gone (e.g. %s)",
                       len(unavailable), unavailable[0])
    reference = (P.load_state(paths).get("reference") or {}).get("reference")
    if not sources:
        return {"restored": 0, "unavailable": unavailable}
    if not reference or not Path(reference).exists():
        raise RuntimeError(f"{len(sources)} kept frames need registering again, but the reference is gone "
                           "-- run the 'reference' stage first.")
    from skystack.backends import select_backend

    logger.info("Registering %d kept frames again (their registered files were cleaned up) against %s",
                len(sources), Path(reference).name)
    scratch = paths.work_dir / "_restore"
    backend = backend or select_backend(config)
    reg_cfg = config.get("registration", {}) or {}
    backend.start()
    try:
        outputs = backend.register(sources, Path(reference), scratch, postfix=P.REGISTERED_POSTFIX,
                                   distortion_correction=reg_cfg.get("distortion_correction", True),
                                   drizzle_data=bool(reg_cfg.get("drizzle_data", True)))
    finally:
        backend.stop()
    paths.blinked_dir.mkdir(parents=True, exist_ok=True)
    restored = 0
    for out in outputs.values():
        out = Path(out)
        if out.exists():
            out.replace(paths.blinked_dir / out.name)
            if out.with_suffix(".xdrz").exists():
                out.with_suffix(".xdrz").replace(paths.blinked_dir / out.with_suffix(".xdrz").name)
            restored += 1
    shutil.rmtree(scratch, ignore_errors=True)
    failed = [str(s) for s in sources if s not in outputs]
    if failed:
        logger.warning("%d kept frames failed to register again", len(failed))
    return {"restored": restored, "unavailable": unavailable, "failed": failed}


def adopt_wbpp(paths) -> Dict[str, List[str]]:
    """WBPP's output (its output folder is WORK/): move its masters into MASTERS/ and
    its logs into LOGS/wbpp/, so they outlive WORK/."""
    adopted: Dict[str, List[str]] = {"masters": [], "logs": []}
    if paths.legacy:
        return adopted
    if paths.wbpp_master_dir.exists():
        for p in sorted(paths.wbpp_master_dir.iterdir()):
            if p.is_file():
                dest = paths.master_dir / p.name
                if dest.exists():
                    from skystack.pipeline import _supersede
                    _supersede(dest, paths.master_dir)
                dest.parent.mkdir(parents=True, exist_ok=True)
                p.replace(dest)
                adopted["masters"].append(p.name)
    if paths.wbpp_logs_dir.exists():
        dest = paths.logs_dir / "wbpp"
        dest.mkdir(parents=True, exist_ok=True)
        for p in sorted(paths.wbpp_logs_dir.rglob("*")):
            if p.is_file():
                target = dest / p.relative_to(paths.wbpp_logs_dir)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, target)
                adopted["logs"].append(str(p.relative_to(paths.wbpp_logs_dir)))
    if adopted["masters"] or adopted["logs"]:
        logger.info("Adopted WBPP output: %d masters into %s, %d logs into %s", len(adopted["masters"]),
                    paths.master_dir, len(adopted["logs"]), paths.logs_dir / "wbpp")
    return adopted


def _size(folder: Path) -> int:
    return sum(p.stat().st_size for p in folder.rglob("*") if p.is_file()) if folder.exists() else 0


def work_status(paths) -> Dict[str, Any]:
    """Can WORK/ go? {"size", "files", "ok", "reasons"}."""
    from skystack import pipeline as P

    reasons = []
    if paths.legacy:
        reasons.append("the older folder layout has no separate WORK folder (run migrate-layout)")
    pending = P.pending_registered_frames(paths)
    if pending:
        reasons.append(f"{len(pending)} registered frames are waiting for triage")
    state = P.load_state(paths)
    triage = state.get("triage") or {}
    if triage.get("mode") == "remote" and not triage.get("applied"):
        reasons.append("a triage sent to reviewers hasn't been applied")
    kept = P._images_under(paths.blinked_dir, exclude_dirs=())
    stacked_at = (state.get("stack") or {}).get("completed")
    newest = max((p.stat().st_mtime for p in kept), default=0.0)
    if kept and (not stacked_at or datetime.fromisoformat(stacked_at).timestamp() < newest - 1):
        reasons.append("frames were kept after the last stack: stack first")
    files = [p for p in paths.work_dir.rglob("*") if p.is_file()] if paths.work_dir.exists() else []
    return {"size": sum(p.stat().st_size for p in files), "files": len(files), "ok": not reasons,
            "reasons": reasons}


def clean_work(config: Mapping[str, Any], target: str, dry_run: bool = False, force: bool = False) -> Dict[str, Any]:
    """Delete the target's WORK/ (registered frames, LN and drizzle data, colour work
    files) once it's done. Every kept/rejected frame goes on record first, and WBPP's
    masters and logs are moved out; the masters stay repeatable (restore_kept)."""
    from skystack import pipeline as P

    paths = P.TargetPaths.from_config(config, target)
    status = work_status(paths)
    if paths.legacy:
        raise RuntimeError(status["reasons"][0])
    if not status["ok"] and not force:
        raise RuntimeError("Not cleaning WORK/: " + "; ".join(status["reasons"]))
    info = {"files": status["files"], "size": status["size"], "dry_run": dry_run}
    if dry_run:
        return info
    info["recorded"] = (record_folder(paths, paths.blinked_dir, KEPT, "clean-work")
                        + record_folder(paths, paths.rejected_dir, REJECTED, "clean-work"))
    info["wbpp"] = adopt_wbpp(paths)
    shutil.rmtree(paths.work_dir)
    logger.info("Deleted %s (%d files, %.1f GB)", paths.work_dir, status["files"], status["size"] / 1e9)
    P._record(paths, "clean_work", info)
    return info
