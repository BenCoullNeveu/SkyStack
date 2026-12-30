"""End-to-end processing pipeline, one stage per function.

    [transfer] -> [masters] -> calibrate -> measure -> reference -> register
        -> triage (blink + subframe selector on the measured metrics), either
           here (local review window, then carries on) or sent to reviewers
           (... wait for their decisions ...)
    apply-triage -> stack -> [postprocess] -> [export]

Folders per target: see skystack/layout.py (Data/<target>/{LIGHT, CALIBRATED,
REFERENCE, WORK/{registered,kept,rejected,ln,...}, TRIAGE, MASTERS, PROCESSED, LOGS},
or the older REGISTERED/<target>/{reference, registered, BLINKED, REJECTED, ...}).
TargetPaths names them the same way in both.

Every stage reads what it needs from disk (not from an earlier stage's
return value) so any stage can be re-run on its own.
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from astro_utils.fits_helpers import read_header_info

logger = logging.getLogger(__name__)

SKYSTACK_DIR = Path(__file__).resolve().parent.parent
IMAGE_SUFFIXES = {".fits", ".fit", ".fts", ".xisf"}
REGISTERED_POSTFIX = "_r"


# ---------------------------------------------------------------------------
# Paths and state
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TargetPaths:
    """A target's folders (skystack/layout.py). root is the target's folder: Data/<target>
    (or Client Data/<target>), or REGISTERED/<target> in the older layout (legacy=True)."""
    target: str
    light_dir: Path
    calibrated_dir: Path
    root: Path
    legacy: bool = True

    @classmethod
    def from_config(cls, config: Mapping[str, Any], target: str) -> "TargetPaths":
        from skystack import layout

        return cls(
            target=target,
            light_dir=layout.light_dir(config, target),
            calibrated_dir=layout.calibrated_dir(config, target),
            root=layout.target_root(config, target),
            legacy=layout.legacy(config),
        )

    def _dir(self, name: str) -> Path:
        from skystack import layout

        rel = (layout.LEGACY_DIRS if self.legacy else layout.TARGET_DIRS)[name]
        return self.root if rel == "." else self.root / rel

    reference_dir = property(lambda self: self._dir("reference"))
    work_dir = property(lambda self: self._dir("work"))          # rebuildable; WBPP's output folder
    registered_dir = property(lambda self: self._dir("registered"))
    blinked_dir = property(lambda self: self._dir("kept"))       # kept in triage -> stacked
    rejected_dir = property(lambda self: self._dir("rejected"))
    triage_dir = property(lambda self: self._dir("triage"))
    ln_dir = property(lambda self: self._dir("ln"))
    trails_dir = property(lambda self: self._dir("trails"))    # trail-masked copies of kept frames
    drizzle_dir = property(lambda self: self._dir("drizzle"))
    color_work_dir = property(lambda self: self._dir("color_work"))
    wbpp_master_dir = property(lambda self: self._dir("wbpp_master"))
    wbpp_logs_dir = property(lambda self: self._dir("wbpp_logs"))
    master_dir = property(lambda self: self._dir("master"))
    processed_dir = property(lambda self: self._dir("processed"))
    logs_dir = property(lambda self: self._dir("logs"))
    summary_file = property(lambda self: (self.root if self.legacy else self.logs_dir) / "integration_summary.json")

    @property
    def state_file(self) -> Path:
        from skystack import layout

        return self.root / (layout.LEGACY_STATE_FILE if self.legacy else layout.STATE_FILE)


def load_state(paths: TargetPaths) -> Dict[str, Any]:
    if paths.state_file.exists():
        return json.loads(paths.state_file.read_text())
    return {"target": paths.target}


def save_state(paths: TargetPaths, state: Dict[str, Any]) -> None:
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)
    paths.state_file.write_text(json.dumps(state, indent=2, default=str))


def _record(paths: TargetPaths, stage: str, info: Dict[str, Any]) -> Dict[str, Any]:
    state = load_state(paths)
    state[stage] = {**info, "completed": datetime.now().isoformat(timespec="seconds")}
    save_state(paths, state)
    return state


# ---------------------------------------------------------------------------
# Frame discovery
# ---------------------------------------------------------------------------

def _images_under(root: Path, exclude_dirs=("rejected",)) -> List[Path]:
    if not root.exists():
        return []
    exclude = {d.lower() for d in exclude_dirs}
    return sorted(
        p for p in root.rglob("*")
        if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES
        and not any(part.lower() in exclude for part in p.relative_to(root).parts[:-1])
    )


def raw_stem(path: Path) -> str:
    """File name of the raw LIGHT a calibrated ("__DDMMYYYY_c") or registered
    ("__DDMMYYYY_c_r") file came from. NOT unique: N.I.N.A. restarts its frame
    counter every session, so different nights have the same raw names --
    identify frames with frame_key() instead."""
    stem = Path(path).stem
    return stem.rsplit("__", 1)[0] if "__" in stem else stem


def frame_key(path: Path) -> str:
    """A frame's identity across calibrated/registered/kept/rejected copies:
    its calibrated stem, "<raw name>__<night>" (calibration makes it unique).
    A raw LIGHT has no night in its name, so its key is just its stem."""
    stem = Path(path).stem
    for suffix in ("_c" + REGISTERED_POSTFIX, "_c"):
        if "__" in stem and stem.endswith(suffix):
            return stem[: -len(suffix)]
    return stem


@dataclass(frozen=True)
class SessionSelection:
    keys: frozenset        # frame keys whose raw file is in the selected sessions (frame index)
    indexed: frozenset     # every frame key the index knows for the target
    raw_names: frozenset   # raw names in the sessions, for frames calibrated before the index existed

    def __contains__(self, frame: Path) -> bool:
        key = frame_key(frame)
        return key in self.keys or (key not in self.indexed and raw_stem(frame) in self.raw_names)


def session_selection(paths: TargetPaths, sessions: Optional[Iterable[str]]) -> Optional[SessionSelection]:
    """Which frames belong to the selected session folders (None = all sessions)."""
    if not sessions:
        return None
    dirs, raw_names = [], set()
    for s in sessions:
        session_dir = paths.light_dir / s
        if not session_dir.exists():
            raise FileNotFoundError(f"Session folder not found: {session_dir}")
        dirs.append(session_dir.resolve())
        raw_names |= {p.stem for p in _images_under(session_dir, exclude_dirs=())}
    try:
        with _open_db() as db:
            index = db.frame_index(paths.target)
    except Exception as e:
        logger.warning("Frame index unavailable (%s); matching sessions by file name", e)
        index = {}

    def in_sessions(raw: str) -> bool:
        r = Path(raw).resolve()
        return any(d == r or d in r.parents for d in dirs)

    keys = {k for k, row in index.items() if in_sessions(row["raw_path"])}
    return SessionSelection(frozenset(keys), frozenset(index), frozenset(raw_names))


def _filter_sessions(frames: List[Path], selection: Optional[SessionSelection]) -> List[Path]:
    return frames if selection is None else [f for f in frames if f in selection]


def calibrated_frames(paths: TargetPaths, sessions: Optional[Iterable[str]] = None) -> List[Path]:
    frames = [p for p in _images_under(paths.calibrated_dir) if p.stem.endswith("_c")]
    # one entry per raw frame even if an old run left copies in subfolders
    unique = {}
    for f in frames:
        unique.setdefault(f.stem, f)
    return _filter_sessions(sorted(unique.values()), session_selection(paths, sessions))


# Folders under registered/ that never hold frames waiting for triage: earlier
# kept/rejected frames, and WBPP's local-normalization reference data.
_NOT_PENDING_DIRS = ("rejected", "blinked", "ln_reference_frame_data")
TRIAGE_SCOPES = ("pending", "all")


def pending_registered_frames(paths: TargetPaths, sessions: Optional[Iterable[str]] = None) -> List[Path]:
    """Registered frames not triaged yet: loose in registered/ (this pipeline)
    or in WBPP's per-group folders registered/<group>/."""
    frames = [p for p in _images_under(paths.registered_dir, exclude_dirs=_NOT_PENDING_DIRS)
              if p.stem.endswith(REGISTERED_POSTFIX)]
    return _filter_sessions(frames, session_selection(paths, sessions))


def triage_todo(config: Mapping[str, Any], targets: Iterable[str]) -> List[Dict[str, Any]]:
    """Targets with a triage step to complete: registered frames not triaged yet
    (newer than the target's latest master, so a target stacked from them, e.g.
    by WBPP, doesn't stay listed), and/or a triage page sent to reviewers whose
    decisions haven't been applied.
    [{target, pending (frames), sent (when, or None)}], most frames first."""
    out = []
    for target in targets:
        paths = TargetPaths.from_config(config, target)
        if not paths.root.exists():
            continue
        masters = stacked_masters(paths)
        stacked_at = max((m.stat().st_mtime for m in masters), default=0.0)
        pending = sum(1 for f in pending_registered_frames(paths) if f.stat().st_mtime > stacked_at)
        triage = load_state(paths).get("triage") or {}
        sent = (triage.get("completed") if triage.get("mode") == "remote" and not triage.get("applied")
                else None)
        if pending or sent:
            out.append({"target": target, "pending": pending, "sent": sent})
    return sorted(out, key=lambda t: (-t["pending"], t["target"]))


def triage_candidates(
    paths: TargetPaths,
    scope: str = "pending",
    sessions: Optional[Iterable[str]] = None,
) -> List[Path]:
    """Frames for a triage page.

    pending: not triaged yet (pending_registered_frames).
    all:     every registered frame, including ones already kept (BLINKED/,
             or a WBPP group's BLINKED/) or rejected (REJECTED/), to redo a
             triage. One file per raw frame; a frame found in several places
             is taken from BLINKED/ first, since that's what gets stacked.
    """
    if scope not in TRIAGE_SCOPES:
        raise ValueError(f"Unknown triage scope {scope!r}; use one of {TRIAGE_SCOPES}")
    if scope == "pending":
        return pending_registered_frames(paths, sessions)

    def registered(ps):
        return [p for p in ps if p.stem.endswith(REGISTERED_POSTFIX)]

    sources = [  # in order of preference
        registered(_images_under(paths.blinked_dir, exclude_dirs=())),
        registered(p for p in _images_under(paths.registered_dir, exclude_dirs=("rejected", "ln_reference_frame_data"))
                   if "blinked" in (part.lower() for part in p.relative_to(paths.registered_dir).parts[:-1])),
        pending_registered_frames(paths),
        registered(_images_under(paths.rejected_dir, exclude_dirs=())),
    ]
    chosen: Dict[str, Path] = {}
    for group in sources:
        for p in group:
            chosen.setdefault(frame_key(p), p)
    return _filter_sessions(sorted(chosen.values()), session_selection(paths, sessions))


def already_registered_stems(paths: TargetPaths) -> set:
    """Frames registered, or decided in triage (LOGS/decisions.json) even if WORK/
    cleanup removed their registered file: they're not new, and not triaged again."""
    from skystack import ledger

    stems = set()
    for d in (paths.registered_dir, paths.blinked_dir, paths.rejected_dir):
        stems |= {frame_key(p) for p in _images_under(d, exclude_dirs=())}
    return stems | ledger.keys(paths)


# ---------------------------------------------------------------------------
# Stages 1-3: transfer, master calibration frames, calibration
# ---------------------------------------------------------------------------

def _run_script(name: str) -> None:
    logger.info("Running %s ...", name)
    subprocess.run([sys.executable, str(SKYSTACK_DIR / name)], check=True, cwd=SKYSTACK_DIR)


def stage_transfer(config: Mapping[str, Any]) -> None:
    _run_script("auto_transfer.py")


def stage_masters(config: Mapping[str, Any]) -> None:
    """Make the master darks (first: a short one is subtracted from the flats taken with it,
    skystack/flat_darks.py) and flats, then index them. A script that fails (e.g. a batch
    with too few frames) doesn't stop the other or the indexing; the stage raises after."""
    failed = []
    for script in ("stack_darks.py", "stack_flats.py"):
        try:
            _run_script(script)
        except subprocess.CalledProcessError as e:
            logger.error("%s failed (exit %s); see its log above", script, e.returncode)
            failed.append(script)
    if str(config.get("master_index", "db")).lower() == "parquet":
        if config.get("create_index_files"):
            _run_script("create_master_index_parquets.py")
    else:
        from skystack_db import SkyStackDatabase

        with SkyStackDatabase(SKYSTACK_DIR / "skystack.db") as db:
            db.sync_master_calibrations(Path(config["flat_master_output"]), "FLAT")
            db.sync_master_calibrations(Path(config["dark_master_output"]), "DARK")
    if failed:
        raise RuntimeError(f"Making calibration masters failed: {', '.join(failed)} (the other masters "
                           "were made and indexed)")


def stage_calibrate(config: Mapping[str, Any], target: str, sessions: Optional[List[str]] = None,
                    force: bool = False, no_dark: bool = False) -> Path:
    """Calibrate the target's lights; force recalibrates ones already done (files are
    rewritten under their existing names). no_dark: lights with no matching master dark
    are calibrated with the flat only (recorded; see no_dark_frames). Raises
    CalibrationIncomplete if any fail."""
    import calibrate_images

    paths = TargetPaths.from_config(config, target)
    try:
        from skystack import flat_darks
        out = calibrate_images.run_calibration_for_target(
            target, sessions=sessions, overwrite=force or None, allow_no_dark=no_dark,
            flats_use_darks=flat_darks.mode(config, load_state(paths)))
    except calibrate_images.CalibrationIncomplete as e:
        _record(paths, "calibrate", {"sessions": sessions, "failed": [str(f) for f in e.failed],
                                     "skipped": len(e.skipped), "no_dark_allowed": no_dark})
        raise
    _record(paths, "calibrate", {"sessions": sessions, "failed": [], "forced": force, "no_dark_allowed": no_dark})
    return out


# ---------------------------------------------------------------------------
# Lights calibrated without a master dark
# ---------------------------------------------------------------------------

def no_dark_frames(paths: TargetPaths) -> Dict[str, Dict[str, Any]]:
    """{frame key: entry} of the target's lights calibrated with no master dark."""
    import calibrate_images
    return calibrate_images.load_no_dark(paths.calibrated_dir)


def dark_status(config: Mapping[str, Any], target: str) -> Dict[str, Any]:
    """Whether the target's stacks and frames are fully calibrated:
    {stacks: [{name, no_dark, frames, fixed}] (current masters stacked with frames that
    had no master dark; fixed: how many of those have their dark now, a restack picks it
    up), frames: lights calibrated without a dark now, waiting: those not stacked yet}."""
    paths = TargetPaths.from_config(config, target)
    now = no_dark_frames(paths)
    stacks, in_stacks = [], set()
    for g in (load_state(paths).get("stack") or {}).get("groups") or []:
        keys = g.get("no_dark_frames") or []
        if g.get("status") != "ok" or not keys:
            continue
        in_stacks |= set(keys)
        stacks.append({"name": g.get("name"), "no_dark": len(keys), "frames": g.get("n_frames"),
                       "fixed": sum(k not in now for k in keys)})
    return {"stacks": stacks, "frames": len(now), "waiting": len(set(now) - in_stacks)}


def forget_frames(config: Mapping[str, Any], target: str, keys: Iterable[str], reason: str) -> Dict[str, int]:
    """Frames whose calibrated file was just remade: drop what was derived from the
    old one -- measurements, registered/kept/rejected copies and the triage decision
    -- so the next measure/register/triage does them again."""
    from skystack import ledger

    keys = set(keys)
    if not keys:
        return {"files": 0, "measurements": 0, "decisions": 0}
    paths = TargetPaths.from_config(config, target)
    files = 0
    for d in (paths.registered_dir, paths.blinked_dir, paths.rejected_dir):
        for f in _images_under(d, exclude_dirs=()):
            if frame_key(f) in keys:
                f.unlink(missing_ok=True)
                files += 1
    with _open_db() as db:
        measured = db.delete_frame_metrics(target, keys)
    decided = ledger.forget(paths, keys, reason)
    logger.info("%d recalibrated frame(s) of %s: removed %d registered/triaged file(s), %d measurement(s) and "
                "%d triage decision(s); they're measured, registered and triaged again", len(keys), target,
                files, measured, decided)
    return {"files": files, "measurements": measured, "decisions": decided}


# ---------------------------------------------------------------------------
# Redo from scratch: recalibrate everything, re-register, new triage
# ---------------------------------------------------------------------------

class RedoBlocked(RuntimeError):
    """The redo can't safely start (e.g. a light would have no master flat/dark)."""


def _files_under(root: Path) -> List[Path]:
    return [p for p in root.rglob("*") if p.is_file()] if root.exists() else []


def redo_preflight(config: Mapping[str, Any], target: str) -> Dict[str, Any]:
    """What a redo from scratch would do, and whether it may.

    Blocking: any light that would get no master flat/dark from the master
    table in skystack.db (synced with the master folders first), or a chosen
    master file that's gone -- recalibrating would then lose frames that are
    calibrated today. Also lists what the redo removes or moves aside.
    """
    import calibrate_images

    paths = TargetPaths.from_config(config, target)
    masters = calibrate_images.check_masters_for_target(target)
    remove = {d: _files_under(getattr(paths, d))
              for d in ("registered_dir", "blinked_dir", "rejected_dir", "ln_dir", "trails_dir")}
    move = {"master_dir": [p for p in stacked_masters(paths)], "processed_dir": processed_masters(paths)}
    calibrated = calibrated_frames(paths)
    blocking = []
    if masters.get("error"):
        blocking.append(masters["error"])
    if masters["lights"] == 0:
        blocking.append(f"No raw lights in {paths.light_dir}.")
    if masters["missing"]:
        needs = sorted({f"{m['need']} for {m.get('filter') or '?'} {m.get('exptime') or ''}s on the night of "
                        f"{m.get('night') or '?'}" + (f" ({m['closest']})" if m.get("closest") else "")
                        for m in masters["missing"]})
        blocking.append(f"{len(masters['missing'])} light(s) would get no master: " + "; ".join(needs[:6])
                        + (" ..." if len(needs) > 6 else ""))
    if masters["gone"]:
        blocking.append("Master file(s) missing on disk: " + ", ".join(Path(m).name for m in masters["gone"]))
    gb = lambda files: sum(f.stat().st_size for f in files) / 1e9  # noqa: E731
    return {
        "target": target, "ok": not blocking, "blocking": blocking, "masters": masters,
        "lights": masters["lights"], "calibrated": len(calibrated),
        "remove": {k: len(v) for k, v in remove.items()},
        "remove_gb": round(sum(gb(v) for v in remove.values()), 1),
        "move_aside": {k: len(v) for k, v in move.items()},
        "checked": datetime.now().isoformat(timespec="seconds"),
    }


def clear_registration(config: Mapping[str, Any], target: str) -> Dict[str, Any]:
    """Remove the target's registered, kept and rejected frames and LN data
    (all derivatives of the calibrated lights), move its masters and
    corrected masters to master/superseded/<time>/, and close open web
    reviews -- so the next register/triage starts from nothing."""
    import shutil

    from skystack.triage_server import close_session, open_sessions

    paths = TargetPaths.from_config(config, target)
    removed = 0
    for d in (paths.registered_dir, paths.blinked_dir, paths.rejected_dir, paths.ln_dir, paths.trails_dir):
        if d.exists():
            removed += len(_files_under(d))
            shutil.rmtree(d)
    aside = paths.master_dir / "superseded" / datetime.now().strftime("%Y%m%d-%H%M%S")
    moved = 0
    for f in [*stacked_masters(paths), *processed_masters(paths)]:
        aside.mkdir(parents=True, exist_ok=True)
        f.replace(aside / f.name)
        moved += 1
    for e in open_sessions(target):
        close_session(e["session_id"], discarded_by="redo")
    from skystack import ledger
    if ledger.ledger_path(paths).exists():   # a redo triages every frame again; the old record is kept aside
        ledger.ledger_path(paths).replace(ledger.ledger_path(paths).with_name(
            f"decisions_until_{datetime.now():%Y%m%d-%H%M%S}.json"))
    state = load_state(paths)
    for stage in ("register", "triage", "stack", "postprocess"):
        state.pop(stage, None)
    save_state(paths, state)
    logger.info("Cleared %s: %d registered/triaged files removed, %d masters moved to %s",
                target, removed, moved, aside if moved else "-")
    return {"removed": removed, "moved_aside": moved, "aside_dir": str(aside) if moved else None}


# ---------------------------------------------------------------------------
# Stage 4: reference (bounding box of all frames, or a chosen light)
# ---------------------------------------------------------------------------

def _resolve_reference_frame(choice: str, frames: List[Path]) -> Path:
    p = Path(choice)
    if p.is_absolute():
        if not p.exists():
            raise FileNotFoundError(f"Reference frame not found: {p}")
        return p
    matches = [f for f in frames if f.name == choice or f.stem == p.stem or raw_stem(f) == p.stem]
    if not matches:
        raise FileNotFoundError(f"No calibrated frame of this target matches {choice!r}")
    return matches[0]


FAR_FRAME_CHOICES = ("ask", "reject", "keep")
CANVAS_PREVIEW = "canvas_preview.png"
CANVAS_PREVIEW_WITHOUT_FAR = "canvas_preview_without_far.png"


class CanvasDecisionNeeded(RuntimeError):
    """The union canvas would be too large because of a few far frames: someone has to
    choose between leaving them out and keeping them (state["canvas_check"] has the details)."""

    def __init__(self, check: Dict[str, Any]):
        self.check = check
        w, h = check["size"]
        kw, kh = check["size_without_far"]
        super().__init__(
            f"The union canvas would be {w} x {h} px ({check['ratio']:g}x one frame, limit "
            f"{check['max_area_ratio']:g}x) because {len(check['frames'])} of {check['n_frames']} frames are far "
            f"from the others; without them it is {kw} x {kh} px ({check['ratio_without_far']:g}x). "
            "Choose in the dashboard (Run pipeline tab), or rerun with --far-frames reject|keep. "
            f"Preview: {check['previews'].get('all')}")


def max_rotation_of(reg_cfg: Mapping[str, Any], override: Optional[float] = None) -> float:
    from skystack.canvas import DEFAULT_MAX_ROTATION
    value = override if override is not None else reg_cfg.get("max_rotation")
    return float(DEFAULT_MAX_ROTATION if value is None else value)


def canvas_limits(reg_cfg: Mapping[str, Any], orientation, max_rotation: float) -> Dict[str, Any]:
    """The canvas limit that goes with the rotation threshold: max_canvas_area 'auto' (the
    default) is what frames turned up to max_rotation make one frame's canvas grow to, plus
    dithering; a number in config overrides it."""
    from skystack.canvas import rotation_allowance
    allowance = rotation_allowance(max_rotation, orientation.width, orientation.height)
    configured = reg_cfg.get("max_canvas_area", "auto")
    auto = configured is None or str(configured).strip().lower() == "auto"
    return {**allowance, "max_canvas_area": allowance["max_canvas_area"] if auto else float(configured),
            "max_canvas_area_auto": auto}


def _canvas_sky(check: dict, rotated: Sequence = ()) -> dict:
    """plot_footprints' sky background: a few representative frames (one per pointing,
    rotated ones included) stretched under the outlines. Never fails the run."""
    from skystack.canvas import _box, outlines_on, representative_frames, sky_background
    try:
        base = check["_base"]
        frames = list(check.get("_frames") or []) + list(rotated)
        polygons = list(check["_polygons"]) + outlines_on(base, rotated)
        x0, y0, x1, y1 = _box(polygons)
        pad = 0.04 * max(x1 - x0, y1 - y0)
        box = (x0 - pad, y0 - pad, x1 + pad, y1 + pad)
        return {"sky": sky_background(representative_frames(frames, polygons), base, box), "sky_box": box}
    except Exception as e:
        logger.warning("Canvas preview without the sky picture: %s", e)
        return {}


def _far_frame_decision(paths: "TargetPaths", reg_cfg: Mapping[str, Any], solved, orientation,
                        far_frames: Optional[str], limits: Optional[Dict[str, Any]] = None,
                        rotated: Sequence = ()) -> List[str]:
    """Check the union canvas; returns the frames to leave out (paths), or raises
    CanvasDecisionNeeded. A decision is remembered for the frames it was made for, so a
    later run only asks again when new far frames appear. Only offset frames can be
    left out; rotated ones never reach this (see split_rotated)."""
    from skystack.canvas import check_canvas, plot_footprints

    limits = limits or canvas_limits(reg_cfg, orientation, max_rotation_of(reg_cfg))
    check = check_canvas(solved, orientation, float(limits["max_canvas_area"]), float(reg_cfg.get("far_offset", 0.1)))
    check["rotation"] = {k: v for k, v in limits.items() if k != "max_canvas_area"}
    sky = _canvas_sky(check, rotated) if reg_cfg.get("sky_preview", True) else {}
    previews = {"all": str(plot_footprints(check, paths.reference_dir / CANVAS_PREVIEW, rotated=rotated, **sky))}
    if check["far"]:
        previews["without_far"] = str(plot_footprints(check, paths.reference_dir / CANVAS_PREVIEW_WITHOUT_FAR,
                                                      without_far=True, rotated=rotated, **sky))
    else:
        (paths.reference_dir / CANVAS_PREVIEW_WITHOUT_FAR).unlink(missing_ok=True)
    far = sorted(str(f.path) for f in check["far"])
    summary = {k: v for k, v in check.items() if not k.startswith("_") and k not in ("far", "far_index")}
    summary.update(frames=far, previews=previews)
    if not check["too_large"] or not far:
        if check["too_large"]:
            logger.warning("The union canvas is %d x %d px (%.2fx one frame), but no frames stand out as far "
                           "from the others (a mosaic, or rotations?); keeping them all.", *check["size"], check["ratio"])
        _record(paths, "canvas_check", {**summary, "pending": False, "decision": None})
        return []

    earlier = load_state(paths).get("canvas_check") or {}
    choice = (far_frames or reg_cfg.get("far_frames") or "ask").lower()
    if choice not in FAR_FRAME_CHOICES:
        raise ValueError(f"far_frames must be one of {FAR_FRAME_CHOICES}, not {choice!r}")
    if choice == "ask" and earlier.get("decision") in ("reject", "keep") and set(far) <= set(earlier.get("frames") or []):
        choice = earlier["decision"]
        logger.info("Using the earlier decision for the %d far frames: %s", len(far), choice)
    if choice == "ask":
        _record(paths, "canvas_check", {**summary, "pending": True, "decision": None})
        raise CanvasDecisionNeeded(summary)
    _record(paths, "canvas_check", {**summary, "pending": False, "decision": choice})
    if choice == "keep":
        logger.info("Keeping the %d far frames: the canvas stays %d x %d px", len(far), *check["size"])
        return []
    logger.info("Leaving out %d far frames (canvas %d x %d px instead of %d x %d): %s", len(far),
                *check["size_without_far"], *check["size"], ", ".join(Path(f).name for f in far))
    return far


def stage_reference(
    config: Mapping[str, Any],
    target: str,
    sessions: Optional[List[str]] = None,
    reference_frame: Optional[str] = None,
    canvas_mode: Optional[str] = None,
    rebuild: bool = False,
    far_frames: Optional[str] = None,
    max_rotation: Optional[float] = None,
) -> Path:
    """Choose what to register against.

    Default: plate-solve every calibrated frame, build a canvas covering
    their union (or intersection) and render a reference image on it.
    With reference_frame (a path or file name): use that light as-is.

    An existing canvas reference is kept while it still covers every frame
    (unless rebuild), so adding a session doesn't move the geometry under
    frames already registered. When the reference does change, its id
    changes, and stage_register re-registers what was registered against
    the old one.

    Union canvas: when it would be larger than registration.max_canvas_area x one
    frame because of a few frames far from the rest, far_frames decides: "reject"
    leaves them out (they're skipped at registration), "keep" keeps them, "ask"
    (default) stops with CanvasDecisionNeeded and previews of both canvases.

    Frames turned more than registration.max_rotation (or `max_rotation`) degrees from
    the main rotation are never left out: they're registered and stacked, only kept out
    of the canvas geometry (state "rotated").
    """
    from skystack.canvas import build_canvas, canvas_covers, canvas_id, choose_orientation_frame, render_reference
    from skystack.platesolve import solve_frames

    paths = TargetPaths.from_config(config, target)
    reg_cfg = dict(config.get("registration", {}) or {})
    reference_frame = reference_frame or reg_cfg.get("reference_frame")
    canvas_mode = canvas_mode or reg_cfg.get("canvas", "union")

    frames = calibrated_frames(paths, sessions)
    if not frames:
        raise RuntimeError(f"No calibrated frames found for {target} in {paths.calibrated_dir}")

    previous = load_state(paths).get("reference") or {}
    previous_id = previous.get("id") or (canvas_id(previous["canvas"]) if previous.get("canvas") else
                                         (f"frame:{previous['reference']}" if previous.get("reference") else None))

    def changed(new_id: str) -> None:
        if previous_id and previous_id != new_id:
            logger.warning("The registration reference changed; frames registered against the previous "
                           "one will be re-registered by the 'register' stage.")

    if reference_frame:
        ref = _resolve_reference_frame(reference_frame, frames)
        logger.info("Registering against user-selected frame %s", ref.name)
        changed(f"frame:{ref}")
        _record(paths, "reference", {"mode": "frame", "reference": str(ref), "sessions": sessions,
                                     "id": f"frame:{ref}", "previous_id": previous_id})
        return ref

    solved_map = solve_frames(frames, config)
    solved = [s for s in solved_map.values() if s is not None]
    unsolved = [str(p) for p, s in solved_map.items() if s is None]
    if not solved:
        ref = frames[len(frames) // 2]
        logger.warning("No frame could be plate solved; falling back to registering against %s", ref.name)
        _record(paths, "reference", {"mode": "frame-fallback", "reference": str(ref),
                                     "unsolved": unsolved, "sessions": sessions})
        return ref

    from skystack.canvas import plausible_solutions
    solved, bad = plausible_solutions(solved)
    ignored = sorted(str(s.path) for s in bad)
    if bad:   # still registered (StarAlignment matches stars); only kept out of the canvas geometry
        logger.warning("Ignoring %d plate solution(s) that can't be right (centred far away from the others, or "
                       "at a different pixel scale) when building the canvas: %s", len(bad),
                       ", ".join(Path(f).name for f in ignored))
    filters = {s.path: read_header_info(s.path).get("FILTER") for s in solved}
    orientation = choose_orientation_frame(solved, filters, reg_cfg.get("preferred_filters", ["L"]))
    from skystack.canvas import disjoint_frames
    apart = disjoint_frames(solved, orientation)
    no_overlap = sorted(str(s.path) for s in apart)
    if apart:   # can't be registered onto the others: dropped from the canvas, its preview and registration
        logger.warning("Discarding %d frame(s) that don't overlap the others at all: %s", len(apart),
                       ", ".join(Path(f).name for f in no_overlap))
        solved = [s for s in solved if str(s.path) not in set(no_overlap)]
        orientation = choose_orientation_frame(solved, filters, reg_cfg.get("preferred_filters", ["L"]))
    # Turned frames: still registered and stacked (signal), but not part of the canvas
    from skystack.canvas import split_rotated
    max_rot = max_rotation_of(reg_cfg, max_rotation)
    solved, turned = split_rotated(solved, max_rot)
    rotated = sorted(str(s.path) for s in turned)
    if turned:
        logger.info("%d frame(s) are turned more than %g degrees from the others: they're registered and stacked, "
                    "but kept out of the canvas geometry: %s", len(turned), max_rot,
                    ", ".join(Path(f).name for f in rotated))
    limits = canvas_limits(reg_cfg, orientation, max_rot)
    logger.info("Rotation threshold %g degrees: frames within it grow the canvas up to %.2fx one frame "
                "(%.0f%% minimum overlap); canvas limit %.2fx%s", max_rot, limits["canvas_growth"],
                100 * limits["min_overlap"], limits["max_canvas_area"],
                " (auto)" if limits["max_canvas_area_auto"] else " (registration.max_canvas_area)")
    excluded: List[str] = []
    if canvas_mode == "union" and len(solved) > 2:
        excluded = _far_frame_decision(paths, reg_cfg, solved, orientation, far_frames, limits, rotated=turned)
        if excluded:
            solved = [s for s in solved if str(s.path) not in set(excluded)]
            orientation = choose_orientation_frame(solved, filters, reg_cfg.get("preferred_filters", ["L"]))
    canvas = build_canvas(solved, orientation, mode=canvas_mode)

    label = "_".join(sessions) if sessions else "all"
    ref_path = paths.reference_dir / f"reference_{canvas_mode}_{label}.xisf"
    if (not rebuild and previous.get("canvas") and previous.get("mode") == canvas_mode
            and Path(previous.get("reference", "")) == ref_path and ref_path.exists()
            and sorted(previous.get("excluded") or []) == sorted(excluded)   # left out frames: a smaller canvas
            and sorted(previous.get("no_overlap") or []) == no_overlap
            and canvas_covers(previous["canvas"], canvas)):
        logger.info("Keeping the existing reference %s: it already covers all %d frames "
                    "(--rebuild-reference to make a new one)", ref_path.name, len(solved))
        _record(paths, "reference", {**{k: v for k, v in previous.items() if k != "completed"},
                                     "id": previous_id, "unsolved": unsolved, "kept": True,
                                     "excluded": excluded, "ignored_solutions": ignored,
                                     "no_overlap": no_overlap, "rotated": rotated, "limits": limits})
        return ref_path

    render_reference(orientation, canvas, ref_path,
                     extra_keywords={"FILTER": filters.get(orientation.path), "OBJECT": target})
    new_id = canvas_id(canvas.to_dict())
    changed(new_id)
    _record(paths, "reference", {
        "mode": canvas_mode, "reference": str(ref_path), "source_frame": str(orientation.path),
        "canvas": canvas.to_dict(), "unsolved": unsolved, "sessions": sessions,
        "id": new_id, "previous_id": previous_id, "excluded": excluded, "ignored_solutions": ignored,
        "no_overlap": no_overlap, "rotated": rotated, "limits": limits,
    })
    return ref_path


# ---------------------------------------------------------------------------
# Stage 5: registration
# ---------------------------------------------------------------------------

def stage_register(
    config: Mapping[str, Any],
    target: str,
    sessions: Optional[List[str]] = None,
    reference: Optional[Path] = None,
    force: bool = False,
    backend=None,
) -> Dict[str, Any]:
    from skystack.backends import select_backend

    paths = TargetPaths.from_config(config, target)
    state = load_state(paths)
    ref_state = state.get("reference") or {}
    if reference is None:
        reference = ref_state.get("reference")
        if not reference:
            raise RuntimeError("No reference yet -- run the 'reference' stage first.")
        reference_id = ref_state.get("id")
    else:
        reference_id = f"frame:{reference}"
    reference = Path(reference)

    # Frames registered against a reference that has since changed no longer
    # line up with new ones (a different canvas, possibly turned 180 degrees):
    # register everything again. Older runs didn't record which reference they
    # used; those are assumed current (use force to redo them).
    registered_with = (state.get("register") or {}).get("reference_id") or reference_id
    if reference_id and registered_with != reference_id and not force:
        logger.warning("The reference changed since frames were last registered; re-registering all of them.")
        force = True

    frames = calibrated_frames(paths, sessions)
    left_out = {frame_key(Path(f)) for f in [*(ref_state.get("excluded") or []), *(ref_state.get("no_overlap") or [])]}
    if left_out:
        before = len(frames)
        frames = [f for f in frames if frame_key(f) not in left_out]
        logger.info("Leaving out %d frame(s) the reference was built without (far from the others, or not overlapping)",
                    before - len(frames))
    from skystack import ledger

    decided = ledger.decisions(paths)
    if not force:
        done = already_registered_stems(paths)
        frames = [f for f in frames if frame_key(f) not in done]
    else:   # frames decided whose files were cleaned up: kept ones are registered again when stacked
        on_disk = {frame_key(p) for d in (paths.registered_dir, paths.blinked_dir, paths.rejected_dir)
                   for p in _images_under(d, exclude_dirs=())}
        frames = [f for f in frames if frame_key(f) not in decided or frame_key(f) in on_disk]
    if not frames:
        logger.info("Nothing new to register for %s", target)
        return _record(paths, "register", {"registered": 0, "failed": [],
                                           "reference_id": reference_id})["register"]
    # where frames already triaged live, so re-registered copies replace them in place
    triaged = {frame_key(p): p for d in (paths.blinked_dir, paths.rejected_dir)
               for p in _images_under(d, exclude_dirs=()) if p.stem.endswith(REGISTERED_POSTFIX)} if force else {}

    backend = backend or select_backend(config)
    backend.start()
    try:
        reg_cfg = config.get("registration", {}) or {}
        outputs = backend.register(
            frames, reference, paths.registered_dir, postfix=REGISTERED_POSTFIX,
            distortion_correction=reg_cfg.get("distortion_correction", True),
            drizzle_data=bool(reg_cfg.get("drizzle_data", True)),
        )
    finally:
        backend.stop()

    replaced = 0
    for out in outputs.values():
        copy = triaged.get(frame_key(out))
        if copy is None and decided.get(frame_key(out)) in (ledger.KEPT, ledger.REJECTED):
            copy = (paths.blinked_dir if decided[frame_key(out)] == ledger.KEPT else paths.rejected_dir) / Path(out).name
        if copy is not None and Path(out).exists():
            Path(copy).parent.mkdir(parents=True, exist_ok=True)
            Path(out).replace(copy)   # keep the triage decision, with the new registration
            if Path(out).with_suffix(".xdrz").exists():
                Path(out).with_suffix(".xdrz").replace(Path(copy).with_suffix(".xdrz"))
            replaced += 1
    if replaced:
        logger.info("Replaced %d already-triaged frames (BLINKED/, REJECTED/) with their new registration", replaced)

    failed = [str(f) for f in frames if f not in outputs]
    if failed:
        logger.warning("%d of %d frames failed to register", len(failed), len(frames))
    return _record(paths, "register", {"reference": str(reference), "reference_id": reference_id,
                                       "registered": len(outputs), "replaced_triaged": replaced,
                                       "failed": failed, "sessions": sessions, "forced": bool(force)})["register"]


# ---------------------------------------------------------------------------
# Stage 4: measure frame quality (SubframeSelector) -- right after calibration
# ---------------------------------------------------------------------------

DB_PATH = SKYSTACK_DIR / "skystack.db"


def _open_db():
    from skystack_db import SkyStackDatabase

    return SkyStackDatabase(DB_PATH)


def _frame_header_fields(path: Path) -> Dict[str, Any]:
    try:
        hdr = read_header_info(path)
    except Exception:
        hdr = {}
    try:
        exptime = float(hdr.get("EXPTIME") or hdr.get("EXPOSURE"))
    except (TypeError, ValueError):
        exptime = None
    return {
        "filter_name": str(hdr["FILTER"]).strip() if hdr.get("FILTER") else None,
        "exposure_time": exptime,
        "date_obs": hdr.get("DATE-OBS"),
    }


def stage_measure(
    config: Mapping[str, Any],
    target: str,
    sessions: Optional[List[str]] = None,
    force: bool = False,
    backend=None,
) -> Dict[str, Any]:
    """Measure FWHM, eccentricity, star count, PSF signal weight, ... of the
    target's calibrated frames into skystack.db (frame_metrics)."""
    from skystack.backends import select_backend
    from skystack.frame_metrics import frame_records

    paths = TargetPaths.from_config(config, target)
    cfg = dict(config.get("measurement", {}) or {})
    frames = calibrated_frames(paths, sessions)
    if not force:
        with _open_db() as db:
            done = db.measured_stems(target)
        frames = [f for f in frames if frame_key(f) not in done]
    if not frames:
        logger.info("Nothing new to measure for %s", target)
        return _record(paths, "measure", {"measured": 0, "failed": [], "sessions": sessions})["measure"]

    # Batches bound each PixInsight call and save progress as it goes.
    batch_size = max(1, int(cfg.get("batch_size", 200)))
    measured, failed = 0, []
    backend = backend or select_backend(config)
    backend.start()
    try:
        for start in range(0, len(frames), batch_size):
            batch = frames[start:start + batch_size]
            logger.info("Measuring frames %d-%d of %d", start + 1, start + len(batch), len(frames))
            results = backend.measure(batch, subframe_scale=float(cfg.get("subframe_scale", 1.0)),
                                      camera_gain=float(cfg.get("camera_gain", 1.0)))
            rows = [{"raw_stem": frame_key(f), "file_path": str(f), **_frame_header_fields(f), **rec}
                    for f, rec in frame_records(results)]
            with _open_db() as db:
                db.upsert_frame_metrics(target, rows)
            measured += len(rows)
            failed += [str(f) for f in batch if f not in results]
    finally:
        backend.stop()

    if failed:
        logger.warning("%d of %d frames could not be measured", len(failed), len(frames))
    return _record(paths, "measure", {"measured": measured, "failed": failed,
                                      "sessions": sessions})["measure"]


def measured_frame_count(target: str, frames: Iterable[Path]) -> int:
    """How many of these frames have metrics (by raw stem) in skystack.db."""
    try:
        with _open_db() as db:
            done = db.measured_stems(target)
    except Exception:
        return 0
    return sum(frame_key(f) in done for f in frames)


def _triage_metrics(target: str, frames: List[Path]):
    """({frame file name: {metric: value}}, metric spec) for the triage page's
    subframe selector. Metrics are looked up by raw stem, so measurements of
    the calibrated frames apply to their registered versions."""
    from skystack.frame_metrics import METRICS

    spec = [{"key": k, "label": m.label, "better": m.better} for k, m in METRICS.items() if m.selectable]
    try:
        with _open_db() as db:
            df = db.frame_metrics_frame(target)
    except Exception as e:  # metrics are a nice-to-have on the page
        logger.warning("Could not load frame metrics: %s", e)
        return {}, spec
    by_stem = {r["raw_stem"]: r for r in df.to_dict("records")}
    out = {}
    for f in frames:
        r = by_stem.get(frame_key(f))
        if r:
            out[f.name] = {s["key"]: (r.get(s["key"]) if r.get(s["key"]) == r.get(s["key"]) else None)  # NaN -> None
                           for s in spec}
    if frames and not out:
        logger.warning("No frame metrics for %s -- run the 'measure' stage to get the subframe selector.", target)
    return out, spec


# ---------------------------------------------------------------------------
# Stage 7: triage -- send to reviewers, or review here / apply returned decisions
# ---------------------------------------------------------------------------

def load_decisions_file(path: Optional[Path]) -> Optional[Dict[str, Any]]:
    """A decisions file to start a triage page from (None: start fresh)."""
    from skystack.triage import DECISIONS_FORMAT

    if not path:
        return None
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if data.get("format") != DECISIONS_FORMAT:
        raise ValueError(f"{path} is not a SkyStack triage decisions file")
    return data


def decision_files(paths: TargetPaths) -> List[Dict[str, Any]]:
    """Saved decisions files for the target (newest first), with who/when/how many."""
    out = []
    for p in (paths.triage_dir / "decisions").glob("*.json") if (paths.triage_dir / "decisions").exists() else []:
        try:
            d = load_decisions_file(p)
        except (ValueError, OSError, json.JSONDecodeError):
            continue
        out.append({"path": p, "reviewer": d.get("reviewer") or "", "session_id": d.get("session_id"),
                    "created": d.get("created_utc") or datetime.fromtimestamp(p.stat().st_mtime).isoformat(),
                    "rejected": len(d.get("discarded", [])), "total": d.get("total"),
                    "cuts": sum(len(m) for m in (d.get("metric_cuts") or {}).values())})
    return sorted(out, key=lambda r: str(r["created"]), reverse=True)


def _build_triage(
    config: Mapping[str, Any],
    target: str,
    sessions: Optional[List[str]],
    session_id: str,
    local: Optional[Dict[str, Any]] = None,
    scope: str = "pending",
    web: bool = False,
    preload: Optional[Path] = None,
) -> Dict[str, Any]:
    from skystack.triage import build_triage_package

    paths = TargetPaths.from_config(config, target)
    cfg = dict(config.get("remote_triage", {}) or {})
    frames = triage_candidates(paths, scope, sessions)
    if not frames:
        what = "waiting for triage" if scope == "pending" else "registered"
        raise RuntimeError(f"No frames {what} for {target} under {paths.root}")

    safe_target = "".join(c if c.isalnum() or c in "-_" else "_" for c in target)
    html = paths.triage_dir / f"{safe_target}_triage_{session_id}.html"
    manifest_path = paths.triage_dir / f"{session_id}.manifest.json"
    # previews can be bigger when the page never leaves this machine
    on_this_pc = bool(local) and not web
    preview_size = int(cfg.get("local_preview_size", 2400) if on_this_pc else cfg.get("preview_size", 1200))
    metrics, spec = _triage_metrics(target, frames)
    build_triage_package(
        frames, paths.root, html, manifest_path, target,
        session_label=", ".join(sessions) if sessions else "all sessions",
        session_id=session_id,
        preview_size=preview_size,
        quality=int(cfg.get("jpeg_quality", 80)),
        workers=int(cfg.get("workers", 4)),
        metrics=metrics, metric_spec=spec, local=local, preload=load_decisions_file(preload),
    )
    return {"session_id": session_id, "package": str(html), "manifest": str(manifest_path),
            "n_frames": len(frames), "n_measured": len(metrics), "sessions": sessions, "scope": scope}


def stage_triage_send(
    config: Mapping[str, Any],
    target: str,
    sessions: Optional[List[str]] = None,
    deliver: bool = True,
    scope: str = "pending",
    preload: Optional[Path] = None,
) -> Dict[str, Any]:
    """Build the self-contained triage page and send it to reviewers
    (outbox + Discord); their decisions files come back for apply-triage."""
    from skystack.delivery import deliver_package
    from skystack.triage import new_session_id

    paths = TargetPaths.from_config(config, target)
    cfg = dict(config.get("remote_triage", {}) or {})
    info = _build_triage(config, target, sessions, new_session_id(), scope=scope, preload=preload)
    delivery = {}
    if deliver:
        delivery = deliver_package(Path(info["package"]), cfg, target, info["n_frames"], info["session_id"])
    return _record(paths, "triage", {**info, "mode": "remote", "delivery": delivery,
                                     "applied": False})["triage"]


def stage_triage_web(
    config: Mapping[str, Any],
    target: str,
    sessions: Optional[List[str]] = None,
    then_argv: Optional[List[str]] = None,
    next_steps: str = "",
    scope: str = "pending",
    preload: Optional[Path] = None,
    requested_by: Optional[str] = None,
) -> Dict[str, Any]:
    """Build the triage page for review in someone's own browser (served by
    skystack/triage_server.py) and register it; returns the session entry,
    whose path is session_path(entry). Finishing the review there queues
    then_argv + [decisions file] (default: just apply the decisions)."""
    from skystack.triage import new_session_id
    from skystack.triage_server import register_session, session_path

    paths = TargetPaths.from_config(config, target)
    session_id = new_session_id()
    info = _build_triage(config, target, sessions, session_id, scope=scope, web=True, preload=preload,
                         local={"submit_url": "submit", "next_steps": next_steps or "applying the decisions"})
    entry = register_session(session_id, target, Path(info["package"]), paths.triage_dir / "decisions",
                             then_argv or ["apply-triage", "-t", target], next_steps, requested_by)
    _record(paths, "triage", {**info, "mode": "web", "web_path": session_path(entry),
                              "requested_by": requested_by, "applied": False})
    logger.info("Web review ready: %s (%d frames)", session_path(entry), info["n_frames"])
    return entry


def stage_triage_local(
    config: Mapping[str, Any],
    target: str,
    sessions: Optional[List[str]] = None,
    next_steps: str = "",
    open_window: bool = True,
    timeout_s: Optional[float] = None,
    scope: str = "pending",
    preload: Optional[Path] = None,
) -> Path:
    """Open the triage tool on this machine and wait for "Finish review".
    Returns the saved decisions file (ready for stage_apply_triage)."""
    from skystack.local_review import ReviewServer, open_app_window
    from skystack.triage import DECISIONS_FORMAT, new_session_id

    paths = TargetPaths.from_config(config, target)
    cfg = dict(config.get("remote_triage", {}) or {})
    session_id = new_session_id()
    built: Dict[str, Any] = {}

    def html_for(base_url: str) -> bytes:
        built.update(_build_triage(config, target, sessions, session_id,
                                   local={"submit_url": base_url + "/submit", "next_steps": next_steps},
                                   scope=scope, preload=preload))
        return Path(built["package"]).read_bytes()

    def validate(data: Dict[str, Any]) -> None:
        if data.get("format") != DECISIONS_FORMAT or data.get("session_id") != session_id:
            raise ValueError("These decisions are not for this review session.")

    server = ReviewServer(html_for, validate)
    _record(paths, "triage", {**built, "mode": "local", "applied": False})
    logger.info("Triage tool: %s -- finish the review there (Finish review) to continue.", server.base_url)
    if open_window:
        open_app_window(server.base_url, str(cfg.get("local_browser", "auto")))
    decisions = server.serve_until_submitted(timeout_s)
    if decisions is None:
        raise RuntimeError("The review wasn't finished (timed out waiting for Finish review).")

    out = paths.triage_dir / "decisions" / f"{session_id}_local.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(decisions, indent=2), encoding="utf-8")
    logger.info("Review finished: %d of %d frames selected (%d rejected by metric cuts).",
                decisions.get("kept_count", 0), decisions.get("total", 0),
                len(decisions.get("metric_rejected", [])))
    return out


def stage_triage_auto(
    config: Mapping[str, Any],
    target: str,
    sessions: Optional[List[str]] = None,
    scope: str = "pending",
    night_cuts: bool = False,
) -> Path:
    """Triage without a review: the page's suggested cuts per filter/exposure group
    (skystack/auto_triage.py). Writes a manifest and a decisions file, as a review would
    (no page is built); returns the decisions file, for stage_apply_triage(delete=False).
    night_cuts: the background and SNR cuts too (Full automatique)."""
    from skystack import auto_triage as A
    from skystack.triage import DECISIONS_FORMAT, MANIFEST_FORMAT, _frame_info, new_session_id

    paths = TargetPaths.from_config(config, target)
    frames = triage_candidates(paths, scope, sessions)
    if not frames:
        what = "waiting for triage" if scope == "pending" else "registered"
        raise RuntimeError(f"No frames {what} for {target} under {paths.root}")
    metrics, _ = _triage_metrics(target, frames)
    rows = [{"key": f.relative_to(paths.root).as_posix(), "path": f, **_frame_info(f), "metrics": metrics.get(f.name)}
            for f in sorted(frames)]
    result = A.decide(rows, A.settings(config)["rules"], night_cuts)
    session_id = new_session_id()
    created = datetime.now(timezone.utc).isoformat(timespec="seconds")
    label = ", ".join(sessions) if sessions else "all sessions"

    manifest_path = paths.triage_dir / f"{session_id}.manifest.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps({
        "format": MANIFEST_FORMAT, "version": 1, "session_id": session_id, "target": target,
        "session_label": label, "created_utc": created, "root": str(paths.root), "package": None,
        "frames": {r["key"]: str(r["path"]) for r in rows}}, indent=2), encoding="utf-8")
    rejected = sorted(result["rejected"])
    decisions = {
        "format": DECISIONS_FORMAT, "version": 2, "session_id": session_id, "target": target,
        "reviewer": A.REVIEWER, "created_utc": created, "auto": True,
        "total": len(rows), "kept_count": len(rows) - len(rejected),
        "discarded": rejected, "metric_rejected": rejected, "overrides": {},
        "metric_cuts": result["cuts"], "reasons": result["rejected"], "groups": result["groups"],
        "nights": result["nights"], **({"night_cuts": result["night_cuts"]} if night_cuts else {}),
    }
    out = paths.triage_dir / "decisions" / f"{session_id}_auto.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(decisions, indent=2), encoding="utf-8")
    if not metrics:
        logger.warning("Auto triage: no frame metrics for %s (run 'measure'); every frame is kept", target)
    for g, n in sorted(result["groups"].items()):
        logger.info("Auto triage %-22s %d of %d kept (%d measured); cuts: %s", g, n["total"] - n["rejected"],
                    n["total"], n["measured"],
                    ", ".join(f"{k} {v:g}" for k, v in (result["cuts"].get(g) or {}).items()) or "none")
    _record(paths, "triage", {"session_id": session_id, "package": None, "manifest": str(manifest_path),
                              "decisions": str(out), "n_frames": len(rows), "n_measured": len(metrics),
                              "sessions": sessions, "scope": scope, "mode": "auto", "applied": False})
    return out


def stage_apply_triage(
    config: Mapping[str, Any],
    target: str,
    decision_files: List[Path],
    manifest: Optional[Path] = None,
    dry_run: bool = False,
    delete: Optional[bool] = None,
) -> Dict[str, Any]:
    """Move the frames as the decisions say. delete: rejected frames deleted instead of
    moved to REJECTED/ (default: remote_triage.delete_rejected; an auto triage never does)."""
    from skystack.triage import apply_decisions

    paths = TargetPaths.from_config(config, target)
    state = load_state(paths)
    if manifest is None:
        manifest = state.get("triage", {}).get("manifest")
        if not manifest:
            raise RuntimeError("No triage package on record -- pass --manifest explicitly.")
    if delete is None:
        delete = bool((config.get("remote_triage", {}) or {}).get("delete_rejected", False))

    summary = apply_decisions(
        Path(manifest), decision_files, keep_dir=paths.blinked_dir,
        reject_dir=None if delete else paths.rejected_dir,
        delete_rejected=delete, dry_run=dry_run,
    )
    logger.info("Triage applied: %d kept, %d rejected, %d missing (reviewers: %s)",
                summary["kept"], summary["rejected"], summary["missing"], ", ".join(summary["reviewers"]))
    if not dry_run:
        _record_decisions(paths, Path(manifest), decision_files, delete)
        triage = {**state.get("triage", {}), "applied": True, "manifest": str(manifest),
                  "kept": summary["kept"], "rejected": summary["rejected"],
                  "metric_rejected": summary["metric_rejected"], "metric_cuts": summary["metric_cuts"],
                  "reviewers": summary["reviewers"]}
        state["triage"] = triage
        save_state(paths, state)
    return summary


def _record_decisions(paths: TargetPaths, manifest: Path, decision_files: List[Path], deleted: bool) -> int:
    """Every frame of an applied triage, on record in LOGS/decisions.json."""
    from skystack import ledger
    from skystack.triage import load_decisions

    m = json.loads(Path(manifest).read_text(encoding="utf-8"))
    d = load_decisions(decision_files, m["session_id"])
    by = ", ".join(d.get("reviewers") or []) or None
    out = {}
    for key, path_str in m["frames"].items():
        rejected = key in d["discarded"]
        out[frame_key(Path(path_str))] = {
            "decision": ledger.REJECTED if rejected else ledger.KEPT,
            "reason": ("metric cut" if key in d["metric_rejected"] else "by eye") if rejected else None,
            "by": by, "session": m["session_id"], **({"deleted": True} if rejected and deleted else {}),
        }
    return ledger.record(paths, out)


# ---------------------------------------------------------------------------
# Stage 8: local normalization + integration
# ---------------------------------------------------------------------------

def choose_rejection(n_frames: int, thresholds: Optional[Mapping[str, int]] = None) -> str:
    """Rejection algorithm by frame count, mirroring WBPP's auto choice."""
    t = {"percentile_below": 8, "winsorized_below": 20, **(thresholds or {})}
    if n_frames < t["percentile_below"]:
        return "PercentileClip"
    if n_frames < t["winsorized_below"]:
        return "WinsorizedSigmaClip"
    return "LinearFit"


def _fmt_num(v, fmt="{:.2f}"):
    try:
        return fmt.format(float(v))
    except (TypeError, ValueError):
        return str(v)


def group_for_stacking(frames: Iterable[Path]) -> Dict[tuple, List[Path]]:
    groups: Dict[tuple, List[Path]] = defaultdict(list)
    for f in frames:
        hdr = read_header_info(f)
        key = (
            str(hdr.get("FILTER") or "NOFILTER").strip(),
            _fmt_num(hdr.get("EXPTIME") or hdr.get("EXPOSURE")),
            _fmt_num(hdr.get("XBINNING") or 1, "{:.0f}"),
        )
        groups[key].append(f)
    return dict(groups)


DRIZZLE_KERNELS = ("square", "circular", "gaussian")

# Rejection: "auto" picks by frame count (choose_rejection); the rest are
# ImageIntegration's algorithms, by the name integration_script.js expects.
REJECTION_METHODS = {
    "auto": ("Auto: by frame count (percentile < 8 < winsorized < 20 < linear fit)", None),
    "none": ("No rejection", "NoRejection"),
    "percentile": ("Percentile clipping", "PercentileClip"),
    "sigma": ("Sigma clipping", "SigmaClip"),
    "winsorized": ("Winsorized sigma clipping", "WinsorizedSigmaClip"),
    "averaged_sigma": ("Averaged sigma clipping", "AveragedSigmaClip"),
    "linear_fit": ("Linear fit clipping", "LinearFit"),
    "esd": ("Generalized extreme studentized deviate (ESD)", "ESD"),
    "rcr": ("Robust Chauvenet rejection (RCR)", "RCR"),
}
# ImageIntegration parameters per algorithm, with WBPP's defaults for lights
REJECTION_PARAMS = {
    "PercentileClip": {"pcClipLow": 0.2, "pcClipHigh": 0.1},
    "SigmaClip": {"sigmaLow": 4.0, "sigmaHigh": 3.0},
    "WinsorizedSigmaClip": {"sigmaLow": 4.0, "sigmaHigh": 3.0},
    "AveragedSigmaClip": {"sigmaLow": 4.0, "sigmaHigh": 3.0},
    "LinearFit": {"linearFitLow": 5.0, "linearFitHigh": 3.5},
    "ESD": {"esdOutliersFraction": 0.3, "esdAlpha": 0.05},
    "RCR": {"rcrLimit": 0.1},
    "NoRejection": {},
}


RANGE_LOW = 5e-6   # ~0.3 ADU: above the 0s, below the faintest sky (StDr 36's O: 0.01% of the sky under 2e-6)


def range_low(stacking: Mapping[str, Any]) -> float:
    """ImageIntegration's Range low (0-1): pixels at or under it are left out of the
    rejection statistics and the average. Not 0: the 0s outside each registered frame's
    footprint (union canvas) and in masked trails get interpolated to tiny non-zero values
    at their edges, which would otherwise drag the clipping statistics down. Kept tiny:
    without an output pedestal, narrowband sky sits only a few ADU above 0."""
    v = stacking.get("range_low", RANGE_LOW)
    v = RANGE_LOW if v is None else float(v)
    if not 0 <= v < 0.01:
        raise ValueError(f"stacking.range_low must be between 0 and 0.01 (got {v})")
    return v


def rejection_params(config: Mapping[str, Any], algorithm: str,
                     overrides: Optional[Mapping[str, float]] = None) -> Dict[str, float]:
    """The algorithm's parameters: WBPP's defaults < stacking.rejection_params < overrides."""
    known = REJECTION_PARAMS.get(algorithm, {})
    cfg = ((config.get("stacking", {}) or {}).get("rejection_params")) or {}
    out = dict(known)
    for source in (cfg, overrides or {}):
        out.update({k: float(v) for k, v in source.items() if k in known and v is not None})
    return out


def stack_options(config: Mapping[str, Any], weighting: Optional[str] = None,
                  local_normalization: Optional[bool] = None, drizzle: Optional[bool] = None,
                  drizzle_scale: Optional[float] = None, drizzle_shrink: Optional[float] = None,
                  drizzle_kernel: Optional[str] = None, rejection: Optional[str] = None,
                  rejection_overrides: Optional[Mapping[str, float]] = None,
                  trail_masking: Optional[bool] = None, trail_image: Optional[bool] = None) -> Dict[str, Any]:
    """Stacking options: arguments where given, else config.yaml's stacking section."""
    from skystack import trails
    from skystack.weighting import preset

    cfg = dict(config.get("stacking", {}) or {})
    dz = dict(cfg.get("drizzle", {}) or {})
    opts = {
        "weighting": preset(config, weighting)["name"],
        "local_normalization": bool(cfg.get("local_normalization", True) if local_normalization is None
                                    else local_normalization),
        "drizzle": bool(dz.get("enabled", False) if drizzle is None else drizzle),
        "drizzle_scale": float(drizzle_scale or dz.get("scale", 2)),
        "drizzle_shrink": float(drizzle_shrink if drizzle_shrink is not None else dz.get("drop_shrink", 0.9)),
        "drizzle_kernel": str(drizzle_kernel or dz.get("kernel", "square")).lower(),
        "rejection": str(rejection or cfg.get("rejection", "auto")).lower(),
        "rejection_overrides": dict(rejection_overrides or {}),
        "trail_masking": trails.settings(config, trail_masking)["enabled"],
        "trail_image": bool(trails.settings(config)["image"] if trail_image is None else trail_image),
    }
    if opts["rejection"] not in REJECTION_METHODS:
        raise ValueError(f"Unknown rejection {opts['rejection']!r}; use one of {list(REJECTION_METHODS)}")
    if opts["drizzle_kernel"] not in DRIZZLE_KERNELS:
        raise ValueError(f"Unknown drizzle kernel {opts['drizzle_kernel']!r}; use one of {DRIZZLE_KERNELS}")
    if not 1 <= opts["drizzle_scale"] <= 4:
        raise ValueError("Drizzle scale must be between 1 and 4")
    return opts


def _group_weights(target: str, files: List[Path], spec: Mapping[str, Any]) -> Dict[Path, float]:
    """Formula weights for one stacking group, from the measured metrics."""
    from skystack.weighting import formula_weights

    try:
        with _open_db() as db:
            rows = {r["raw_stem"]: r for r in db.frame_metrics_frame(target).to_dict("records")}
    except Exception as e:
        logger.warning("No frame metrics (%s); every frame gets the same weight", e)
        rows = {}
    metrics = [rows.get(frame_key(f)) for f in files]
    missing = sum(m is None for m in metrics)
    if missing:
        logger.warning("%d of %d frames have no metrics (run 'measure'); they get the group's median weight",
                       missing, len(files))
    return dict(zip(files, formula_weights(metrics, spec)))


def _ensure_drizzle_data(config: Mapping[str, Any], paths: TargetPaths, frames: List[Path], backend) -> List[Path]:
    """Make sure every frame has its .xdrz. Frames registered before drizzle data
    was kept get theirs by registering their calibrated frame again (into a
    scratch folder; only the .xdrz is kept). Returns the frames still lacking it."""
    import shutil

    missing = [f for f in frames if not f.with_suffix(".xdrz").exists()]
    if not missing:
        return []
    reference = (load_state(paths).get("reference") or {}).get("reference")
    calibrated = {frame_key(c): c for c in calibrated_frames(paths)}
    sources = {calibrated[frame_key(f)]: f for f in missing if frame_key(f) in calibrated}
    if not reference or not sources:
        return missing
    logger.info("Making drizzle data for %d frames registered without it (registering their calibrated "
                "frames again against the same reference)", len(sources))
    scratch = paths.drizzle_dir
    try:
        outputs = backend.register(list(sources), Path(reference), scratch, postfix=REGISTERED_POSTFIX,
                                   distortion_correction=(config.get("registration", {}) or {}).get(
                                       "distortion_correction", True),
                                   drizzle_data=True)
        for src, out in outputs.items():
            made = Path(out).with_suffix(".xdrz")
            if made.exists():
                made.replace(sources[src].with_suffix(".xdrz"))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return [f for f in frames if not f.with_suffix(".xdrz").exists()]


def _supersede(path: Path, master_dir: Path) -> None:
    if path.exists():
        superseded = master_dir / "superseded"
        superseded.mkdir(parents=True, exist_ok=True)
        path.replace(superseded / f"{path.stem}_{datetime.now():%Y%m%d%H%M%S}{path.suffix}")


def stage_stack(config: Mapping[str, Any], target: str, backend=None,
                options: Optional[Mapping[str, Any]] = None) -> List[Dict[str, Any]]:
    """Integrate the kept frames per filter/exposure: weighting, local
    normalization and drizzle as in `options` (see stack_options)."""
    from skystack.backends import select_backend
    from skystack.weighting import preset

    paths = TargetPaths.from_config(config, target)
    cfg = dict(config.get("stacking", {}) or {})
    from astro_utils.pixinsight_cli import MIN_INTEGRATION_FRAMES

    min_frames = max(int(cfg.get("min_frames", 3)), MIN_INTEGRATION_FRAMES)   # PixInsight can't do fewer
    opts = {**stack_options(config), **(options or {})}
    weighting = preset(config, opts["weighting"])

    from skystack import ledger

    backend = backend or select_backend(config)
    restored = ledger.restore_kept(config, paths, backend)   # kept frames WORK/ cleanup removed
    frames = _images_under(paths.blinked_dir, exclude_dirs=())
    if not frames:
        raise RuntimeError(f"No triaged frames in {paths.blinked_dir} -- apply triage decisions first.")
    logger.info("Stacking %s: weighting %s, local normalization %s, drizzle %s, trail masking %s", target,
                weighting["label"], "on" if opts["local_normalization"] else "off",
                f"{opts['drizzle_scale']:g}x {opts['drizzle_kernel']}" if opts["drizzle"] else "off",
                "on" if opts.get("trail_masking", True) else "off")

    # PixInsight writes into master/stacking/; a master replaces the current one only once
    # it exists, so a cancelled or failed stack leaves the current masters in place
    staging = paths.master_dir / "stacking"
    shutil.rmtree(staging, ignore_errors=True)
    groups, skipped = [], []
    for (filt, exptime, binning), files in sorted(group_for_stacking(frames).items()):
        name = f"BIN-{binning}_EXPOSURE-{exptime}s_FILTER-{filt}"
        if len(files) < min_frames:
            logger.warning("Skipping %s: only %d frames (need %d)", name, len(files), min_frames)
            skipped.append({"name": name, "status": "skipped", "n_frames": len(files)})
            continue
        out = paths.master_dir / f"masterLight_{name}.xisf"
        algorithm = REJECTION_METHODS[opts["rejection"]][1] or choose_rejection(len(files),
                                                                                 cfg.get("rejection_thresholds"))
        group = {
            "name": name, "files": files, "output_path": staging / out.name, "final_path": out,
            "rejection": algorithm,
            "rejection_params": rejection_params(config, algorithm, opts["rejection_overrides"]),
            "filter": filt, "exptime": exptime,
            "local_normalization": opts["local_normalization"],
            "weighting": {"formula": "csv"}.get(weighting["mode"], weighting["mode"]),
            "rejection_maps": bool(cfg.get("rejection_maps", True)),   # kept in the master XISF
            "range_low": range_low(cfg),
            "console_log": staging / f"{name}.pixinsight.log",          # moved to LOGS/stacks/ below
        }
        if weighting["mode"] == "formula":
            group["weights"] = _group_weights(target, files, weighting)
        if opts["drizzle"]:
            dz_out = paths.master_dir / f"masterLight_{name}_drizzle{opts['drizzle_scale']:g}x.xisf"
            group["drizzle"] = {"files": [f.with_suffix(".xdrz") for f in files],
                                "output_path": staging / dz_out.name, "final_path": dz_out,
                                "scale": opts["drizzle_scale"], "drop_shrink": opts["drizzle_shrink"],
                                "kernel": opts["drizzle_kernel"]}
        groups.append(group)
    if not groups:
        raise RuntimeError("Nothing to stack: every filter/exposure has fewer than "
                           f"{min_frames} kept frames ("
                           + ", ".join(f"{s['name']}: {s['n_frames']}" for s in skipped) + ")")

    results: List[Dict[str, Any]] = []
    if groups:
        staging.mkdir(parents=True, exist_ok=True)
        backend.start()
        try:
            if opts["drizzle"]:
                still = _ensure_drizzle_data(config, paths, [f for g in groups for f in g["files"]], backend)
                for g in groups:
                    if any(f in still for f in g["files"]):
                        logger.warning("%s: %d frames have no drizzle data; no drizzled master for this group",
                                       g["name"], sum(f in still for f in g["files"]))
                        g.pop("drizzle")
            _mask_trails(config, paths, groups, opts)
            results = backend.integrate(groups, paths.ln_dir, ln_scale=int(cfg.get("ln_scale", 1024)))
        finally:
            backend.stop()

    by_name = {g["name"]: g for g in groups}
    no_dark = no_dark_frames(paths)
    for r in results:   # frames calibrated without a master dark: the dashboard flags the stack
        keys = sorted(k for k in map(frame_key, by_name.get(r["name"], {}).get("files") or []) if k in no_dark)
        r["no_dark_frames"] = keys
        if keys and r.get("status") == "ok":
            logger.warning("%s: %d of its frames had no master dark (calibrated with the flat only); "
                           "this stack isn't fully calibrated", r["name"], len(keys))
    for r in results:   # the new masters replace the current ones
        g = by_name.get(r["name"])
        if not g or r.get("status") != "ok":
            continue
        for part, key in ((g, "output_path"), (g.get("drizzle"), "drizzle_path")):
            if not part:
                continue
            made, final = Path(part["output_path"]), Path(part["final_path"])
            if made.exists():
                _supersede(final, paths.master_dir)
                made.replace(final)
                part["output_path"] = final
                if r.get(key):
                    r[key] = str(final)
            elif key == "output_path":
                r.update(status="error", error=f"PixInsight reported success but wrote no {made.name}")
    for r in results:   # PixInsight's console output for each group, kept with the stack logs
        made = Path(r.get("console_log") or by_name.get(r["name"], {}).get("console_log") or "")
        r.pop("console_log", None)
        if made.name and made.is_file():
            r["console_log"] = str(ledger.keep_console_log(paths, made, r["name"]))
    shutil.rmtree(staging, ignore_errors=True)
    for r in results:
        g = by_name.get(r["name"], {})
        r.update({"filter": g.get("filter"), "exptime": g.get("exptime"),
                  "rejection": g.get("rejection"), "rejection_params": g.get("rejection_params"),
                  "weighting": weighting["name"],
                  "local_normalization": opts["local_normalization"],
                  "drizzle": ({k: g["drizzle"][k] for k in ("scale", "drop_shrink", "kernel")}
                              if g.get("drizzle") else None)})
    reference = load_state(paths).get("reference") or {}
    for r in results:
        if r.get("status") == "ok" and r["name"] in by_name:
            r["stack_log"] = str(ledger.write_stack_log(paths, by_name[r["name"]], r, opts, reference))
            if opts.get("trail_image") and by_name[r["name"]].get("trails"):
                try:
                    made = ledger.make_trail_image(r["stack_log"])
                    if made:
                        r["trail_image"] = str(made)
                        logger.info("%s: trail image %s", r["name"], made)
                except Exception as e:   # only a picture: the stack stands
                    logger.warning("%s: no trail image (%s: %s)", r["name"], type(e).__name__, e)
    results += skipped
    paths.summary_file.parent.mkdir(parents=True, exist_ok=True)
    paths.summary_file.write_text(json.dumps(results, indent=2, default=str))
    if any(r.get("status") == "ok" for r in results):
        from skystack.target_summary import make_master_previews
        make_master_previews(paths)
    _record(paths, "stack", {"groups": results, "restored": restored})
    for r in results:
        logger.info("  %-40s %s", r["name"], r.get("status"))
    _prune_superseded(config, paths)
    return results


def _mask_trails(config: Mapping[str, Any], paths: TargetPaths, groups: List[Dict[str, Any]],
                 opts: Mapping[str, Any]) -> None:
    """Satellite/aircraft trails (skystack/trails.py): each group's frames with a trail are
    stacked from a copy with the trail set to 0, which the integration leaves out. The
    drizzle data stays the frames' own (ImageIntegration writes the rejection into it)."""
    from skystack import trails

    topts = trails.settings(config, opts.get("trail_masking"))
    if not topts["enabled"]:
        return
    for g in groups:
        mapping, report = trails.mask_frames(g["files"], paths.trails_dir, topts)
        g["source_files"] = list(g["files"])
        g["files"] = [mapping[f] for f in g["files"]]
        if g.get("weights"):   # the weights CSV is looked up by the file stacked
            g["weights"] = {mapping.get(f, f): w for f, w in g["weights"].items()}
        g["trails"] = report.get("masked", {})
        if g["trails"]:
            logger.info("%s: trails masked in %d of %d frames", g["name"], len(g["trails"]), len(g["files"]))


def _prune_superseded(config: Mapping[str, Any], paths: TargetPaths) -> None:
    """After a stack: remove all but the newest N earlier stacks, when the target (or
    stacking.keep_superseded) says to keep N -- for an ongoing project, re-stacked after
    every session. To the Recycle Bin unless stacking.remove_superseded_permanently."""
    from skystack import datasets

    keep = datasets.keep_setting(config, load_state(paths))
    if keep is None:
        return
    try:
        done = datasets.remove(paths, keep=keep, by="after stack", permanent=bool(
            (config.get("stacking", {}) or {}).get("remove_superseded_permanently", False)))
    except Exception as e:   # never fail a stack over its clean-up
        logger.warning("Could not remove earlier stacks: %s", e)
        return
    if done["removed"]:
        logger.info("Removed %d earlier stack(s) (%d files, %.1f GB), keeping the newest %d",
                    len(done["datasets"]), done["removed"], done["bytes"] / 1e9, keep)


# ---------------------------------------------------------------------------
# Stage 8b: post-processing of the integrated masters (BlurXTerminator, ...)
# ---------------------------------------------------------------------------

def stacked_masters(paths: TargetPaths) -> List[Path]:
    """Current masterLights (superseded ones live in a subfolder and are left out),
    including any WBPP wrote to WORK/master/ and that haven't been adopted yet."""
    found: Dict[str, Path] = {}
    for d in dict.fromkeys((paths.master_dir, paths.wbpp_master_dir)):
        for p in sorted(d.glob("masterLight*")):
            if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES:
                found.setdefault(p.name, p)
    return sorted(found.values(), key=lambda p: p.name)


def stage_postprocess(
    config: Mapping[str, Any],
    target: str,
    steps: Optional[List[str]] = None,
    masters: Optional[List[str]] = None,
    backend=None,
) -> List[Dict[str, Any]]:
    """Apply post-processing presets (skystack/postprocess.py) in order to the
    target's masterLights, writing new files to REGISTERED/<target>/processed/.

    masters: file names (or stems) in master/ to process; default all current ones.
    """
    from skystack.backends import select_backend
    from skystack.postprocess import output_name, resolve_steps

    paths = TargetPaths.from_config(config, target)
    resolved = resolve_steps(config, steps)
    available = stacked_masters(paths)
    if masters:
        wanted = set(masters)
        chosen = [m for m in available if m.name in wanted or m.stem in wanted]
        missing = wanted - {m.name for m in chosen} - {m.stem for m in chosen}
        if missing:
            raise FileNotFoundError(f"Not in {paths.master_dir}: {sorted(missing)}")
    else:
        chosen = available
    if not chosen:
        raise RuntimeError(f"No masterLight files in {paths.master_dir} -- run the 'stack' stage first.")

    items = [{"input": m, "output": paths.processed_dir / output_name(m.stem, resolved)} for m in chosen]
    logger.info("Post-processing %d masters with: %s", len(items), " -> ".join(s["name"] for s in resolved))
    backend = backend or select_backend(config)
    backend.start()
    try:
        results = backend.postprocess(items, resolved)
    finally:
        backend.stop()

    for r in results:
        logger.info("  %-50s %s", Path(r["input"]).name, r.get("status") if r.get("status") == "ok"
                    else f"{r.get('status')}: {r.get('error')}")
    _record(paths, "postprocess", {"steps": [s["name"] for s in resolved], "results": results})
    return results


def is_postprocess_after_stack(config: Mapping[str, Any]) -> bool:
    return bool((config.get("postprocess", {}) or {}).get("after_stack", False))


def postprocess_default_steps(config: Mapping[str, Any]) -> List[str]:
    from skystack.postprocess import default_steps

    return default_steps(config)


def default_triage_mode(config: Mapping[str, Any], target: Optional[str] = None) -> str:
    """web (review in a browser, then carry on) | local (review here) | send (to reviewers) |
    build (page only) | auto (the suggested cuts, no review: client targets' default,
    auto_triage.client_targets)."""
    if target:
        from skystack import auto_triage

        if auto_triage.is_default_for(config, target):
            return "auto"
    return str((config.get("remote_triage", {}) or {}).get("mode", "web")).lower()


def is_export_after_stack(config: Mapping[str, Any], target: str) -> bool:
    """Export the client zip after stacking: only for client targets (under Client Data/),
    unless client_export.after_stack is on, which exports every target."""
    return bool((config.get("client_export", {}) or {}).get("after_stack", False)) or is_client_target(config, target)


# ---------------------------------------------------------------------------
# Stage 9: client export
# ---------------------------------------------------------------------------

def processed_masters(paths: TargetPaths) -> List[Path]:
    """Post-processed (e.g. BlurXTerminator-corrected) masters in processed/."""
    return sorted(p for p in paths.processed_dir.glob("*")
                  if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES)


def is_client_target(config: Mapping[str, Any], target: str) -> bool:
    """Under Client Data/ (or, in the older layout, listed in client_export.client_targets)."""
    from skystack import layout

    return layout.is_client(config, target)


def export_contents(
    config: Mapping[str, Any],
    paths: TargetPaths,
    include_raw_lights: Optional[str] = None,
    include_calibration_masters: Optional[bool] = None,
    sessions: Optional[List[str]] = None,
    include_calibrated_lights: Optional[str] = None,
    only_solved: Optional[bool] = None,
    kept_frames: Optional[List[Path]] = None,
    include_calibration_frames: Optional[bool] = None,
    include_rejected: Optional[bool] = None,
    separate_rejected: Optional[bool] = None,
) -> Dict[str, Any]:
    """The frames that go with the masters, for the client zip and the Dropbox copy.
    kept_frames: the frames that count as kept (default: BLINKED/ now; for a superseded
    dataset, the frames its masters were stacked from).

    Raw and calibrated LIGHTs are each none | kept (passed triage) | all. With
    only_solved (default client_export.only_plate_solved, on), frames ASTAP failed to
    plate solve -- usually badly tracked or clouded -- are left out, raw ones too;
    frames never solved (e.g. registered against a chosen frame) stay in. The
    calibration masters are the flats/darks that calibrated the included frames,
    or, when no frames are included, the kept frames (those that were stacked).
    include_calibration_frames (default client_export.include_calibration_frames):
    also the raw flats/darks those masters were stacked from, as {master: frames};
    that works with or without the masters themselves.

    include_rejected (default client_export.include_rejected): with "kept", also the
    frames rejected in triage ("all" has them anyway); they're kept even if they
    couldn't be plate solved, as that's often why they were rejected. With
    separate_rejected (default client_export.separate_rejected, off) the rejected
    frames come back apart, as rejected_raw_lights / rejected_calibrated_lights (the
    export puts them under rejected/), whether they came in by include_rejected or "all"."""
    from skystack.client_export import (
        calibration_masters_for, select_calibrated_lights, select_raw_lights,
    )

    cfg = dict(config.get("client_export", {}) or {})
    raw_mode = include_raw_lights or cfg.get("include_raw_lights", "none")
    calibrated_mode = include_calibrated_lights or cfg.get("include_calibrated_lights", "none")
    with_cal = bool(cfg.get("include_calibration_masters", False) if include_calibration_masters is None
                    else include_calibration_masters)
    with_cal_frames = bool(cfg.get("include_calibration_frames", False) if include_calibration_frames is None
                           else include_calibration_frames)

    with_rejected = bool(cfg.get("include_rejected", False) if include_rejected is None else include_rejected)
    separate = bool(cfg.get("separate_rejected", False) if separate_rejected is None else separate_rejected)

    only_solved = bool(cfg.get("only_plate_solved", True) if only_solved is None else only_solved)
    kept = _images_under(paths.blinked_dir, ()) if kept_frames is None else list(kept_frames)
    rejected: List[Path] = []
    if (with_rejected or separate) and (raw_mode != "none" or calibrated_mode != "none"):
        kept_keys = {frame_key(p) for p in kept}
        rejected = [p for p in _images_under(paths.rejected_dir, ()) if frame_key(p) not in kept_keys]
    rejected_keys = {frame_key(p) for p in rejected}
    raw_for_key: Dict[str, Path] = {}
    if raw_mode != "none":
        try:
            with _open_db() as db:
                raw_for_key = {k: Path(r["raw_path"]) for k, r in db.frame_index(paths.target).items()}
        except Exception as e:
            logger.warning("Frame index unavailable (%s); matching raw lights by file name", e)
    raws = select_raw_lights(raw_mode, paths.light_dir, kept, sessions, raw_for_key=raw_for_key)
    all_calibrated = (calibrated_frames(paths, sessions)
                      if (calibrated_mode != "none" or with_cal or with_cal_frames) else [])
    calibrated = select_calibrated_lights(calibrated_mode, all_calibrated, kept)
    if with_rejected and rejected:
        if raw_mode == "kept":
            raws = sorted(set(raws) | set(select_raw_lights("kept", paths.light_dir, rejected, sessions,
                                                            raw_for_key=raw_for_key)))
        if calibrated_mode == "kept":
            calibrated = sorted(set(calibrated) | set(select_calibrated_lights("kept", all_calibrated, rejected)))
    if (raw_mode == "kept" or calibrated_mode == "kept") and not kept:
        logger.warning("No frames kept in triage yet, so no 'kept' frames to include.")
    key_of_raw = {str(Path(r).resolve()).lower(): k for k, r in raw_for_key.items()}
    rejected_names = {raw_stem(p) for p in rejected}

    def raw_rejected(raw: Path) -> bool:
        k = key_of_raw.get(str(Path(raw).resolve()).lower())
        return k in rejected_keys if k is not None else Path(raw).stem in rejected_names

    unsolved: set = set()
    if only_solved and (raws or calibrated):
        unsolved = unsolved_frame_keys(paths)
        # raws not in the frame index: by name, where only one calibrated frame has that raw name
        from collections import Counter
        names = Counter(raw_stem(f) for f in calibrated_frames(paths))
        unsolved_names = {raw_stem(Path(k + "_c.x")) for k in unsolved if names[raw_stem(Path(k + "_c.x"))] == 1}

        def bad(raw: Path) -> bool:
            k = key_of_raw.get(str(Path(raw).resolve()).lower())
            return k in unsolved if k is not None else Path(raw).stem in unsolved_names

        n_raw, n_cal = len(raws), len(calibrated)
        # rejected frames asked for are kept regardless: not solving is often why they were rejected
        raws = [r for r in raws if not bad(r) or (with_rejected and raw_rejected(r))]
        calibrated = [c for c in calibrated if frame_key(c) not in unsolved
                      or (with_rejected and frame_key(c) in rejected_keys)]
        if n_raw - len(raws) or n_cal - len(calibrated):
            logger.info("Leaving out frames that couldn't be plate solved: %d raw, %d calibrated",
                        n_raw - len(raws), n_cal - len(calibrated))

    cal: set = set()
    if with_cal or with_cal_frames:
        # the calibrated copies carry the same FILTER/EXPTIME/date as the raws
        sources = raws + calibrated or select_calibrated_lights("kept", all_calibrated, kept) or all_calibrated
        cal = calibration_masters_for(sources, paths.calibrated_dir / "calibration_log.json")
        if not cal:
            logger.warning("No calibration masters found for the frames (calibration_log.json has none).")
    rejected_raws: List[Path] = []
    rejected_calibrated: List[Path] = []
    if separate and rejected_keys:
        rejected_raws = [r for r in raws if raw_rejected(r)]
        rejected_calibrated = [c for c in calibrated if frame_key(c) in rejected_keys]
        raws = [r for r in raws if not raw_rejected(r)]
        calibrated = [c for c in calibrated if frame_key(c) not in rejected_keys]
    n_rejected = (len(rejected_raws) + len(rejected_calibrated) if separate
                  else sum(map(raw_rejected, raws)) + sum(frame_key(c) in rejected_keys for c in calibrated))
    cal_frames: Dict[Path, List[Path]] = {}
    if with_cal_frames and cal:
        from skystack.calibration_sources import raw_frames_for
        cal_frames = raw_frames_for(cal, config)
        logger.info("Raw calibration frames: %d for %d of %d masters", sum(map(len, cal_frames.values())),
                    len(cal_frames), len(cal))
    return {"raw_lights": raws, "raw_mode": raw_mode, "calibrated_lights": calibrated,
            "calibrated_mode": calibrated_mode, "calibration_masters": sorted(cal) if with_cal else [],
            "calibration_frames": cal_frames,
            "rejected_raw_lights": rejected_raws, "rejected_calibrated_lights": rejected_calibrated,
            "include_rejected": with_rejected, "separate_rejected": separate, "n_rejected": n_rejected,
            "with_calibration_masters": with_cal, "with_calibration_frames": with_cal_frames,
            "only_solved": only_solved, "n_unsolved": len(unsolved)}


DEFAULT_WARN_SIZE_GB = 10


def warn_size_bytes(config: Mapping[str, Any]) -> float:
    """Exports/copies larger than client_export.warn_size_gb (10) ask first."""
    gb = (config.get("client_export", {}) or {}).get("warn_size_gb", DEFAULT_WARN_SIZE_GB)
    return float("inf") if gb in (None, 0, False) else float(gb) * 1e9


def export_size(
    config: Mapping[str, Any],
    target: str,
    include_raw_lights: Optional[str] = None,
    include_calibration_masters: Optional[bool] = None,
    sessions: Optional[List[str]] = None,
    include_processed: Optional[bool] = None,
    include_calibrated_lights: Optional[str] = None,
    include_color: Optional[bool] = None,
    only_solved: Optional[bool] = None,
    dataset: Optional[str] = None,
    include_calibration_frames: Optional[bool] = None,
    share: bool = False,
    include_rejected: Optional[bool] = None,
    separate_rejected: Optional[bool] = None,
) -> Dict[str, Any]:
    """What an export (share=False: the client zip, as stage_export) or the Dropbox copy
    (share=True: XISF masters, as share_masters) would hold, before compression:
    {"bytes": total, "parts": {what: bytes}, "files": n}."""
    from skystack.color import color_files

    paths = TargetPaths.from_config(config, target)
    cfg = dict(config.get("client_export", {}) or {})
    kept = None
    if dataset:
        from skystack import datasets
        d = datasets.find(paths, dataset)
        masters = [Path(m["path"]) for m in d["masters"]]
        processed = d["processed"] if (cfg.get("include_processed", True) if include_processed is None
                                       else include_processed) else []
        colour: List[Path] = []
        kept = d["frames"]
    else:
        default_processed = False if share else cfg.get("include_processed", True)
        default_color = False if share else cfg.get("include_color", True)
        masters = stacked_masters(paths)
        processed = processed_masters(paths) if (default_processed if include_processed is None
                                                 else include_processed) else []
        colour = color_files(paths) if (default_color if include_color is None else include_color) else []
    if share:
        masters = [m for m in masters if m.suffix.lower() == ".xisf"]
        processed = [p for p in processed if p.suffix.lower() == ".xisf"]
        include_raw_lights = include_raw_lights or "none"
        include_calibrated_lights = include_calibrated_lights or "none"
        include_calibration_masters = bool(include_calibration_masters)
        include_calibration_frames = bool(include_calibration_frames)
        include_rejected = bool(include_rejected)
    extra = export_contents(config, paths, include_raw_lights, include_calibration_masters, sessions,
                            include_calibrated_lights, only_solved=only_solved, kept_frames=kept,
                            include_calibration_frames=include_calibration_frames,
                            include_rejected=include_rejected, separate_rejected=separate_rejected)

    def size(files) -> int:
        total = 0
        for f in files:
            try:
                total += Path(f).stat().st_size
            except OSError:
                pass
        return total

    groups = {"masters": list(masters) + list(processed), "colour images": colour,
              "raw lights": extra["raw_lights"], "calibrated lights": extra["calibrated_lights"],
              "rejected frames": extra["rejected_raw_lights"] + extra["rejected_calibrated_lights"],
              "master flats/darks": extra["calibration_masters"],
              "raw flats/darks": [f for fs in extra["calibration_frames"].values() for f in fs]}
    parts = {k: size(v) for k, v in groups.items() if v}
    return {"bytes": sum(parts.values()), "parts": parts, "files": sum(len(v) for v in groups.values())}


def size_text(info: Mapping[str, Any]) -> str:
    """'23.4 GB in 412 files (raw flats/darks 19.6 GB, masters 3.1 GB, ...)'"""
    parts = sorted(info["parts"].items(), key=lambda kv: -kv[1])
    return (f"{info['bytes'] / 1e9:.1f} GB in {info['files']} files ("
            + ", ".join(f"{k} {v / 1e9:.1f} GB" for k, v in parts) + ")")


def unsolved_frame_keys(paths: TargetPaths) -> set:
    """Frames ASTAP tried and failed to plate solve: their .ini sidecar says PLTSOLVD=F."""
    from skystack.platesolve import ini_path_for, parse_astap_ini

    out = set()
    for f in calibrated_frames(paths):
        ini = ini_path_for(f)
        if not ini.exists():
            continue   # never solved: not a sign of a bad frame
        try:
            values = parse_astap_ini(ini.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        if values.get("PLTSOLVD", "F").upper() != "T":
            out.add(frame_key(f))
    return out


def stage_export(
    config: Mapping[str, Any],
    target: str,
    include_raw_lights: Optional[str] = None,
    include_calibration_masters: Optional[bool] = None,
    sessions: Optional[List[str]] = None,
    include_processed: Optional[bool] = None,
    include_calibrated_lights: Optional[str] = None,
    include_color: Optional[bool] = None,
    preview: Optional[str] = None,
    only_solved: Optional[bool] = None,
    dataset: Optional[str] = None,
    include_calibration_frames: Optional[bool] = None,
    include_rejected: Optional[bool] = None,
    separate_rejected: Optional[bool] = None,
    code: Optional[str] = None,
) -> Path:
    """The client zip in <output_dir>/<target>/, and next to it, unzipped, a colour
    image to use as the thumbnail (<zip name>_preview.jpg; preview: auto | none | a name)
    and night_summary.json, for deliver-to-site on a machine without the frames (code: the
    session's, if it isn't in the target's name).

    dataset: the id of a superseded set of masters (skystack/datasets.py) to export
    instead of the current ones, with the frames they were stacked from as the "kept"
    frames. Colour images and post-processed masters belong to the current masters, so
    they're left out (a redo's set keeps its own corrected masters); no thumbnail."""
    from skystack import site_delivery
    from skystack.client_export import export_client_zip
    from skystack.color import color_files

    if code:
        site_delivery.session_code(target, code)   # a wrong one: said before the long part
    paths = TargetPaths.from_config(config, target)
    cfg = dict(config.get("client_export", {}) or {})
    for s in dark_status(config, target)["stacks"]:
        logger.warning("Exporting %s: %d of its %s frames had no master dark; its master isn't fully calibrated",
                       s["name"], s["no_dark"], s["frames"] or "?")
    if dataset:
        return _export_dataset(config, paths, target, dataset, include_raw_lights, include_calibration_masters,
                               sessions, include_processed, include_calibrated_lights, only_solved,
                               include_calibration_frames, include_rejected, separate_rejected)

    masters = stacked_masters(paths)
    if include_processed is None:
        include_processed = bool(cfg.get("include_processed", True))
    processed = processed_masters(paths) if include_processed else []
    if include_processed and not processed:
        logger.warning("No post-processed masters in %s to include.", paths.processed_dir)
    if not masters:
        raise RuntimeError(f"No masterLight files in {paths.master_dir} -- run the 'stack' stage first.")
    if include_color is None:
        include_color = bool(cfg.get("include_color", True))
    colour = color_files(paths) if include_color else []
    if include_color and not colour:
        logger.warning("No colour images in %s to include.", paths.processed_dir / "color")

    summary_path = paths.summary_file
    integration = json.loads(summary_path.read_text()) if summary_path.exists() else None

    extra = export_contents(config, paths, include_raw_lights, include_calibration_masters, sessions,
                            include_calibrated_lights, only_solved=only_solved,
                            include_calibration_frames=include_calibration_frames,
                            include_rejected=include_rejected, separate_rejected=separate_rejected)
    out_dir = Path(cfg.get("output_dir") or config.get("shared_dir"))
    made = max(datetime.fromtimestamp(m.stat().st_mtime) for m in masters)
    stack_id = f"{made:%Y%m%d%H%M%S}"
    folder = _recent_folder(out_dir / target, f"{made:%Y%m%d}", stack_id, load_state(paths).get("export"))
    out_zip = folder / f"{target}_{made:%Y%m%d}.zip"
    manifest: List[List[str]] = []
    export_client_zip(
        target, masters, out_zip, integration=integration, processed=processed,
        raw_lights=extra["raw_lights"], raw_root=paths.light_dir,
        calibration_masters=extra["calibration_masters"],
        calibrated_lights=extra["calibrated_lights"], calibrated_root=paths.calibrated_dir,
        color_images=colour, calibration_frames=extra["calibration_frames"],
        rejected_raw_lights=extra["rejected_raw_lights"],
        rejected_calibrated_lights=extra["rejected_calibrated_lights"],
        master_format=cfg.get("master_format", "fits"), compress=bool(cfg.get("compress", True)),
        manifest=manifest,
    )
    _log_export(config, target, out_zip, extra, sessions, include_processed, include_color,
                preview or cfg.get("preview", "auto"), masters + processed, manifest, stack_id=stack_id)
    thumb = _write_preview(paths, target, out_zip, preview or cfg.get("preview", "auto"), masters=masters)
    _record(paths, "export", {"zip": str(out_zip), "stack_id": stack_id, "raw_lights": extra["raw_mode"],
                              "n_raw": len(extra["raw_lights"]),
                              "calibrated_lights": extra["calibrated_mode"],
                              "n_calibrated": len(extra["calibrated_lights"]),
                              "only_solved": extra["only_solved"], "n_unsolved": extra["n_unsolved"],
                              "n_processed": len(processed), "n_color": len(colour),
                              "n_calibration_masters": len(extra["calibration_masters"]),
                              "n_calibration_frames": sum(map(len, extra["calibration_frames"].values())),
                              "n_rejected": extra["n_rejected"], "separate_rejected": extra["separate_rejected"],
                              "preview": str(thumb) if thumb else None})
    site_delivery.write_shared_summary(paths, out_zip, code, thumb)
    return out_zip


def _log_export(config, target: str, out_zip: Path, extra: Mapping[str, Any], sessions, include_processed,
                include_color, preview, masters, manifest, dataset=None, stack_id=None) -> None:
    """The export log (skystack/export_log.py): the settings as resolved, so the same export
    can be made again even if config.yaml's defaults change."""
    from skystack import export_log, jobs

    cfg = dict(config.get("client_export", {}) or {})
    settings = {"include_raw_lights": extra["raw_mode"], "include_calibrated_lights": extra["calibrated_mode"],
                "include_calibration_masters": bool(extra["with_calibration_masters"]),
                "include_calibration_frames": bool(extra["with_calibration_frames"]),
                "include_rejected": bool(extra["include_rejected"]),
                "separate_rejected": bool(extra["separate_rejected"]), "only_solved": bool(extra["only_solved"]),
                "include_processed": bool(include_processed), "include_color": bool(include_color),
                "preview": preview, "sessions": list(sessions or []) or None,
                "master_format": cfg.get("master_format", "fits")}
    command = jobs.pipeline_argv(
        "export", target, settings["sessions"] or (), raw_lights=settings["include_raw_lights"],
        calibrated_lights=settings["include_calibrated_lights"],
        with_calibration=settings["include_calibration_masters"],
        calibration_frames=settings["include_calibration_frames"], rejected=settings["include_rejected"],
        separate_rejected=settings["separate_rejected"], only_solved=settings["only_solved"],
        processed=settings["include_processed"], color_images=settings["include_color"],
        preview=preview, dataset=(dataset or {}).get("id"))
    counts = {"raw_lights": len(extra["raw_lights"]), "calibrated_lights": len(extra["calibrated_lights"]),
              "rejected": extra["n_rejected"], "calibration_masters": len(extra["calibration_masters"]),
              "calibration_frames": sum(map(len, extra["calibration_frames"].values())),
              "files": len(manifest)}
    export_log.record(config, target, out_zip, settings, ["python", "run_routine.py"] + command,
                      masters, manifest, counts, dataset=dataset, stack_id=stack_id)


def _export_dataset(config, paths: TargetPaths, target: str, dataset_id: str, include_raw_lights,
                    include_calibration_masters, sessions, include_processed, include_calibrated_lights,
                    only_solved, include_calibration_frames=None, include_rejected=None,
                    separate_rejected=None) -> Path:
    """stage_export for a superseded dataset: <stack date>_superseded/<target>_<stack
    date>_dataset-<id>.zip, with a thumbnail: a colour image made from these masters
    if there still is one, else an auto-stretched master."""
    from skystack.color import color_images
    from skystack import datasets
    from skystack.client_export import export_client_zip

    cfg = dict(config.get("client_export", {}) or {})
    d = datasets.find(paths, dataset_id)
    logger.info("Exporting an earlier dataset: %s", datasets.label(d))
    masters = [m["path"] for m in d["masters"]]
    names = {m["path"]: m["name"] for m in d["masters"]}
    processed = d["processed"] if (cfg.get("include_processed", True) if include_processed is None
                                   else include_processed) else []
    if not d["frames"]:
        logger.warning("No stack log for these masters, so no 'kept' frames to include with them.")
    extra = export_contents(config, paths, include_raw_lights, include_calibration_masters, sessions,
                            include_calibrated_lights, only_solved=only_solved, kept_frames=d["frames"],
                            include_calibration_frames=include_calibration_frames,
                            include_rejected=include_rejected, separate_rejected=separate_rejected)
    out_dir = Path(cfg.get("output_dir") or config.get("shared_dir"))
    zip_name = f"{target}_{d['made_to']:%Y%m%d}_dataset-{d['id']}.zip"
    out_zip = _superseded_folder(out_dir / target, f"{d['made_to']:%Y%m%d}", zip_name) / zip_name
    manifest: List[List[str]] = []
    export_client_zip(
        target, masters, out_zip, integration=d["integration"] or None, processed=processed,
        raw_lights=extra["raw_lights"], raw_root=paths.light_dir,
        calibration_masters=extra["calibration_masters"],
        calibrated_lights=extra["calibrated_lights"], calibrated_root=paths.calibrated_dir,
        master_format=cfg.get("master_format", "fits"), compress=bool(cfg.get("compress", True)),
        master_names=names, calibration_frames=extra["calibration_frames"],
        rejected_raw_lights=extra["rejected_raw_lights"],
        rejected_calibrated_lights=extra["rejected_calibrated_lights"],
        manifest=manifest,
    )
    _log_export(config, target, out_zip, extra, sessions, bool(processed), False, None,
                list(masters) + list(processed), manifest, dataset={"id": d["id"], "label": datasets.label(d)})
    # kept apart from "export": add-processed and the last-export line are about the current masters
    # colour images made while these masters were current
    colour = [j for j in color_images(paths)
              if d["made_to"].timestamp() <= j.stat().st_mtime <= d["until"].timestamp()]
    thumb = _write_preview(paths, target, out_zip, cfg.get("preview", "auto"), images=colour, masters=masters)
    _record(paths, "export_dataset", {"zip": str(out_zip), "dataset": d["id"], "label": datasets.label(d),
                                      "preview": str(thumb) if thumb else None,
                                      "n_masters": len(masters), "n_raw": len(extra["raw_lights"]),
                                      "n_calibrated": len(extra["calibrated_lights"]),
                                      "n_processed": len(processed),
                                      "n_calibration_masters": len(extra["calibration_masters"]),
                                      "n_calibration_frames": sum(map(len, extra["calibration_frames"].values()))})
    return out_zip


def _free_folder(parent: Path, base: str) -> Path:
    """parent/base, or parent/base-2, -3, ... if that's taken."""
    out, n = parent / base, 1
    while out.exists():
        n += 1
        out = parent / f"{base}-{n}"
    return out


def _recent_folder(target_dir: Path, date: str, stack_id: str, last_export: Optional[Mapping]) -> Path:
    """<date>_recent/ for an export of the current masters. Any other *_recent folder
    (an export of masters since replaced) is renamed <its date>_superseded first; a
    re-export of the same masters reuses its folder."""
    import re

    want = target_dir / f"{date}_recent"
    same = bool(last_export) and last_export.get("stack_id") == stack_id \
        and Path(last_export.get("zip", "")).parent == want
    if target_dir.exists():
        for d in sorted(target_dir.iterdir()):
            if d.is_dir() and re.fullmatch(r"\d{8}_recent", d.name) and not (d == want and same):
                dest = _free_folder(target_dir, d.name[:8] + "_superseded")
                d.rename(dest)
                logger.info("Earlier export %s is now %s", d.name, dest.name)
    return want


def _superseded_folder(target_dir: Path, date: str, zip_name: str) -> Path:
    """<date>_superseded/ (or -2, -3, ... when that date has another one) for an
    earlier dataset; re-exporting the same dataset reuses its folder."""
    for d in sorted(target_dir.glob(f"{date}_superseded*")) if target_dir.exists() else []:
        if (d / zip_name).exists():
            return d
    return _free_folder(target_dir, f"{date}_superseded")


def _master_thumbnail(masters: Iterable[Path]) -> Optional[Path]:
    """An auto-stretched JPEG of one master (L first), for when there's no colour image."""
    from skystack.target_summary import make_previews, master_filter_exposure, preview_path, primary_masters

    primary = primary_masters(masters)
    if not primary:
        return None
    m = next((m for m in primary if master_filter_exposure(m)[0] == "L"), primary[0])
    make_previews([m])
    return preview_path(m) if preview_path(m).exists() else None


def _write_preview(paths: TargetPaths, target: str, out_zip: Path, choice: str,
                   images: Optional[List[Path]] = None, masters: Iterable[Path] = ()) -> Optional[Path]:
    """Copy the chosen colour JPEG next to the zip (with "auto" and no colour image, a
    stretched master); earlier previews in the zip's folder are removed."""
    from skystack.color import preview_image

    out_zip.parent.mkdir(parents=True, exist_ok=True)
    for old in out_zip.parent.glob("*_preview.jpg"):
        old.unlink(missing_ok=True)
    jpg = preview_image(paths, target, choice, images=images)
    if jpg is None and choice == "auto":
        jpg = _master_thumbnail(masters)
    if jpg is None:
        if choice != "none":
            logger.info("No colour image to put next to the zip as a thumbnail.")
        return None
    out = out_zip.with_name(f"{out_zip.stem}_preview.jpg")
    shutil.copy2(jpg, out)
    logger.info("Thumbnail: %s (from %s)", out, jpg.name)
    return out


def stage_add_processed(
    config: Mapping[str, Any],
    target: str,
    zip_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Add the post-processed masters to an existing client zip, without
    rebuilding it (default: the last export on record for the target).
    Files already in the zip under the same name are replaced."""
    from skystack.client_export import add_to_client_zip
    from skystack.site_delivery import refresh_shared_summary

    paths = TargetPaths.from_config(config, target)
    cfg = dict(config.get("client_export", {}) or {})
    state = load_state(paths)
    if zip_path is None:
        zip_path = (state.get("export") or {}).get("zip")
        if not zip_path:
            raise RuntimeError("No client export on record for this target -- run 'export' first, "
                               "or pass the zip explicitly.")
    zip_path = Path(zip_path)
    processed = processed_masters(paths)
    if not processed:
        raise RuntimeError(f"No post-processed masters in {paths.processed_dir} -- run 'postprocess' first.")

    added = add_to_client_zip(zip_path, target, processed, folder="processed",
                              master_format=cfg.get("master_format", "fits"),
                              compress=bool(cfg.get("compress", True)))
    refresh_shared_summary(zip_path)
    export = dict(state.get("export") or {})
    if Path(export.get("zip", "")) == zip_path:
        export["n_processed"] = len(processed)
        export["processed_added"] = datetime.now().isoformat(timespec="seconds")
        state["export"] = export
        save_state(paths, state)
    return {"zip": str(zip_path), "added": added}
