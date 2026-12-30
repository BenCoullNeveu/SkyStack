"""The daily Dropbox transfer: queued in the morning, started later, cancellable in between.

Every day at schedule.daily_transfer.queue_at (07:00) the server queues a
`daily` request that may not start before run_at (09:00): transfer from
Dropbox, stack the new calibration frames into masters, and calibrate the
targets that received new lights (run_daily). The dashboard then offers to
continue the pipeline for those targets. It shows in the
dashboard's Requests list until then, so it can be cancelled for the day. Turning
it off cancels a waiting one too.

On/off and the times are kept in pipeline_jobs/schedule.json, so the dashboard can
change them without editing config.yaml (config gives the defaults). The owner, or
accounts with the manage_schedule permission, may turn it on/off; only the owner
may change the times.
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, time as dtime
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from skystack import jobs

logger = logging.getLogger(__name__)

STATE_FILE = "schedule.json"
DAILY = "daily_transfer"
DEFAULTS = {"enabled": True, "queue_at": "07:00", "run_at": "09:00"}


def _path(jobs_dir: Path) -> Path:
    return Path(jobs_dir) / STATE_FILE


def _read(jobs_dir: Path) -> Dict[str, Any]:
    try:
        return json.loads(_path(jobs_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write(jobs_dir: Path, data: Dict[str, Any]) -> None:
    p = _path(jobs_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(p)


def _clock(text: str) -> dtime:
    h, m = str(text).split(":")
    return dtime(int(h), int(m))


def settings(config: Mapping[str, Any], jobs_dir: Path = jobs.DEFAULT_JOBS_DIR) -> Dict[str, Any]:
    """{enabled, queue_at, run_at, changed_by, changed_at, last_queued}: config's times, the dashboard's on/off."""
    cfg = {**DEFAULTS, **(((config.get("schedule") or {}).get(DAILY)) or {})}
    state = _read(jobs_dir).get(DAILY) or {}
    out = {**cfg, **{k: v for k, v in state.items() if k != "enabled"}}
    out["enabled"] = bool(state["enabled"]) if "enabled" in state else bool(cfg["enabled"])
    # times: set in the dashboard (owner), else config.yaml
    out["queue_at"] = str(state.get("queue_at") or cfg["queue_at"])
    out["run_at"] = str(state.get("run_at") or cfg["run_at"])
    return out


def may_manage(visitor, user: Optional[Mapping[str, Any]] = None) -> bool:
    """The owner, or an account given the manage_schedule permission."""
    return getattr(visitor, "role", None) == "owner" or bool((user or {}).get("manage_schedule"))


def waiting(jobs_dir: Path = jobs.DEFAULT_JOBS_DIR) -> Optional[Dict[str, Any]]:
    """The scheduled transfer waiting in the queue, if there is one."""
    return next((j for j in jobs.waiting_jobs(jobs_dir) if j.get("scheduled") == DAILY), None)


def set_enabled(config: Mapping[str, Any], enabled: bool, by: Optional[str],
                jobs_dir: Path = jobs.DEFAULT_JOBS_DIR) -> Dict[str, Any]:
    """Turn the daily transfer on or off (off also cancels today's waiting one)."""
    data = _read(jobs_dir)
    entry = dict(data.get(DAILY) or {})
    entry.update(enabled=bool(enabled), changed_by=by or "owner",
                 changed_at=datetime.now().isoformat(timespec="seconds"))
    data[DAILY] = entry
    _write(jobs_dir, data)
    if not enabled:
        job = waiting(jobs_dir)
        if job:
            jobs.cancel_job(job["id"], jobs_dir)
    logger.info("Daily transfer turned %s by %s", "on" if enabled else "off", by or "owner")
    return settings(config, jobs_dir)


def set_times(config: Mapping[str, Any], queue_at: str, run_at: str, by: Optional[str],
              jobs_dir: Path = jobs.DEFAULT_JOBS_DIR, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Change when it's queued and when it starts ("HH:MM"; queued before it starts). A
    transfer waiting today moves to the new start time (at once, if that's already past)."""
    q, r = _clock(queue_at), _clock(run_at)   # ValueError if not HH:MM
    if not q < r:
        raise ValueError(f"It must be queued ({queue_at}) before it starts ({run_at}).")
    data = _read(jobs_dir)
    entry = dict(data.get(DAILY) or {})
    entry.update(queue_at=q.strftime("%H:%M"), run_at=r.strftime("%H:%M"), times_changed_by=by or "owner",
                 times_changed_at=datetime.now().isoformat(timespec="seconds"))
    data[DAILY] = entry
    _write(jobs_dir, data)
    job = waiting(jobs_dir)
    if job and job.get("status") == "queued":
        day = (job.get("not_before") or "")[:10] or (now or datetime.now()).date().isoformat()
        start = datetime.combine(date.fromisoformat(day), r).isoformat(timespec="seconds")
        jobs._write_job(Path(jobs_dir), {**jobs.read_job(job["id"], jobs_dir), "not_before": start})
    logger.info("Daily transfer times set to queue %s, start %s by %s", entry["queue_at"], entry["run_at"],
                by or "owner")
    return settings(config, jobs_dir)


def tick(config: Mapping[str, Any], now: Optional[datetime] = None,
         jobs_dir: Path = jobs.DEFAULT_JOBS_DIR) -> Optional[Dict[str, Any]]:
    """Queue today's transfer between queue_at and run_at (once a day). Returns the new job.
    A server that wasn't running in that window skips the day rather than transferring late."""
    now = now or datetime.now()
    s = settings(config, jobs_dir)
    if not s["enabled"] or s.get("last_queued") == now.date().isoformat():
        return None
    if not _clock(s["queue_at"]) <= now.time() < _clock(s["run_at"]):
        return None
    data = _read(jobs_dir)
    data[DAILY] = {**(data.get(DAILY) or {}), "last_queued": now.date().isoformat()}
    _write(jobs_dir, data)   # first, so a failure below can't queue it again every tick
    if any(j.get("stage") in ("transfer", "daily") for j in jobs.waiting_jobs(jobs_dir)):
        logger.info("Daily transfer: a transfer is already waiting; not queueing another")
        return None
    start = datetime.combine(now.date(), _clock(s["run_at"]))
    job = jobs.submit_request(["daily"], jobs_dir, requested_by=None,
                              not_before=start.isoformat(timespec="seconds"), scheduled=DAILY)
    logger.info("Daily transfer queued (job %s), starts at %s unless cancelled", job["id"], s["run_at"])
    return job


def run_now(config: Mapping[str, Any], by: Optional[str], jobs_dir: Path = jobs.DEFAULT_JOBS_DIR,
            now: Optional[datetime] = None) -> Dict[str, Any]:
    """Start the daily transfer now, e.g. when the server was down in the morning (or it was
    cancelled). A waiting one is started at once instead of queueing a second; today counts as
    queued, so the schedule won't add another. Works even with the schedule off.
    Raises RuntimeError if a transfer is already running."""
    now = now or datetime.now()
    running = jobs.running_job(jobs_dir)
    if running and running.get("stage") in ("transfer", "daily"):
        raise RuntimeError("A transfer is already running.")
    data = _read(jobs_dir)
    data[DAILY] = {**(data.get(DAILY) or {}), "last_queued": now.date().isoformat()}
    _write(jobs_dir, data)
    start = now.isoformat(timespec="seconds")
    job = next((j for j in jobs.waiting_jobs(jobs_dir) if j.get("stage") in ("transfer", "daily")), None)
    if job:
        job = {**jobs.read_job(job["id"], jobs_dir), "not_before": start}
        jobs._write_job(Path(jobs_dir), job)
        logger.info("Daily transfer: waiting job %s moved to start now by %s", job["id"], by or "owner")
        return job
    job = jobs.submit_request(["daily"], jobs_dir, requested_by=by, not_before=start, scheduled=DAILY,
                              forced=True)
    logger.info("Daily transfer started now by %s (job %s)", by or "owner", job["id"])
    return job


def today_text(config: Mapping[str, Any], jobs_dir: Path = jobs.DEFAULT_JOBS_DIR) -> str:
    """One line for the dashboard."""
    s = settings(config, jobs_dir)
    if not s["enabled"]:
        return "Off" + (f" (turned off by {s['changed_by']})" if s.get("changed_by") else "") + "."
    job = waiting(jobs_dir)
    if job:
        return f"Queued: starts at {s['run_at']} today unless cancelled."
    if s.get("last_queued") == date.today().isoformat():
        return f"Done for today (or cancelled). Next: queued at {s['queue_at']} tomorrow, starts at {s['run_at']}."
    return f"On: queued every day at {s['queue_at']}, starts at {s['run_at']}."


# ---------------------------------------------------------------------------
# The daily job: transfer, stack the new calibration frames, calibrate new lights
# ---------------------------------------------------------------------------

RESULT_FILE = "daily_result.json"


def _light_files(config: Mapping[str, Any]) -> Dict[str, set]:
    from skystack import layout
    from skystack.pipeline import IMAGE_SUFFIXES

    out = {}
    for t in layout.target_names(config):
        d = layout.light_dir(config, t)
        out[t] = {str(p) for p in d.rglob("*") if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES} \
            if d.exists() else set()
    return out


def run_daily(config: Mapping[str, Any], jobs_dir: Path = jobs.DEFAULT_JOBS_DIR,
              job_id: Optional[str] = None, transfer=None, masters=None, calibrate=None) -> Dict[str, Any]:
    """Transfer from Dropbox, stack the new flats/darks into masters, then calibrate the
    lights of every target the transfer brought new lights for. Each step carries on if
    an earlier one fails where it can. The outcome goes to pipeline_jobs/daily_result.json
    for the dashboard ("continue the pipeline" for those targets)."""
    from skystack import pipeline as P

    transfer = transfer or P.stage_transfer
    masters = masters or P.stage_masters
    calibrate = calibrate or P.stage_calibrate
    result: Dict[str, Any] = {"job_id": job_id, "started": datetime.now().isoformat(timespec="seconds"),
                              "transfer": "ok", "masters": "ok", "targets": [], "dismissed": False}
    before = _light_files(config)
    try:
        transfer(config)
    except Exception as e:
        logger.error("Transfer failed: %s", e)
        result["transfer"] = f"failed: {e}"
    after = _light_files(config)
    new = {t: len(files - before.get(t, set())) for t, files in after.items()}
    new = {t: n for t, n in new.items() if n}
    logger.info("New lights: %s", ", ".join(f"{t} ({n})" for t, n in new.items()) or "none")

    try:
        masters(config)
    except Exception as e:   # older masters may still calibrate the lights
        logger.error("Stacking the calibration frames failed: %s", e)
        result["masters"] = f"failed: {e}"

    for target, n_new in sorted(new.items()):
        paths = P.TargetPaths.from_config(config, target)
        n_before = len(P.calibrated_frames(paths))
        entry: Dict[str, Any] = {"target": target, "new_lights": n_new, "status": "ok", "skipped": 0, "failed": 0}
        logger.info("Calibrating %s (%d new lights)", target, n_new)
        try:
            calibrate(config, target)
        except Exception as e:
            entry["status"] = "incomplete" if hasattr(e, "skipped") else "failed"
            entry["skipped"] = len(getattr(e, "skipped", []) or [])
            entry["failed"] = len(getattr(e, "failed", []) or [])
            entry["error"] = str(e).splitlines()[0] if str(e) else type(e).__name__
            logger.error("Calibrating %s: %s", target, e)
        entry["calibrated"] = max(0, len(P.calibrated_frames(paths)) - n_before)
        result["targets"].append(entry)

    result["ended"] = datetime.now().isoformat(timespec="seconds")
    _write_result(jobs_dir, result)

    from skystack import full_auto
    if full_auto.is_on(jobs_dir):
        full_auto.queue_targets(config, result, jobs_dir)
    return result


def _write_result(jobs_dir: Path, result: Dict[str, Any]) -> None:
    p = Path(jobs_dir) / RESULT_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(result, indent=2), encoding="utf-8")
    tmp.replace(p)


def last_result(jobs_dir: Path = jobs.DEFAULT_JOBS_DIR) -> Optional[Dict[str, Any]]:
    try:
        return json.loads((Path(jobs_dir) / RESULT_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def to_continue(jobs_dir: Path = jobs.DEFAULT_JOBS_DIR) -> list:
    """Targets from the last daily job with newly calibrated lights, not yet continued or dismissed."""
    r = last_result(jobs_dir)
    if not r or r.get("dismissed"):
        return []
    return [t for t in r.get("targets", []) if t.get("calibrated") and not t.get("continued")]


def mark(jobs_dir: Path = jobs.DEFAULT_JOBS_DIR, target: Optional[str] = None, by: Optional[str] = None) -> None:
    """A target's pipeline was continued (target given), or the whole notice dismissed."""
    r = last_result(jobs_dir)
    if not r:
        return
    stamp = {"by": by or "owner", "at": datetime.now().isoformat(timespec="seconds")}
    if target is None:
        r["dismissed"] = stamp
    for t in r.get("targets", []):
        if t["target"] == target:
            t["continued"] = stamp
    _write_result(jobs_dir, r)
