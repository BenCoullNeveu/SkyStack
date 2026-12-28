"""Darks for flats ("dark flats"): a master dark subtracted from each flat before the flats
are integrated, so the master flat holds only the light (its bias/offset and dark signal
would otherwise stay in, and dividing by it under-corrects vignetting and dust).

There is no separate dark-flat folder: a short master dark in MASTERS/DARK/ (exposure up to
flat_dark_max_exptime) with the flats' exposure (within 2%), gain and offset is their dark
flat. stack_darks.py runs before stack_flats.py, so darks taken with the flats are there.

    flats_use_darks     (config.yaml) auto: subtract one when there is one (warn when not) |
                        required: flats without one wait, unstacked | off (true/false also work)
    target.json         flats_use_darks: yes | no, the target's own (e.g. a client asked for
                        flats without dark flats); default: the global setting

The master flats in MASTERS/FLAT/ are shared by every target and made as the global
setting says (a master flat made with a dark names it in its DARKFLAT header keyword). A
target that wants the other kind gets a variant made from the same raw flats when it's
calibrated: MASTERS/FLAT/WITH_DARK/<name> or MASTERS/FLAT/NO_DARK/<name> (made once, then
reused; they're not in the master index, so other targets never pick them). A variant with
a dark is also made for a master flat stacked before its darks arrived.
"""
from __future__ import annotations

import logging
import shutil
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

logger = logging.getLogger(__name__)

MODES = ("auto", "required", "off")
TARGET_CHOICES = ("default", "yes", "no")
KEYWORD = "DARKFLAT"                 # master flat header: the master dark subtracted from its flats
SUBTRACTED_DIR = "_DARK_SUBTRACTED"  # <flats folder>/_DARK_SUBTRACTED/: a batch's flats, briefly
VARIANT_DIRS = {True: "WITH_DARK", False: "NO_DARK"}
MAX_EXPTIME = 30.0


class FlatVariantError(RuntimeError):
    """The master flat of the kind a target wants can't be made."""


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def global_mode(config: Mapping[str, Any]) -> str:
    v = config.get("flats_use_darks", "auto")
    if isinstance(v, bool) or v is None:
        return "auto" if v else "off"
    v = str(v).strip().lower()
    v = {"true": "auto", "yes": "auto", "on": "auto", "false": "off", "no": "off"}.get(v, v)
    if v not in MODES:
        raise ValueError(f"flats_use_darks must be one of {', '.join(MODES)} (or true/false), not {v!r}")
    return v


def target_choice(state: Optional[Mapping[str, Any]]) -> str:
    v = str((state or {}).get("flats_use_darks", "default")).strip().lower()
    return v if v in TARGET_CHOICES else "default"


def mode(config: Mapping[str, Any], state: Optional[Mapping[str, Any]] = None) -> str:
    """auto | required | off for this target (its own choice, else the global one)."""
    g = global_mode(config)
    choice = target_choice(state)
    if choice == "no":
        return "off"
    if choice == "yes":
        return g if g != "off" else "auto"
    return g


def max_exptime(config: Mapping[str, Any]) -> float:
    return float(config.get("flat_dark_max_exptime", MAX_EXPTIME))


# ---------------------------------------------------------------------------
# Finding the dark for a set of flats
# ---------------------------------------------------------------------------

def _close(a, b, rel=0.02, abs_=0.01) -> bool:
    try:
        return abs(float(a) - float(b)) <= max(abs_, rel * abs(float(b)))
    except (TypeError, ValueError):
        return False


def _missing(v) -> bool:
    return v is None or (isinstance(v, float) and v != v)


def dark_index(config: Mapping[str, Any], db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """The short master darks (rows: path, gain, offset, exptime, temp, date), from
    skystack.db's master index (synced first: only new masters' headers are read)."""
    folder = config.get("dark_master_output")
    if not folder or not Path(folder).is_dir():
        return []
    folder, limit = Path(folder), max_exptime(config)
    try:
        from skystack_db import SkyStackDatabase
        from skystack.pipeline import SKYSTACK_DIR

        with SkyStackDatabase(Path(db_path or SKYSTACK_DIR / "skystack.db")) as db:
            db.sync_master_calibrations(folder, "DARK")
            rows = db.master_calibrations_frame("DARK", folder).to_dict("records")
    except Exception as e:   # no database: read the headers
        logger.debug("Master index unavailable (%s); reading the master darks' headers", e)
        from astro_utils.fits_helpers import list_master_files, master_index_row
        rows = []
        for p in list_master_files(folder):
            try:
                rows.append(master_index_row(p, "DARK"))
            except RuntimeError:
                continue
    out = []
    for r in rows:
        if str(r.get("fmt") or Path(r["path"]).suffix.lstrip(".")).lower() != "xisf":
            continue
        e = r.get("exptime")
        if _missing(e) or float(e) > limit:
            continue
        out.append(r)
    return out


def _night(d) -> Optional[date]:
    if d is None:
        return None
    try:
        if d != d:   # NaT
            return None
    except (TypeError, ValueError):
        pass
    if hasattr(d, "to_pydatetime"):
        d = d.to_pydatetime()
    if isinstance(d, datetime):
        return d.date()
    if isinstance(d, date):
        return d
    try:
        return datetime.fromisoformat(str(d)[:10]).date()
    except ValueError:
        return None


def find_dark(config: Mapping[str, Any], info: Mapping[str, Any], night, index=None,
              search_days=None) -> Optional[Path]:
    """The master dark to subtract from flats with this header info (gain, offset,
    exposure, set temp) taken on this night, or None: the same gain and offset, exposure
    within 2%, within flat_dark_search_days (30); the same set temperature first, then
    the closest date."""
    keys = {k: config.get(f"header_{k}_key", d) for k, d in
            (("gain", "GAIN"), ("offset", "OFFSET"), ("exptime", "EXPTIME"), ("temperature", "SET-TEMP"))}
    gain, offset = info.get(keys["gain"]), info.get(keys["offset"])
    exptime, temp = info.get(keys["exptime"]), info.get(keys["temperature"])
    if _missing(gain) or _missing(offset) or _missing(exptime):
        return None
    if search_days is None:
        search_days = config.get("flat_dark_search_days", 30)
    night = _night(night)
    best = None
    for r in (dark_index(config) if index is None else index):
        try:
            if int(r["gain"]) != int(gain) or int(r["offset"]) != int(offset):
                continue
        except (TypeError, ValueError):
            continue
        if not _close(r.get("exptime"), exptime):
            continue
        d = _night(r.get("date"))
        days = abs((d - night).days) if d and night else None
        if search_days is not None and (days is None or days > search_days):
            continue
        rt = r.get("temp")
        same_temp = _missing(temp) or _missing(rt) or _close(rt, temp, 0, 0.5)
        rank = (not same_temp, days if days is not None else 10 ** 6, Path(r["path"]).name)
        if best is None or rank < best[0]:
            best = (rank, Path(r["path"]))
    return best[1] if best else None


# ---------------------------------------------------------------------------
# Subtracting it
# ---------------------------------------------------------------------------

def subtract(frames, dark: Path, night, instance=None) -> List[Path]:
    """Calibrate the flats with the master dark only (no scaling, no flat) into
    <their folder>/_DARK_SUBTRACTED/; returns the outputs in the frames' order. The caller
    removes the folder (cleanup()) once they're integrated."""
    from astro_utils.pixinsight_cli import calibrate_with_pixinsight

    out_dir = work_dir(frames)
    shutil.rmtree(out_dir, ignore_errors=True)
    calibrate_with_pixinsight(frames, None, dark, out_dir, _night(night) or date.today(), instance=instance,
                              token="df", evaluate=False)
    made = {f.name.split("__df_c")[0]: f for f in out_dir.glob("*__df_c.xisf")}
    missing = [Path(f).name for f in frames if Path(f).stem not in made]
    if missing:
        raise RuntimeError(f"Subtracting {Path(dark).name} left out {len(missing)} flat(s): {', '.join(missing[:5])}")
    return [made[Path(f).stem] for f in frames]


def work_dir(frames) -> Path:
    return Path(list(frames)[0]).parent / SUBTRACTED_DIR


def cleanup(frames) -> None:
    shutil.rmtree(work_dir(frames), ignore_errors=True)


# ---------------------------------------------------------------------------
# Master flat variants for a target that wants the other kind
# ---------------------------------------------------------------------------

def dark_of(master_flat: Path) -> Optional[str]:
    """The master dark a master flat's flats had subtracted (its DARKFLAT keyword), or None."""
    from astro_utils.fits_helpers import read_header_info

    try:
        v = read_header_info(Path(master_flat)).get(KEYWORD)
    except Exception as e:
        logger.warning("Can't read %s: %s", Path(master_flat).name, e)
        return None
    v = str(v).strip() if v is not None else ""
    return v or None


def for_target(config: Mapping[str, Any], master_flat: Path, target_mode: str, instance=None,
               index=None) -> Path:
    """The master flat to calibrate a target's lights with, given its mode (auto |
    required | off): the library one when it's already the right kind, else its variant
    (made now from the same raw flats if it isn't there yet). auto without a matching
    dark: the library one. Raises FlatVariantError when the right kind can't be made."""
    master_flat = Path(master_flat)
    want = target_mode != "off"
    has = dark_of(master_flat) is not None
    if has == want:
        return master_flat
    out = master_flat.parent / VARIANT_DIRS[want] / master_flat.name
    if out.exists():
        return out

    from astro_utils.fits_helpers import master_night, read_image_header_info

    hdr = read_image_header_info(master_flat)
    night = master_night(master_flat, hdr)
    dark = None
    if want:
        dark = find_dark(config, hdr, night, index=index)
        if dark is None:
            if target_mode == "required":
                raise FlatVariantError(f"no master dark at the exposure, gain and offset of {master_flat.name} to "
                                       "subtract from its flats (flats_use_darks: required)")
            return master_flat   # auto: none to subtract
    from skystack.calibration_sources import raw_frames, write_sources

    frames = [Path(f) for f in raw_frames(master_flat, dict(config)) if Path(f).exists()]
    from astro_utils.pixinsight_cli import MIN_INTEGRATION_FRAMES, stack_with_pixinsight

    if len(frames) < MIN_INTEGRATION_FRAMES:
        raise FlatVariantError(f"{master_flat.name} would be needed {'with' if want else 'without'} a dark, but "
                               f"only {len(frames)} of its raw flats are still there")
    out.parent.mkdir(parents=True, exist_ok=True)
    logger.info("Making %s %s a dark (for this target) from its %d raw flats%s", out.relative_to(master_flat.parent),
                "with" if want else "without", len(frames), f", subtracting {dark.name}" if dark else "")
    inputs = subtract(frames, dark, night, instance=instance) if dark else frames
    try:
        stack_with_pixinsight(inputs, out, instance=instance)
    finally:
        if dark:
            cleanup(frames)
    if not out.exists():
        raise FlatVariantError(f"PixInsight made no {out.name}")
    from astro_utils.fits_helpers import read_header_info, write_header_info

    keep = {k: v for k, v in read_header_info(master_flat).items()
            if k in {config.get(f"header_{n}_key", d) for n, d in
                     (("filter", "FILTER"), ("rotation", "ROTATANG"), ("gain", "GAIN"), ("offset", "OFFSET"),
                      ("exptime", "EXPTIME"), ("temperature", "SET-TEMP"), ("img_type", "IMAGETYP"))}}
    keep.pop(KEYWORD, None)
    if dark:
        keep[KEYWORD] = dark.name
    write_header_info(out, keep)
    try:
        write_sources(out, frames, darkflat=dark)
    except Exception as e:
        logger.warning("Couldn't record the frames of %s: %s", out.name, e)
    return out
