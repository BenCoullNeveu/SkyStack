"""Removing old client zips.

Client zips live in <client_export.output_dir>/<target>/<date>_recent|_superseded/
(<target>_<date>.zip, its <zip name>_preview.jpg and night_summary.json), and older ones straight in
<output_dir>/<target>/. Once a zip is older than
client_export.cleanup.max_age_days (10; by its file date, so a re-export starts
the count again; the owner can set another number in the dashboard, kept in
pipeline_jobs/zip_cleanup.json, and go back to config's), it can go, only when asked: run_routine.py clean-zips, or Check and
Remove in the dashboard's "Old client zips" (CLIENT DATA is never looked at on
its own). They go to the Recycle Bin unless cleanup.permanent; folders left empty
are removed. Each run is kept in pipeline_jobs/zip_cleanup.json.

Every export has a log of exactly what went in (skystack/export_log.py), so a
removed zip can be made again: the log is marked deleted with it, and the clean
tool removes logs cleanup.log_max_age_days (180) after their zip was deleted or replaced.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from skystack import jobs

logger = logging.getLogger(__name__)

STATE_FILE = "zip_cleanup.json"
DEFAULTS = {"max_age_days": 10, "log_max_age_days": 180, "permanent": False}


def settings(config: Mapping[str, Any], jobs_dir: Path = jobs.DEFAULT_JOBS_DIR) -> Dict[str, Any]:
    """config's client_export.cleanup, with the dashboard's zip age if one was set:
    {max_age_days, default_max_age_days, overridden (by/when or None), log_max_age_days, permanent}."""
    cfg = (config.get("client_export", {}) or {}).get("cleanup") or {}
    out = {**DEFAULTS, **cfg}
    out["default_max_age_days"] = float(out["max_age_days"])
    override = _read_state(jobs_dir).get("max_age_days")
    out["overridden"] = None
    if override:
        out["max_age_days"] = float(override["days"])
        out["overridden"] = override
    out["max_age_days"] = float(out["max_age_days"])
    out["log_max_age_days"] = float(out["log_max_age_days"])
    return out


def set_max_age(days: Optional[float], by: Optional[str], jobs_dir: Path = jobs.DEFAULT_JOBS_DIR) -> None:
    """The zip age set in the dashboard; None: back to config's (client_export.cleanup.max_age_days)."""
    if days is not None and float(days) <= 0:
        raise ValueError("The age must be more than 0 days.")
    _write_state(jobs_dir, {"max_age_days": None if days is None else {
        "days": float(days), "by": by or "owner", "when": datetime.now().isoformat(timespec="seconds")}})
    logger.info("Client zip age for the clean tool %s by %s",
                "back to the default" if days is None else f"set to {float(days):g} days", by or "owner")


def output_dir(config: Mapping[str, Any]) -> Optional[Path]:
    d = (config.get("client_export", {}) or {}).get("output_dir") or config.get("shared_dir")
    return Path(d) if d else None


def client_zips(config: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """Every zip in the client folder: <target>/<zip> and <target>/<folder>/<zip>, as
    [{zip, target}] (target: the folder under output_dir)."""
    root = output_dir(config)
    if root is None or not root.exists():
        return []
    out = []
    for z in list(root.glob("*/*.zip")) + list(root.glob("*/*/*.zip")):
        out.append({"zip": z, "target": z.relative_to(root).parts[0]})
    return sorted(out, key=lambda x: str(x["zip"]).lower())


def old_zips(config: Mapping[str, Any], days: Optional[float] = None,
             now: Optional[datetime] = None, jobs_dir: Path = jobs.DEFAULT_JOBS_DIR) -> List[Dict[str, Any]]:
    """Client zips older than `days` (default cleanup.max_age_days), oldest first:
    [{zip, target, files (the zip, its thumbnail and summary), bytes, age_days}]."""
    from skystack.site_delivery import SUMMARY_FILE, has_shared_summary

    days = settings(config, jobs_dir)["max_age_days"] if days is None else float(days)
    now = now or datetime.now()
    out = []
    for item in client_zips(config):
        z = item["zip"]
        try:
            age = (now - datetime.fromtimestamp(z.stat().st_mtime)).total_seconds() / 86400
        except OSError:
            continue
        if age < days:
            continue
        files = [z] + sorted(z.parent.glob(f"{z.stem}_preview.*"))
        if has_shared_summary(z):
            files.append(z.with_name(SUMMARY_FILE))
        out.append({"zip": z, "target": item["target"], "files": files, "age_days": age,
                    "bytes": sum(f.stat().st_size for f in files if f.exists())})
    return sorted(out, key=lambda x: -x["age_days"])


def remove(config: Mapping[str, Any], days: Optional[float] = None, permanent: Optional[bool] = None,
           by: Optional[str] = None, dry_run: bool = False, jobs_dir: Path = jobs.DEFAULT_JOBS_DIR,
           now: Optional[datetime] = None, zips: Optional[List[Path]] = None) -> Dict[str, Any]:
    """Remove the zips old_zips finds (and their thumbnails, and folders left empty), marking
    their export logs deleted; then the logs past cleanup.log_max_age_days.
    Returns {removed: [zip paths], bytes, how, logs_removed, ...}; dry_run only lists them.
    zips: only these (e.g. the ones a check listed), if they're still old enough."""
    from skystack import export_log

    s = settings(config, jobs_dir)
    permanent = s["permanent"] if permanent is None else permanent
    found = old_zips(config, days, now, jobs_dir)
    if zips is not None:
        wanted = {Path(z) for z in zips}
        found = [x for x in found if x["zip"] in wanted]
    result = {"when": (now or datetime.now()).isoformat(timespec="seconds"), "by": by or "owner",
              "days": s["max_age_days"] if days is None else float(days),
              "how": "permanently" if permanent else "recycle bin",
              "removed": [str(x["zip"]) for x in found], "bytes": sum(x["bytes"] for x in found),
              "failed": [], "logs_removed": []}
    if dry_run:
        old_logs = [x["id"] for x in export_log.logs(config)
                    if (x.get("deleted") or x.get("replaced"))
                    and datetime.fromisoformat(x.get("deleted") or x.get("replaced"))
                    < (now or datetime.now()) - timedelta(days=s["log_max_age_days"])]
        return {**result, "dry_run": True, "logs_removed": old_logs}
    if not found:
        result["logs_removed"] = export_log.prune(config, s["log_max_age_days"], now)
        if result["logs_removed"]:
            _write_state(jobs_dir, {"last": result})
        return result
    if not permanent:
        try:
            from send2trash import send2trash
        except ImportError:
            raise RuntimeError("send2trash is not installed; install it, or set client_export.cleanup.permanent")
    for item in found:
        try:   # first, while the zip is still there to list if it has no log
            export_log.mark_deleted(config, item["zip"], result["by"], result["how"])
        except Exception as e:
            logger.warning("Couldn't log the removal of %s: %s", item["zip"].name, e)
        for f in item["files"]:
            try:
                f.unlink() if permanent else send2trash(str(f))
            except OSError as e:
                logger.warning("Couldn't remove %s: %s", f, e)
                result["failed"].append(str(f))
        folder = item["zip"].parent
        try:   # an emptied date folder (not the target's own folder)
            if folder.parent != output_dir(config) and folder.exists() and not any(folder.iterdir()):
                folder.rmdir()
        except OSError:
            pass
    result["removed"] = [r for r in result["removed"] if r not in result["failed"]]
    result["logs_removed"] = export_log.prune(config, s["log_max_age_days"], now)
    logger.info("Removed %d client zip(s) older than %g days (%.1f GB, %s)", len(result["removed"]),
                result["days"], result["bytes"] / 1e9, result["how"])
    _write_state(jobs_dir, {"last": result})
    return result


def last_result(jobs_dir: Path = jobs.DEFAULT_JOBS_DIR) -> Optional[Dict[str, Any]]:
    return _read_state(jobs_dir).get("last")


def _read_state(jobs_dir: Path) -> Dict[str, Any]:
    try:
        return json.loads((Path(jobs_dir) / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_state(jobs_dir: Path, changes: Dict[str, Any]) -> None:
    p = Path(jobs_dir) / STATE_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    data = {**_read_state(jobs_dir), **changes}
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(p)
