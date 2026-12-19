"""Raw flat batches too small to make a master flat from (flat_min_frames, 5).

The masters stage groups the raw flats waiting in Calibration/FLAT/ (not USED/, EMPTY/)
by night, filter, exposure, gain, offset and rotation, as stack_calibration_frames.py
does. A batch with fewer than flat_min_frames is never stacked: it stays in the folder,
fails every masters run, and takes up space. check() finds them; remove() deletes them
(to the Recycle Bin unless permanent), each batch checked again first, and logs what it
removed in <data_root>/LOGS/removed_flats.json.
"""
from __future__ import annotations

import json
import logging
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

logger = logging.getLogger(__name__)

MIN_FRAMES = 5
SKIP_DIRS = ("USED", "EMPTY", "_DARK_SUBTRACTED")
LOG = Path("LOGS") / "removed_flats.json"


def min_frames(config: Mapping[str, Any]) -> int:
    from astro_utils.pixinsight_cli import MIN_INTEGRATION_FRAMES

    return max(int(config.get("flat_min_frames", MIN_FRAMES)), MIN_INTEGRATION_FRAMES)


def _keys(config: Mapping[str, Any]) -> Dict[str, str]:
    return {n: config.get(f"header_{n}_key") or d for n, d in
            (("filter", "FILTER"), ("exptime", "EXPTIME"), ("gain", "GAIN"), ("offset", "OFFSET"),
             ("rotation", "ROTATANG"))}


def _plain(v):
    return v.item() if hasattr(v, "item") else v


def batches(config: Mapping[str, Any], folder: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Every batch of raw flats waiting to be stacked: {night, filter, exptime, gain, offset,
    rotation, files, folders, bytes}, as the masters stage groups them."""
    from astro_utils.fits_helpers import parse_date_from_path, read_image_header_info

    folder = Path(folder or config.get("flat_base_dir") or "")
    if not str(folder) or not folder.is_dir():
        return []
    keys = _keys(config)
    groups: Dict[tuple, List[Path]] = defaultdict(list)
    for f in sorted(folder.rglob("*")):
        if f.suffix.lower() not in (".fits", ".fit", ".xisf") or not f.is_file():
            continue
        if any(d in f.relative_to(folder).parts for d in SKIP_DIRS):
            continue
        night = parse_date_from_path(f)
        if night is None:
            continue
        try:
            info = read_image_header_info(f, fmt="auto")
        except Exception as e:
            logger.warning("Can't read %s: %s", f, e)
            continue
        groups[(night.isoformat(), *(_plain(info.get(k)) for k in keys.values()))].append(f)
    out = []
    for (night, *values), files in sorted(groups.items(), key=lambda kv: tuple(map(str, kv[0]))):
        out.append({"night": night, **dict(zip(keys, values)), "files": [str(f) for f in files],
                    "folders": sorted({str(f.parent) for f in files}),
                    "bytes": sum(f.stat().st_size for f in files)})
    return out


def check(config: Mapping[str, Any], folder: Optional[Path] = None) -> List[Dict[str, Any]]:
    """The batches with fewer than flat_min_frames flats."""
    n = min_frames(config)
    return [b for b in batches(config, folder) if len(b["files"]) < n]


def log_path(config: Mapping[str, Any]) -> Path:
    from skystack import jobs, layout

    root = layout.data_root(config)
    return Path(root) / LOG if root else jobs.DEFAULT_JOBS_DIR / "removed_flats.json"


def removals(config: Mapping[str, Any]) -> List[Dict[str, Any]]:
    try:
        return json.loads(log_path(config).read_text(encoding="utf-8")).get("removed", [])
    except (OSError, ValueError):
        return []


def remove(config: Mapping[str, Any], files: Optional[Iterable[str]] = None, by: Optional[str] = None,
           permanent: bool = False, folder: Optional[Path] = None) -> Dict[str, Any]:
    """Remove the flats of the too-small batches (files: only these of them; default: all).
    Each batch is checked again first: a flat whose batch now has enough frames is kept.
    Empty folders left behind are removed. Returns {removed, kept, failed, bytes, how}."""
    if not permanent:
        try:
            from send2trash import send2trash
        except ImportError:
            raise RuntimeError("send2trash is not installed; install it, or remove permanently")
    small = check(config, folder)
    allowed = {f: b for b in small for f in b["files"]}
    wanted = set(allowed) if files is None else {str(Path(f)) for f in files}
    how = "permanently" if permanent else "recycle bin"
    result = {"removed": [], "kept": sorted(wanted - set(allowed)), "failed": [], "bytes": 0, "how": how}
    entries = []
    for f in sorted(wanted & set(allowed)):
        p = Path(f)
        size = p.stat().st_size if p.exists() else 0
        try:
            p.unlink() if permanent else send2trash(str(p))
        except OSError as e:
            logger.warning("Couldn't remove %s: %s", p, e)
            result["failed"].append(f)
            continue
        result["removed"].append(f)
        result["bytes"] += size
        b = allowed[f]
        entries.append({"file": f, "night": b["night"], "filter": b["filter"], "exptime": b["exptime"],
                        "batch_frames": len(b["files"]), "bytes": size, "how": how, "by": by or "owner",
                        "removed": datetime.now().isoformat(timespec="seconds")})
    base = Path(folder or config.get("flat_base_dir") or "")
    for d in sorted({Path(f).parent for f in result["removed"]}, key=lambda d: len(d.parts), reverse=True):
        while d != base and base in d.parents and d.is_dir() and not any(d.iterdir()):
            d.rmdir()
            d = d.parent
    if entries:
        lp = log_path(config)
        lp.parent.mkdir(parents=True, exist_ok=True)
        tmp = lp.with_suffix(".tmp")
        tmp.write_text(json.dumps({"removed": removals(config) + entries}, indent=2, default=str), encoding="utf-8")
        tmp.replace(lp)
        logger.info("Removed %d flat(s) from batches under %d frames (%.1f MB, %s); logged in %s",
                    len(entries), min_frames(config), result["bytes"] / 1e6, how, lp)
    return result
