"""Bundle a target's results into a zip for a client.

Names and folders are kept clean for the client: skystack/client_names.py.

Always included: the integrated masterLight files (optionally converted to
FITS), their post-processed copies from processed/ (unless
client_export.include_processed is false), and a summary of what went into
each one. Optionally included:

- the raw LIGHT frames -- either only those that survived triage ("kept")
  or every raw frame of the target/session ("all");
- the calibrated LIGHT frames, the same way ("kept" or "all");
- the colour images (JPEG and XISF) from processed/color/;
- the master flats/darks that calibrated the included frames (or, with no
  frames included, the kept ones), looked up in the target's
  calibration_log.json, so the client can redo the calibration themselves;
- the raw flats/darks those masters were stacked from (where they still exist;
  skystack/calibration_sources.py), in frames/ next to their master under
  calibration/, with or without the masters themselves (to compare);
- the frames rejected in triage, with the kept ones or, kept separate, under
  rejected/raw_lights/ and rejected/calibrated_lights/.
"""
from __future__ import annotations

import json
import logging
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set

from astro_utils.fits_helpers import observing_night, parse_date_from_header, read_header_info

logger = logging.getLogger(__name__)

RAW_LIGHT_CHOICES = ("none", "kept", "all")
LIGHT_CHOICES = RAW_LIGHT_CHOICES   # the same choices for calibrated lights
IMAGE_SUFFIXES = {".fits", ".fit", ".fts", ".xisf"}


def format_hours(hours) -> str:
    """Integration time as hours and minutes: 1.5 -> "1h30m", 2 -> "2h", 0.75 -> "45m", 1.0833 -> "1h05m"."""
    minutes = int(round(float(hours or 0) * 60))
    h, m = divmod(minutes, 60)
    if not h:
        return f"{m}m"
    return f"{h}h" if not m else f"{h}h{m:02d}m"


def raw_stem_of(processed: Path) -> str:
    """Raw LIGHT stem for a calibrated/registered derivative.

    Calibration appends "__DDMMYYYY_c" and registration "_r", so the raw
    stem is everything before the last "__".
    """
    stem = Path(processed).stem
    return stem.rsplit("__", 1)[0] if "__" in stem else stem


def find_raw_lights(light_dir: Path, sessions: Optional[Iterable[str]] = None) -> List[Path]:
    light_dir = Path(light_dir)
    roots = [light_dir / s for s in sessions] if sessions else [light_dir]
    out = []
    for root in roots:
        out += [p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES]
    return sorted(out)


def select_raw_lights(
    mode: str,
    light_dir: Path,
    kept_frames: Iterable[Path],
    sessions: Optional[Iterable[str]] = None,
    raw_for_key: Optional[Mapping[str, Path]] = None,
) -> List[Path]:
    """Raw LIGHTs to export. For "kept", each kept frame's raw file is looked up
    by its frame key in raw_for_key (the frame index) -- raw names repeat across
    sessions, so a name match is only the fallback for frames not in the index."""
    from skystack.pipeline import frame_key

    if mode not in RAW_LIGHT_CHOICES:
        raise ValueError(f"include_raw_lights must be one of {RAW_LIGHT_CHOICES}")
    if mode == "none":
        return []
    raws = find_raw_lights(light_dir, sessions)
    if mode == "all":
        return raws
    raw_for_key = raw_for_key or {}
    in_scope = {Path(p).resolve() for p in raws}
    selected, by_name = [], set()
    for p in kept_frames:
        raw = raw_for_key.get(frame_key(p))
        if raw is not None:
            if Path(raw).resolve() in in_scope:
                selected.append(Path(raw))
        else:
            by_name.add(raw_stem_of(p))
    selected += [p for p in raws if p.stem in by_name]
    missing = len(by_name) - len({p.stem for p in raws if p.stem in by_name})
    if missing:
        logger.warning("%d kept frames have no matching raw LIGHT file", missing)
    return sorted(set(selected))


def select_calibrated_lights(mode: str, calibrated: Iterable[Path], kept_frames: Iterable[Path]) -> List[Path]:
    """Calibrated LIGHTs to export: none, those whose frame passed triage (kept), or all."""
    from skystack.pipeline import frame_key

    if mode not in LIGHT_CHOICES:
        raise ValueError(f"include_calibrated_lights must be one of {LIGHT_CHOICES}")
    if mode == "none":
        return []
    calibrated = sorted(Path(p) for p in calibrated)
    if mode == "all":
        return calibrated
    kept = {frame_key(p) for p in kept_frames}
    return [p for p in calibrated if frame_key(p) in kept]


def _expt_key_matches(key: str, exptime) -> bool:
    try:
        return abs(float(key) - float(exptime)) < 1e-3
    except (TypeError, ValueError):
        return False


def calibration_masters_for(raw_lights: Iterable[Path], calibration_log: Path) -> Set[Path]:
    """Master flats/darks the calibration log recorded for these frames (raw or
    calibrated: only their FILTER, EXPTIME and date are read)."""
    if not Path(calibration_log).exists():
        logger.warning("No calibration log at %s; no calibration masters included", calibration_log)
        return set()
    log = json.loads(Path(calibration_log).read_text())

    masters: Set[Path] = set()
    seen = set()
    for raw in raw_lights:
        hdr = read_header_info(raw)
        # the log is keyed by observing night; older runs keyed it by calendar date
        dates = [d.strftime("%d-%m-%Y") for d in (observing_night(hdr), parse_date_from_header(hdr=hdr)) if d]
        if not dates:
            continue
        day = next((d for d in dates if d in log), dates[0])
        key = (day, hdr.get("FILTER"), hdr.get("EXPTIME"))
        if key in seen:
            continue
        seen.add(key)
        by_filter = log.get(key[0], {}).get(str(key[1]), {})
        for expt_key, entry in by_filter.items():
            if isinstance(entry, dict) and _expt_key_matches(expt_key, key[2]):
                for kind in ("flat_master", "dark_master"):
                    if entry.get(kind):
                        masters.add(existing_master(Path(entry[kind])))
    return masters


def existing_master(p: Path) -> Path:
    """The master a calibration log names, or its twin of the other format if that one was
    removed (older runs logged the .fits copies, which skystack/master_audit.py can remove)."""
    if p.exists():
        return p
    for ext in (".xisf", ".fits"):
        twin = p.with_suffix(ext)
        if twin != p and twin.exists():
            return twin
    return p


def write_summary(integration: List[Mapping[str, Any]], target: str, master_ext: Optional[str] = None) -> str:
    """The CSV next to the masters. master_ext (e.g. ".fits"): name each master as it is in
    the zip (skystack/client_names.py); None: as stacked."""
    from skystack.client_names import master_stem

    lines = [f"SkyStack integration summary - {target}",
             f"Generated {datetime.now():%Y-%m-%d %H:%M}", "",
             "FILTER,EXPOSURE (s),FRAMES,REJECTION,INTEGRATION (hrs),MASTER"]
    total = 0.0
    for g in integration:
        if g.get("status") != "ok":
            continue
        hrs = float(g.get("exptime") or 0) * int(g.get("n_frames") or 0) / 3600.0
        total += hrs
        lines.append(f"{g.get('filter')},{g.get('exptime')},{g.get('n_frames')},"
                     f"{g.get('rejection')},{hrs:.2f},"
                     + (master_stem(Path(g["output_path"]).stem, target) + master_ext if master_ext
                        else Path(g["output_path"]).name))
    lines += ["", f"TOTAL INTEGRATION: {format_hours(total)}"]
    return "\n".join(lines) + "\n"


# Windows Explorer can't extract a path longer than 260 characters, and the folder it
# extracts into (often in Dropbox) takes ~100 of them: keep paths in the zip shorter.
LONG_PATH = 150
def warn_long_paths(names: Iterable[str], where: str) -> None:
    longest = max(names, key=len, default="")
    if len(longest) > LONG_PATH:
        logger.warning("%s: the longest path is %d characters (%s). Extracted into a long folder path, "
                       "Windows Explorer may say 'path too long'; extract near the drive root or use 7-Zip.",
                       where, len(longest), longest)


def relative_to(path: Path, root: Optional[Path]) -> Path:
    """path under root, or just its name if it isn't under it."""
    path = Path(path)
    try:
        return path.relative_to(root) if root else Path(path.name)
    except ValueError:
        return Path(path.name)


def calibration_entries(masters: Iterable[Path] = (),
                        frames_by_master: Optional[Mapping[Path, Iterable[Path]]] = None) -> List[tuple]:
    """(file, path in the export) for master flats/darks and their raw frames, together:
    calibration/flats/H/2026-11-20_rot130/masterFlat_H_2026-11-20_rot130.xisf and .../frames/<raw>
    (skystack/client_names.py). Missing files are left out."""
    from skystack.client_names import calibration_master_place, unique

    out: Dict[Path, Path] = {}
    for m in sorted(set(Path(x) for x in masters)):
        if not m.exists():
            logger.warning("Calibration master missing, not exported: %s", m)
            continue
        folder, name = calibration_master_place(m)
        out[m] = Path("calibration") / folder / name
    for master, frames in sorted((frames_by_master or {}).items()):
        folder, _ = calibration_master_place(Path(master))
        for f in (Path(x) for x in frames):
            if not f.exists():
                logger.warning("Raw calibration frame missing, not exported: %s", f)
                continue
            out[f] = Path("calibration") / folder / "frames" / f.name
    return sorted(unique(out).items(), key=lambda kv: kv[1].as_posix())


def light_entries(raw_lights: Iterable[Path] = (), calibrated_lights: Iterable[Path] = (),
                  rejected_raw_lights: Iterable[Path] = (), rejected_calibrated_lights: Iterable[Path] = (),
                  raw_root: Optional[Path] = None, calibrated_root: Optional[Path] = None) -> List[tuple]:
    """(frame, path in the export): raw_lights/ and calibrated_lights/ (and the same under
    rejected/), each <filter>/<exposure>/<night>/<name> (skystack/client_names.py)."""
    from skystack.client_names import light_paths

    out = []
    for folder, frames, root in (("raw_lights", raw_lights, raw_root),
                                 ("calibrated_lights", calibrated_lights, calibrated_root),
                                 ("rejected/raw_lights", rejected_raw_lights, raw_root),
                                 ("rejected/calibrated_lights", rejected_calibrated_lights, calibrated_root)):
        out += [(f, Path(folder) / rel) for f, rel in light_paths(frames, root).items()]
    return out


def _master_for_zip(m: Path, target: str, folder: str, master_format: str, tmp: Path,
                    name: Optional[str] = None):
    """(file to write, name inside the zip), converting XISF to FITS if asked. name: the
    file name it had (e.g. a superseded master's original name); either way it goes in
    under its clean name (skystack/client_names.py)."""
    from astro_utils.fits_helpers import xisf2fits

    from skystack.client_names import master_stem

    stem = master_stem(Path(name).stem if name else m.stem, target)   # <target>_H_600s[_BXT]
    if master_format == "fits" and m.suffix.lower() == ".xisf":
        converted = tmp / (stem + ".fits")
        xisf2fits(m, converted, delete_after_convert=False)
        return converted, f"{target}/{folder}/{converted.name}"
    return m, f"{target}/{folder}/{stem}{m.suffix}"


def _zip_ext(masters: Iterable[Path], master_format: str) -> str:
    """The extension the masters have in the zip."""
    if master_format == "fits":
        return ".fits"
    return next((Path(m).suffix for m in masters), ".xisf")


def add_to_client_zip(
    zip_path: Path,
    target: str,
    files: Iterable[Path],
    folder: str = "processed",
    master_format: str = "xisf",
    compress: bool = True,
) -> List[str]:
    """Add files to an existing client zip under <target>/<folder>/.

    A file whose name is already in the zip replaces it (the zip is
    rewritten once without the stale entries); otherwise files are appended.
    Returns the names written.
    """
    zip_path = Path(zip_path)
    if not zip_path.exists():
        raise FileNotFoundError(f"Client zip not found: {zip_path}")
    compression = zipfile.ZIP_DEFLATED if compress else zipfile.ZIP_STORED

    with tempfile.TemporaryDirectory(prefix="skystack_export_") as tmp:
        prepared = [_master_for_zip(Path(f), target, folder, master_format, Path(tmp)) for f in files]
        new_names = {arc for _, arc in prepared}
        with zipfile.ZipFile(zip_path) as zf:
            stale = new_names & set(zf.namelist())

        if stale:
            rewritten = zip_path.with_suffix(".rewrite.tmp")
            with zipfile.ZipFile(zip_path) as src, \
                    zipfile.ZipFile(rewritten, "w", compression=compression) as dst:
                for info in src.infolist():
                    if info.filename not in stale:
                        with src.open(info) as fh:
                            dst.writestr(info, fh.read(), compress_type=info.compress_type)
            rewritten.replace(zip_path)
            logger.info("Replacing %d existing entries in %s", len(stale), zip_path.name)

        with zipfile.ZipFile(zip_path, "a", compression=compression,
                             compresslevel=1 if compress else None) as zf:
            for src, arcname in prepared:
                zf.write(src, arcname)

    logger.info("Added %d files to %s", len(prepared), zip_path)
    return sorted(new_names)


def export_client_zip(
    target: str,
    masters: Iterable[Path],
    out_zip: Path,
    integration: Optional[List[Mapping[str, Any]]] = None,
    raw_lights: Iterable[Path] = (),
    raw_root: Optional[Path] = None,
    calibration_masters: Iterable[Path] = (),
    master_format: str = "xisf",
    compress: bool = True,
    processed: Iterable[Path] = (),
    calibrated_lights: Iterable[Path] = (),
    calibrated_root: Optional[Path] = None,
    color_images: Iterable[Path] = (),
    master_names: Optional[Mapping[Path, str]] = None,
    calibration_frames: Optional[Mapping[Path, Iterable[Path]]] = None,
    rejected_raw_lights: Iterable[Path] = (),
    rejected_calibrated_lights: Iterable[Path] = (),
    manifest: Optional[List[List[str]]] = None,
) -> Path:
    """Write the zip. Paths inside it are rooted at <target>/. master_names: {master
    path: file name in the zip} for masters not under their own name (superseded ones).
    manifest: a list to fill with [name in the zip, file it came from] (the export log)."""
    out_zip = Path(out_zip)
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    compression = zipfile.ZIP_DEFLATED if compress else zipfile.ZIP_STORED

    with tempfile.TemporaryDirectory(prefix="skystack_export_") as tmp, \
            zipfile.ZipFile(out_zip, "w", compression=compression, compresslevel=1 if compress else None) as zf:
        def put(src, arcname, origin=None):
            zf.write(src, arcname)
            if manifest is not None:
                manifest.append([arcname, str(origin or src)])

        for folder, files in (("masters", masters), ("processed", processed)):
            for m in files:
                src, arcname = _master_for_zip(Path(m), target, folder, master_format, Path(tmp),
                                               (master_names or {}).get(Path(m)))
                put(src, arcname, origin=m)

        for img in color_images:   # as made: no FITS conversion of the colour images
            put(img, f"{target}/color/{Path(img).name}")

        if integration:
            zf.writestr(f"{target}/integration_summary.csv", write_summary(integration, target, master_ext=_zip_ext(masters, master_format)))
            if manifest is not None:
                manifest.append([f"{target}/integration_summary.csv", None])   # made for the zip

        for src, rel in light_entries(raw_lights, calibrated_lights, rejected_raw_lights,
                                      rejected_calibrated_lights, raw_root, calibrated_root):
            put(src, f"{target}/{rel.as_posix()}")

        for src, rel in calibration_entries(calibration_masters, calibration_frames):
            put(src, f"{target}/{rel.as_posix()}")

        warn_long_paths([f"{out_zip.stem}/{n}" for n in zf.namelist()], out_zip.name)
    logger.info("Client export written: %s (%.1f MB)", out_zip, out_zip.stat().st_size / 1e6)
    return out_zip
