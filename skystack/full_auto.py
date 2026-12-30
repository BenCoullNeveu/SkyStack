"""Full automatique: client targets go from the daily transfer to a prepared delivery alone.

One switch in the dashboard (pipeline_jobs/full_auto.json), off by default. Off, nothing
changes: the daily transfer stops after the calibration and waits for a click per target.
On, it queues one job per client target that got new lights (queue_targets), in the usual
queue: one job at a time, never two PixInsight runs together. Each job (run) goes

    measure -> reference -> register -> auto triage -> stack -> post-process -> continuum
        -> colour -> client export -> prepared delivery

and the client sees nothing: a prepared delivery is shown to them, and their e-mail sent,
only once it is validated on the site. This module never closes a delivery.

A target that looks wrong is held (Hold) instead of going on: too many rejected or
unmeasured frames, a filter with too few frames left, a calibration or a step that failed,
a choice to make. The reason is kept in pipeline_jobs/full_auto_targets.json, shown in the
dashboard and announced on Discord when a webhook is set. A target held at the triage keeps
its frames where they are, so the manual triage opens on them; rejected frames are never
deleted.

Turning it off stops a running target before its next step and cancels the waiting ones.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from skystack import jobs

logger = logging.getLogger(__name__)

STATE_FILE = "full_auto.json"
TARGETS_FILE = "full_auto_targets.json"
SCHEDULED = "full_auto"
DEFAULT_MAX_UNMEASURED = 0.2

# a target's status
QUEUED, RUNNING, HELD, STOPPED = "queued", "running", "held", "stopped"
WAITING_DELIVERY = "waiting_delivery"   # the zip is ready, this SkyStack can't prepare deliveries yet
PREPARED = "prepared"                   # on the site, waiting to be validated there

_CODE_IN_NAME = re.compile(r"\[([0-9a-f]{8})\](?:\s+for\s+\S|\s*$)", re.IGNORECASE)


STILL = "New lights came in, but it was already waiting for a review: "


class Hold(RuntimeError):
    """The target waits for someone; the message says why."""


class Stopped(RuntimeError):
    """Full automatique was turned off meanwhile."""


# ---------------------------------------------------------------------------
# The switch, and where each target stands
# ---------------------------------------------------------------------------

def _dir(jobs_dir: Optional[Path]) -> Path:
    return Path(jobs_dir) if jobs_dir is not None else jobs.DEFAULT_JOBS_DIR


def _read(path: Path) -> Dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write(path: Path, data: Mapping[str, Any]) -> None:
    from skystack import admin

    path.parent.mkdir(parents=True, exist_ok=True)
    admin._write(path, data)   # atomic, retried if the file is busy


def settings(jobs_dir: Optional[Path] = None) -> Dict[str, Any]:
    """{enabled, changed_by, changed_at}. Off unless someone turned it on."""
    s = _read(_dir(jobs_dir) / STATE_FILE)
    return {**s, "enabled": s.get("enabled") is True}


def is_on(jobs_dir: Optional[Path] = None) -> bool:
    return settings(jobs_dir)["enabled"]


def set_enabled(enabled: bool, by: Optional[str], jobs_dir: Optional[Path] = None) -> None:
    d = _dir(jobs_dir)
    _write(d / STATE_FILE, {"enabled": bool(enabled), "changed_by": by or "owner",
                            "changed_at": datetime.now().isoformat(timespec="seconds")})
    if not enabled:
        for job in jobs.waiting_jobs(d):
            if job.get("scheduled") == SCHEDULED:
                jobs.cancel_job(job["id"], d)
                set_target(job["target"], STOPPED, "Full automatique was turned off before it started", d)
    logger.info("Full automatique turned %s by %s", "on" if enabled else "off", by or "owner")


def targets(jobs_dir: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    """{target: {status, reason, at, nights?, zip?, delivery?}}. A target whose job died or was
    cancelled is reported as held."""
    d = _dir(jobs_dir)
    out = _read(d / TARGETS_FILE)
    for entry in out.values():
        if entry.get("status") not in (QUEUED, RUNNING) or not entry.get("job_id"):
            continue
        try:
            status = jobs.read_job(entry["job_id"], d)["status"]
        except (OSError, ValueError, KeyError):
            status = "gone"
        if status not in ("queued", "awaiting_approval", "running"):
            entry.update(status=HELD, reason=f"its job ended without finishing ({status}): see the job's log")
    return out


def set_target(target: str, status: str, reason: str = "", jobs_dir: Optional[Path] = None, **extra) -> None:
    path = _dir(jobs_dir) / TARGETS_FILE
    data = _read(path)
    old = data.get(target) or {}
    keep = {k: old[k] for k in ("job_id", "nights") if k in old and status not in (QUEUED,)}
    data[target] = {**keep, "status": status, "reason": reason,
                    "at": datetime.now().isoformat(timespec="seconds"), **extra}
    _write(path, data)


def dismiss(target: str, jobs_dir: Optional[Path] = None) -> None:
    path = _dir(jobs_dir) / TARGETS_FILE
    data = _read(path)
    if data.pop(target, None) is not None:
        _write(path, data)


def _notify(config: Mapping[str, Any], message: str) -> None:
    """On Discord when a webhook is set; never fails the run."""
    from skystack import delivery

    url = delivery.webhook_url(dict(config.get("remote_triage", {}) or {}))
    if not url:
        return
    try:
        delivery.post_to_discord(url, message, timeout_s=30)
    except Exception as e:
        logger.warning("Discord message not sent (%s)", type(e).__name__)   # the error text can hold the URL


def hold(config: Mapping[str, Any], target: str, reason: str, jobs_dir: Optional[Path] = None, **extra) -> None:
    logger.warning("Full automatique: %s is waiting for a review: %s", target, reason)
    set_target(target, HELD, reason, jobs_dir, **extra)
    _notify(config, f"SkyStack, Full automatique: **{target}** is waiting for a review. {reason}")


# ---------------------------------------------------------------------------
# After the daily transfer: one queued job per client target
# ---------------------------------------------------------------------------

def queue_targets(config: Mapping[str, Any], result: Mapping[str, Any],
                  jobs_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Queue the client targets of a daily result (schedule.run_daily). They start one after
    the other, once the daily job has ended. The other targets still wait for a click."""
    from skystack import schedule
    from skystack.pipeline import is_client_target

    d = _dir(jobs_dir)
    waiting = {j.get("target") for j in jobs.waiting_jobs(d) if j.get("scheduled") == SCHEDULED}
    known = targets(d)
    queued = []
    for t in result.get("targets", []):
        target = t["target"]
        if not is_client_target(config, target) or target in waiting:
            continue
        problem = None
        before = known.get(target) or {}
        if before.get("status") == HELD:   # still not looked at: more lights don't settle it
            old = before.get("reason", "")
            problem = old if old.startswith(STILL) else STILL + old
        elif result.get("transfer") != "ok":
            problem = f"The transfer was incomplete, {result['transfer']}"
        elif result.get("masters") != "ok":
            problem = f"The calibration masters weren't all made, {result['masters']}"
        elif t.get("status") != "ok":
            problem = (f"Calibration {t.get('status')}: {t.get('skipped', 0)} lights skipped, "
                       f"{t.get('failed', 0)} failed. {t.get('error', '')}").strip()
        elif not t.get("calibrated"):
            problem = "None of its new lights were calibrated"
        if problem:
            hold(config, target, problem, d)
            continue
        job = jobs.submit_request(
            jobs.pipeline_argv("run", target, skip_transfer=True, skip_masters=True, skip_calibrate=True,
                               triage_mode="auto", full_auto=True),
            d, requested_by=None, scheduled=SCHEDULED)
        set_target(target, QUEUED, "", d, job_id=job["id"])
        schedule.mark(d, target, "Full automatique")
        queued.append(job)
        logger.info("Full automatique: %s queued (job %s)", target, job["id"])
    return queued


# ---------------------------------------------------------------------------
# One target, from the measurements to the prepared delivery
# ---------------------------------------------------------------------------

def check_triage(config: Mapping[str, Any], decisions: Mapping[str, Any],
                 expected: Mapping[str, int], kept_before: Mapping[str, int]) -> List[str]:
    """Why this triage needs a person (empty: it doesn't). expected: calibrated frames per
    filter/exposure; kept_before: frames per filter/exposure an earlier triage kept."""
    from skystack.auto_triage import WARN_REJECTED_FRACTION

    out = []
    groups = decisions.get("groups") or {}
    for g, n in sorted(groups.items()):
        if n["total"] and n["rejected"] / n["total"] > WARN_REJECTED_FRACTION:
            out.append(f"{g}: {n['rejected']} of {n['total']} frames rejected")
    total = sum(n["total"] for n in groups.values())
    unmeasured = total - sum(n["measured"] for n in groups.values())
    limit = float((config.get("full_auto", {}) or {}).get("max_unmeasured", DEFAULT_MAX_UNMEASURED))
    if total and unmeasured / total > limit:
        out.append(f"{unmeasured} of {total} frames have no metrics")
    fewest = int((config.get("stacking", {}) or {}).get("min_frames", 3))
    for g in sorted({*groups, *expected, *kept_before}):
        n = groups.get(g) or {"total": 0, "rejected": 0}
        kept = n["total"] - n["rejected"] + kept_before.get(g, 0)
        if kept < fewest:
            out.append(f"{g}: only {kept} frame(s) left to stack")
    return out


def _per_group(frames) -> Dict[str, int]:
    from skystack.auto_triage import group_of
    from skystack.triage import _frame_info

    out: Dict[str, int] = {}
    for f in frames:
        info = _frame_info(f)
        g = group_of(info["filter"], info["exptime"])
        out[g] = out.get(g, 0) + 1
    return out


def prepare_delivery(config: Mapping[str, Any], target: str, zip_path: Path) -> Optional[Dict[str, Any]]:
    """Send the zip to the site as a prepared delivery: the client sees nothing until it is
    validated there. None when this SkyStack can't (deliver-to-site isn't merged yet)."""
    try:
        from skystack import site_delivery
    except ImportError:
        return None
    prepare = getattr(site_delivery, "prepare_on_site", None)
    return prepare(config, target, zip_path) if prepare else None


def run(config: Mapping[str, Any], target: str, args, sessions=None, jobs_dir: Optional[Path] = None) -> None:
    """The body of a "run --full-auto" job. A held target ends the job normally: its reason is
    in the dashboard. A step that fails holds it too, and fails the job."""
    import os

    d = _dir(jobs_dir)
    job_id = os.environ.get("SKYSTACK_JOB_ID")
    if not is_on(d):
        set_target(target, STOPPED, "Full automatique is off", d)
        logger.warning("Full automatique is off: nothing done for %s", target)
        return
    set_target(target, RUNNING, "", d, **({"job_id": job_id} if job_id else {}))
    step = ["start"]
    try:
        _steps(config, target, args, sessions, d, step)
    except Stopped:
        reason = f"Full automatique was turned off; stopped before: {step[0]}"
        set_target(target, STOPPED, reason, d)
        logger.warning("%s: %s", target, reason)
    except Hold as e:
        hold(config, target, str(e), d)
    except SystemExit:   # reference_stage: a choice to make (far frames)
        hold(config, target, "A choice about the framing is needed (Run pipeline tab)", d)
        raise
    except Exception as e:
        first = (str(e).splitlines() or [""])[0] or type(e).__name__
        hold(config, target, f"The step \"{step[0]}\" failed: {first}", d)
        raise


def _steps(config, target, args, sessions, d: Path, step: List[str]) -> None:
    import run_routine as R
    from skystack import color, continuum
    from skystack import pipeline as P

    def next_step(name: str) -> None:
        step[0] = name
        if not is_on(d):
            raise Stopped()
        logger.info("Full automatique: %s, %s", target, name)

    if not P.is_client_target(config, target):
        raise Hold("Not a client target")
    paths = P.TargetPaths.from_config(config, target)

    next_step("measure")
    P.stage_measure(config, target, sessions)
    next_step("reference")
    R.reference_stage(args, target, sessions, args.reference_frame, args.canvas, args.rebuild_reference)
    next_step("register")
    P.stage_register(config, target, sessions)

    next_step("triage")
    if not P.triage_candidates(paths, "pending", sessions):
        raise Hold("No new registered frame to triage")
    decisions = P.stage_triage_auto(config, target, sessions, night_cuts=True)
    data = json.loads(Path(decisions).read_text(encoding="utf-8"))
    set_target(target, RUNNING, "", d, nights=data.get("nights"))
    kept_before = _per_group(p for p in P.triage_candidates(paths, "all")
                             if p.is_relative_to(paths.blinked_dir))
    problems = check_triage(config, data, _per_group(P.calibrated_frames(paths)), kept_before)
    if problems:   # before anything is moved: the manual triage opens on these frames
        raise Hold("Triage to check by hand: " + "; ".join(problems))

    next_step("stack")
    P.stage_apply_triage(config, target, [decisions], delete=False)
    P.stage_stack(config, target, options=R.stack_opts(args))
    state = P.load_state(paths)
    state["auto_results"] = {"session_id": data["session_id"], "decisions": str(decisions),
                             "stacked": datetime.now().isoformat(timespec="seconds")}
    P.save_state(paths, state)      # a manual triage later replaces these results

    next_step("post-processing")
    bad = [r for r in P.stage_postprocess(config, target, args.steps) if r.get("status") != "ok"]
    if bad:
        raise Hold(f"Post-processing failed for {len(bad)} master(s): "
                   + ", ".join(Path(r["input"]).name for r in bad))
    if continuum.available(paths, config):
        next_step("continuum")
        continuum.stage_continuum(config, target, star_removal=args.star_removal)
    next_step("colour")
    made = color.stage_color(config, target, combos=args.combos, star_removal=args.star_removal,
                             autocrop=args.autocrop, gradient=args.gradient, keep_xisf=args.keep_xisf)
    bad = [r for r in (made or {}).get("results", []) if r.get("status") == "error"]
    if bad:
        raise Hold("Colour image failed: " + "; ".join(f"{r['combination']}: {r.get('error')}" for r in bad))
    R.push_to_acp(args, target)

    next_step("client export")
    out = P.stage_export(config, target, args.raw_lights, args.with_calibration, sessions, args.processed,
                         args.calibrated_lights, args.color_images, args.preview, only_solved=args.only_solved,
                         include_calibration_frames=args.calibration_frames,
                         include_rejected=args.rejected, separate_rejected=args.separate_rejected)
    logger.info("Client export: %s", out)

    next_step("delivery")
    if not _CODE_IN_NAME.search(target):
        raise Hold(f"The zip is ready ({Path(out).name}) but the target's name has no session code, "
                   "\"[8 characters]\": deliver it by hand")
    try:
        sent = prepare_delivery(config, target, Path(out))
    except Exception as e:
        raise Hold(f"The zip is ready ({Path(out).name}) but its delivery couldn't be prepared: {e}") from e
    if sent is None:
        set_target(target, WAITING_DELIVERY, "The client zip is ready; its delivery is waiting", d, zip=str(out))
        _notify(config, f"SkyStack, Full automatique: the zip of **{target}** is ready, its delivery is waiting.")
    else:
        set_target(target, PREPARED, "Prepared on the site: validate it there, the client sees nothing until then",
                   d, zip=str(out), delivery=sent.get("id"))
        _notify(config, f"SkyStack, Full automatique: the delivery of **{target}** is ready to validate on the site.")
