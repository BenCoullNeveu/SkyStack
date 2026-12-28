"""Clean names for what goes to a client (the zip, and the frames in the Dropbox copy).

    <target>/
        masters/            <target>_H_600s.fits        (_bin2, _drizzle2x when they apply)
        processed/          <target>_H_600s_BXT.fits
        color/              as made
        raw_lights/         L/180s/2026-12-07/<raw file name, as captured>
        calibrated_lights/  L/180s/2026-12-07/<raw file name>.xisf
        rejected/           raw_lights/..., calibrated_lights/... (frames rejected in triage, kept apart)
        calibration/
            flats/H/2026-11-20_rot130/      masterFlat_H_2026-11-20_rot130.xisf, frames/<raw flats>
            darks/600s/2026-09-20_0C_gain100/  masterDark_600s_0C_gain100_2026-09-20.xisf, frames/<raw darks>

Lights are sorted by filter, then exposure (15 s and 180 s L frames apart), then
night. Raw files keep the names the camera software gave them; calibrated ones
take their raw frame's name (the folder says they're calibrated). Anything that
can't be read or parsed keeps its old name, and files that would land on the same
path are numbered rather than overwritten.
"""
from __future__ import annotations

import logging
import re
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, Optional, Tuple

logger = logging.getLogger(__name__)

# post-processing suffixes (skystack/postprocess.py) as clients read them
SUFFIX_WORDS = {"bxtc": "BXT"}

# WBPP's names also have the frame size and _mono: masterLight_BIN-1_6248x4176_EXPOSURE-300.00s_FILTER-B_mono
_MASTER_LIGHT = re.compile(r"^masterLight_BIN-(\d+)_(?:\d+x\d+_)?EXPOSURE-([\d.]+)s_FILTER-([^_]+)(?:_(.+))?$", re.I)
_DROP = {"mono"}
_MASTER_FLAT = re.compile(r"^masterFlat_([^_]+)_([\d.]+)s_(\d+)gain_(-?[\d.]+)degrees__(\d{8})$", re.I)
_MASTER_DARK = re.compile(r"^masterDark_([\d.]+)s_(-?[\d.]+)C_(\d+)gain__(\d{8})$", re.I)
_UNSAFE = re.compile(r'[<>:"/\\|?*]')


def seconds(value) -> str:
    """600.0 -> '600s', 0.5 -> '0.5s'."""
    try:
        return f"{float(value):g}s"
    except (TypeError, ValueError):
        return f"{value}s"


def _safe(text) -> str:
    return _UNSAFE.sub("-", str(text)).strip() or "unknown"


def _ddmmyyyy(text: str) -> str:
    return datetime.strptime(text, "%d%m%Y").date().isoformat()


def master_stem(stem: str, target: str) -> str:
    """masterLight_BIN-1_EXPOSURE-600.00s_FILTER-H_bxtc -> '<target>_H_600s_BXT'."""
    m = _MASTER_LIGHT.match(stem)
    if not m:
        return stem
    binning, exptime, filt, rest = m.groups()
    parts = [_safe(target), _safe(filt), seconds(exptime)]
    if binning != "1":
        parts.append(f"bin{binning}")
    parts += [SUFFIX_WORDS.get(s.lower(), s) for s in (rest or "").split("_") if s and s.lower() not in _DROP]
    return "_".join(parts)


def calibration_master_place(master: Path) -> Tuple[Path, str]:
    """(folder under calibration/, master file name) for a master flat/dark:
    flats/H/2026-11-20_rot130, masterFlat_H_2026-11-20_rot130.xisf;
    darks/600s/2026-09-20_0C_gain100, masterDark_600s_0C_gain100_2026-09-20.xisf.
    Names that don't parse: flats|darks/<master stem>, as named."""
    master = Path(master)
    try:
        m = _MASTER_FLAT.match(master.stem)
        if m:
            filt, _exp, _gain, rot, day = m.groups()
            tag = f"{_ddmmyyyy(day)}_rot{float(rot):g}"
            return Path("flats", _safe(filt), tag), f"masterFlat_{_safe(filt)}_{tag}{master.suffix}"
        m = _MASTER_DARK.match(master.stem)
        if m:
            exp, temp, gain, day = m.groups()
            setting = f"{float(temp):g}C_gain{gain}"
            return (Path("darks", seconds(exp), f"{_ddmmyyyy(day)}_{setting}"),
                    f"masterDark_{seconds(exp)}_{setting}_{_ddmmyyyy(day)}{master.suffix}")
    except ValueError:
        pass
    kind = "darks" if "dark" in master.name.lower() else "flats"
    return Path(kind, master.stem), master.name


def _light_folder(path: Path) -> Optional[Path]:
    """<filter>/<exposure>/<night> from the frame's header, or None if it can't be read."""
    from astro_utils.fits_helpers import observing_night, read_header_info

    try:
        hdr = read_header_info(Path(path))
    except Exception as e:
        logger.debug("Can't read %s: %s", path, e)
        return None
    night = observing_night(hdr)
    filt, exptime = hdr.get("FILTER"), hdr.get("EXPTIME", hdr.get("EXPOSURE"))
    if night is None or filt in (None, "") or exptime in (None, ""):
        return None
    return Path(_safe(filt), seconds(exptime), night.isoformat())


def light_name(path: Path) -> str:
    """A calibrated frame named after its raw frame: drops '__DDMMYYYY_c' (and '_r')."""
    path = Path(path)
    stem = path.stem
    if "__" in stem and re.search(r"__\d{8}_c(_r)?$", stem):
        stem = stem.rsplit("__", 1)[0]
    return stem + path.suffix


def light_paths(frames: Iterable[Path], fallback_root: Optional[Path] = None) -> Dict[Path, Path]:
    """{frame: its path under raw_lights/ (or calibrated_lights/, rejected/...)}:
    <filter>/<exposure>/<night>/<name>. A frame whose header can't be read keeps its
    path under fallback_root (or its name)."""
    from skystack.client_export import relative_to

    out: Dict[Path, Path] = {}
    for f in (Path(x) for x in frames):
        folder = _light_folder(f)
        out[f] = folder / light_name(f) if folder is not None else relative_to(f, fallback_root)
    return unique(out)


def unique(paths: Dict[Path, Path]) -> Dict[Path, Path]:
    """Number the files that would share a path (name_2, name_3, ...), in a stable order."""
    seen: Counter = Counter()
    taken = Counter(p.as_posix().lower() for p in paths.values())
    out = {}
    for src in sorted(paths, key=lambda p: str(p).lower()):
        rel = paths[src]
        key = rel.as_posix().lower()
        if taken[key] > 1:
            seen[key] += 1
            if seen[key] > 1:
                rel = rel.with_name(f"{rel.stem}_{seen[key]}{rel.suffix}")
        out[src] = rel
    return out
