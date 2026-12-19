"""The raw flats/darks each master calibration frame was stacked from.

stack_calibration_frames.stack writes <master stem>.sources.json next to every
master it makes, listing its frames (after they were moved into USED/). Masters
made before that are matched instead: stack_calibration_frames groups frames by
the date of their folder and by exact header values (flats: filter, exposure,
gain, offset, rotation; darks: exposure, gain, offset, set temperature), and the
master is named after that date and carries the first frame's header. So the
frames are those under Calibration/<FLAT|DARK>/ from the master's date whose
headers agree with the master's on those keys. The match is saved as the
sidecar (marked "matched"), so it's only worked out once.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

logger = logging.getLogger(__name__)

SUFFIX = ".sources.json"
IMAGE_SUFFIXES = {".fits", ".fit", ".fts", ".xisf"}
_DATE_IN_NAME = re.compile(r"__(\d{8})$")
_DATE_DIR = re.compile(r"^(\d{4}-\d{2}-\d{2})")
# bumped when the matching rule changes: matched sidecars from an older rule are matched again
# (2: darks by set temperature, not the measured CCD-TEMP)
MATCH_VERSION = 2


def sidecar_path(master: Path) -> Path:
    return Path(master).with_name(Path(master).stem + SUFFIX)


def write_sources(master: Path, frames: Iterable[Path], matched: bool = False,
                  darkflat: Optional[Path] = None) -> Path:
    """Record the frames a master was stacked from (same for its .xisf/.fits twins), and
    for a master flat the master dark subtracted from them (skystack/flat_darks.py)."""
    p = sidecar_path(master)
    data = {"master": Path(master).stem, "frames": [str(Path(f)) for f in frames],
            "written": datetime.now().isoformat(timespec="seconds")}
    if darkflat is not None:
        data["darkflat"] = str(Path(darkflat))
    if matched:
        data["matched"] = "by folder date and header (made before frames were recorded)"
        data["match_version"] = MATCH_VERSION
    p.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return p


def kind_of(master: Path) -> Optional[str]:
    name = Path(master).name.lower()
    return "FLAT" if name.startswith("masterflat") else "DARK" if name.startswith("masterdark") else None


def master_date(master: Path) -> Optional[date]:
    m = _DATE_IN_NAME.search(Path(master).stem)
    try:
        return datetime.strptime(m.group(1), "%d%m%Y").date() if m else None
    except ValueError:
        return None


def match_keys(config: Mapping[str, Any], kind: str) -> List[str]:
    """The header keys stack_flats.py / stack_darks.py group frames by."""
    if kind == "FLAT":
        keys = [config.get("header_filter_key", "FILTER"), config.get("header_exptime_key", "EXPTIME"),
                config.get("header_gain_key", "GAIN"), config.get("header_offset_key", "OFFSET"),
                config.get("header_rotation_key", "ROTATANG")]
    else:
        # stack_darks.py groups by the set temperature (SET-TEMP), never the measured CCD-TEMP,
        # which drifts a tenth or two frame to frame (-9.9, -10.1 in a -10 C set)
        keys = [config.get("header_exptime_key", "EXPTIME"), config.get("header_gain_key", "GAIN"),
                config.get("header_offset_key", "OFFSET"), config.get("header_temperature_key", "SET-TEMP")]
    return [k for k in keys if k]


def _same(a, b) -> bool:
    if a is None or b is None:
        return a is b
    try:
        x, y = float(a), float(b)
    except (TypeError, ValueError):
        return str(a).strip().lower() == str(b).strip().lower()
    return abs(x - y) <= 1e-3 * max(1.0, abs(x))


def _frames_dated(base: Path, day: date) -> List[Path]:
    """Images under base whose (outermost dated) folder is from that day; USED/ included."""
    want = day.isoformat()
    out: List[Path] = []
    try:
        tops = list(Path(base).iterdir())
    except OSError:
        return out
    for top in tops:
        if not top.is_dir():
            continue
        m = _DATE_DIR.match(top.name)
        if m and m.group(1) != want:
            continue
        for f in top.rglob("*"):
            if f.suffix.lower() not in IMAGE_SUFFIXES or not f.is_file():
                continue
            if not m:   # an undated top folder: the date must be further down
                dated = [p for p in f.relative_to(top).parts[:-1] if _DATE_DIR.match(p)]
                if not dated or _DATE_DIR.match(dated[-1]).group(1) != want:
                    continue
            out.append(f)
    return sorted(out)


def match_frames(master: Path, config: Mapping[str, Any]) -> List[Path]:
    """Work out a master's frames from its date and header (see the module notes)."""
    from astro_utils.fits_helpers import read_header_info

    kind, day = kind_of(master), master_date(master)
    base = config.get(f"{(kind or '').lower()}_base_dir")
    if not kind or not day or not base:
        return []
    try:
        mh = read_header_info(Path(master))
    except Exception as e:
        logger.warning("Can't read %s to match its frames: %s", Path(master).name, e)
        return []
    keys = [k for k in match_keys(config, kind) if mh.get(k) is not None]
    out = []
    for f in _frames_dated(Path(base), day):
        try:
            h = read_header_info(f)
        except Exception:
            continue
        if str(h.get("IMAGETYP", kind)).upper().find(kind) < 0:
            continue
        if all(_same(h.get(k), mh.get(k)) for k in keys):
            out.append(f)
    return out


def raw_frames(master: Path, config: Mapping[str, Any], save: bool = True) -> List[Path]:
    """The raw frames of a master that still exist: from its sidecar, or matched (and
    then saved as its sidecar, when the match found any; a sidecar matched by an older
    rule is matched again)."""
    master = Path(master)
    p = sidecar_path(master)
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            frames = [Path(f) for f in data.get("frames", [])]
            if data.get("matched") and data.get("match_version", 1) < MATCH_VERSION:
                frames = None   # matched by an older rule: match again
        except (OSError, ValueError):
            frames = None
        if frames is not None:
            there = [f for f in frames if f.exists()]
            if len(there) < len(frames):
                logger.warning("%s: %d of its %d raw frames are gone", master.name, len(frames) - len(there),
                               len(frames))
            return there
    frames = match_frames(master, config)
    if frames and save:
        try:
            write_sources(master, frames, matched=True)
        except OSError as e:
            logger.debug("Couldn't save %s: %s", p, e)
    if not frames:
        logger.warning("No raw frames found for %s", master.name)
    return frames


def raw_frames_for(masters: Iterable[Path], config: Mapping[str, Any]) -> Dict[Path, List[Path]]:
    """{master: its raw frames} for the masters that have any."""
    out = {}
    for m in sorted(set(Path(x) for x in masters)):
        frames = raw_frames(m, config)
        if frames:
            out[m] = frames
    return out
