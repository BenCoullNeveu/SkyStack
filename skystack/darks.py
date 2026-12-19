"""Master dark monitoring: how old each master dark is, and which ones need to be taken again.

Calibration matches a dark to a light on gain, offset, exposure and set temperature
(exactly), within calibration_search_months_dark of the light. This module answers
"which darks should I take?" for the settings the recent lights actually use:

- the master darks come from the master index in skystack.db (one row per master;
  the .fits/.xisf twins are merged), dated by the night in their file name, like
  calibration does, with the number of frames read from PixInsight's integration
  history in the FITS header;
- the lights' settings come from their N.I.N.A. file names
  (..._300.00s_-10.10C_gain100_off8_...), the night from the session folder -- no
  file is opened. The sensor temperature in the name is the actual one, so it is
  rounded to the nearest degree to get the set point.

A combination (temperature, gain, offset, exposure) needs new darks when recent
lights use it and its newest master is older than darks.max_age_months (4), or
there is none.
"""
from __future__ import annotations

import os
import re
import sqlite3
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

DAYS_PER_MONTH = 30.44
DEFAULTS = {"max_age_months": 4, "recent_lights_months": 6, "frames_per_master": 30}
_NAME = re.compile(r"_(?P<exp>\d+(?:\.\d+)?)s_(?P<temp>-?\d+(?:\.\d+)?)C_gain(?P<gain>\d+)_off(?P<off>\d+)", re.I)
_NIGHT_DIR = re.compile(r"^(\d{4}-\d{2}-\d{2})")
_N_IMAGES = re.compile(r"numberOfImages:\s*(\d+)")


def settings(config: Mapping[str, Any]) -> Dict[str, Any]:
    return {**DEFAULTS, **((config.get("darks") or {}) if config else {})}


def months_between(earlier: date, later: date) -> float:
    return (later - earlier).days / DAYS_PER_MONTH


def _num(v) -> Optional[float]:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def frames_in_master(path: Path) -> Optional[int]:
    """How many darks went into a master: PixInsight's ImageIntegration history
    ("numberOfImages: 20"), else NCOMBINE. The FITS twin carries the history when
    the XISF doesn't."""
    from astro_utils.fits_helpers import read_header_info

    candidates = [path.with_suffix(".fits"), path] if path.suffix.lower() != ".fits" else [path]
    for p in candidates:
        if not p.exists():
            continue
        try:
            hdr = read_header_info(p)
        except Exception:
            continue
        m = _N_IMAGES.search(str(hdr.get("HISTORY") or ""))
        if m:
            return int(m.group(1))
        n = _num(hdr.get("NCOMBINE"))
        if n:
            return int(n)
    return None


def master_darks(db_path: Path, today: Optional[date] = None, count_frames: bool = True) -> List[Dict[str, Any]]:
    """One row per master dark: name, exposure, temperature, gain, offset, taken (night),
    age in months, frames, formats and path (the XISF when there is one)."""
    from astro_utils.fits_helpers import master_night

    today = today or date.today()
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute("SELECT file_path, exposure_time, temperature, gain, offset, obs_date "
                            "FROM master_calibrations WHERE frame_type = 'DARK'").fetchall()
    by_stem: Dict[str, Dict[str, Any]] = {}
    for path, exp, temp, gain, offset, obs_date in rows:
        p = Path(path)
        e = by_stem.setdefault(p.stem, {"name": p.stem, "formats": set(), "path": p})
        e["formats"].add(p.suffix.lower().lstrip("."))
        if p.suffix.lower() == ".xisf":
            e["path"] = p
        night = master_night(p.name)
        if night is None and obs_date:
            try:
                night = date.fromisoformat(str(obs_date)[:10])
            except ValueError:
                night = None
        e.update(exposure=_num(exp), temperature=_num(temp), gain=None if gain is None else int(gain),
                 offset=None if offset is None else int(offset), taken=night)
    out = []
    for e in by_stem.values():
        e["formats"] = ", ".join(sorted(e["formats"]))
        e["age_months"] = round(months_between(e["taken"], today), 1) if e["taken"] else None
        e["frames"] = frames_in_master(e["path"]) if count_frames else None
        out.append(e)
    return sorted(out, key=lambda e: (e["temperature"] is None, e["temperature"] or 0, e["gain"] or 0,
                                      e["offset"] or 0, e["exposure"] or 0, e["taken"] or date.min))


def light_settings(light_dirs, since: Optional[date] = None) -> Dict[Tuple, Dict[str, Any]]:
    """{(temperature, gain, offset, exposure): {"lights", "last_night", "targets"}} for the
    raw lights, from their file names; only nights on or after `since`. light_dirs: the
    LIGHT/ base folder holding <target>/<session> (older layout), or a list of targets'
    own LIGHT folders (<target>/LIGHT/<session>)."""
    out: Dict[Tuple, Dict[str, Any]] = defaultdict(lambda: {"lights": 0, "last_night": None, "targets": set()})
    if isinstance(light_dirs, (str, Path)):
        walks = [(Path(light_dirs), None)]
    else:
        walks = [(Path(d), Path(d).parent.name if Path(d).name.upper() == "LIGHT" else Path(d).name)
                 for d in light_dirs]
    for base, target in walks:
        if base.exists():
            _scan_lights(base, target, since, out)
    return dict(out)


def _scan_lights(base: Path, target: Optional[str], since: Optional[date], out) -> None:
    for root, _dirs, files in os.walk(base):
        rel = Path(root).relative_to(base).parts
        night = next((date.fromisoformat(m.group(1)) for part in rel for m in [_NIGHT_DIR.match(part)] if m), None)
        if since and (night is None or night < since):
            continue
        for f in files:
            if not f.lower().endswith((".fits", ".fit", ".xisf")):
                continue
            m = _NAME.search(f)
            if not m:
                continue
            key = (float(round(float(m["temp"]))), int(m["gain"]), int(m["off"]), float(m["exp"]))
            e = out[key]
            e["lights"] += 1
            e["targets"].add(target or (rel[0] if rel else "?"))
            if night and (e["last_night"] is None or night > e["last_night"]):
                e["last_night"] = night


def _matches(master: Mapping[str, Any], temp, gain, offset, exposure) -> bool:
    """The calibration rule: gain, offset and exposure equal; temperature equal unless unknown."""
    return (master["gain"] == gain and master["offset"] == offset and master["exposure"] == exposure
            and (master["temperature"] is None or master["temperature"] == temp))


def darks_to_take(masters: List[Dict[str, Any]], lights: Mapping[Tuple, Dict[str, Any]],
                  config: Optional[Mapping[str, Any]] = None) -> List[Dict[str, Any]]:
    """The combinations recent lights use whose newest master dark is missing or older
    than max_age_months, most urgent first (missing, then oldest)."""
    opts = settings(config or {})
    rows = []
    for (temp, gain, offset, exposure), use in lights.items():
        candidates = [m for m in masters if _matches(m, temp, gain, offset, exposure) and m["taken"]]
        newest = max(candidates, key=lambda m: m["taken"]) if candidates else None
        if newest is not None and newest["age_months"] is not None and newest["age_months"] <= opts["max_age_months"]:
            continue
        rows.append({
            "temperature": temp, "gain": gain, "offset": offset, "exposure": exposure,
            "frames": (newest or {}).get("frames") or opts["frames_per_master"],
            "reason": "no master dark" if newest is None else f"newest is {newest['age_months']:g} months old",
            "newest": newest["taken"] if newest else None,
            "age_months": newest["age_months"] if newest else None,
            "lights": use["lights"], "last_night": use["last_night"],
            "targets": ", ".join(sorted(use["targets"])),
        })
    return sorted(rows, key=lambda r: (r["newest"] is not None, -(r["age_months"] or 0), r["temperature"],
                                       r["gain"], r["offset"], r["exposure"]))


def dark_groups(masters: Iterable[Dict[str, Any]]) -> Dict[Tuple, List[Dict[str, Any]]]:
    """Masters by (temperature, gain, offset), for one plot each."""
    out: Dict[Tuple, List[Dict[str, Any]]] = defaultdict(list)
    for m in masters:
        out[(m["temperature"], m["gain"], m["offset"])].append(m)
    return dict(sorted(out.items(), key=lambda kv: (kv[0][0] is None, kv[0][0] or 0, kv[0][1] or 0, kv[0][2] or 0)))


def group_label(temp, gain, offset) -> str:
    t = "unknown temperature" if temp is None else f"{temp:g} °C"
    return f"{t} · gain {gain} · offset {offset}"
