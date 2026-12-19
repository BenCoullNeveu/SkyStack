"""Per-target overviews for the dashboard: counts per filter at each stage,
master integration times, small master previews, the latest session date,
and copying masters to a personal (non-client) Dropbox folder.

Counting goes by file name (N.I.N.A. names lights LIGHT_<filter>_..._<exp>s_...,
and every later stage keeps that prefix), so it needs no header reads.
"""
from __future__ import annotations

import json
import logging
import re
import shutil
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

from skystack.client_export import format_hours

from skystack import pipeline as P

logger = logging.getLogger(__name__)

_FILTER_RE = re.compile(r"^LIGHT_([^_]+)_", re.IGNORECASE)
_EXP_RE = re.compile(r"_(\d+(?:\.\d+)?)s_")
_MASTER_RE = re.compile(r"EXPOSURE-(\d+(?:\.\d+)?)s_FILTER-([^_.]+)", re.IGNORECASE)
_SESSION_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
PREVIEW_DIR = "previews"


def filter_of(path: Path) -> str:
    m = _FILTER_RE.match(Path(path).name)
    return m.group(1) if m else "?"


def master_filter_exposure(path: Path):
    m = _MASTER_RE.search(Path(path).name)
    return (m.group(2), float(m.group(1))) if m else ("?", None)


# ---------------------------------------------------------------------------
# Master variants (drizzled, autocropped copies of one integration)
# ---------------------------------------------------------------------------

# WBPP: ..._mono_drizzle_2x, ..._mono_autocrop; SkyStack: masterLight_<group>_drizzle2x
_VARIANT = re.compile(r"[_-](?:drizzle[_-]?\d+(?:\.\d+)?x|drizzle|autocrop)(?=$|[_-])", re.IGNORECASE)


def canonical_master_stem(stem: str) -> str:
    """The integration a master belongs to: its name without drizzle/autocrop parts."""
    prev = None
    while prev != stem:
        prev, stem = stem, _VARIANT.sub("", stem)
    return stem


def is_variant(master: Path) -> bool:
    return canonical_master_stem(Path(master).stem).lower() != Path(master).stem.lower()


def primary_masters(masters: Iterable[Path]) -> List[Path]:
    """One master per integration: the plain one when there is one; a drizzled (or
    autocropped) copy only when it's all there is. Drizzled copies integrate the same
    frames, so counting them too doubles the integration time."""
    groups: Dict[str, List[Path]] = defaultdict(list)
    for m in masters:
        groups[canonical_master_stem(Path(m).stem).lower()].append(Path(m))
    out = []
    for members in groups.values():
        plain = [m for m in members if not is_variant(m)]
        out.extend(plain or sorted(members, key=lambda m: m.name)[:1])
    return sorted(out, key=lambda m: m.name)


# ---------------------------------------------------------------------------
# Per-filter table
# ---------------------------------------------------------------------------

def exposure_of(path: Path) -> Optional[float]:
    m = _EXP_RE.search(Path(path).name)
    return float(m.group(1)) if m else None


def per_filter_summary(config: Mapping[str, Any], target: str) -> List[Dict[str, Any]]:
    """One row per filter and exposure, broadband (LRGB) then narrowband (HSO), then by
    exposure (skystack.filters): the masters, lights, calibrated, registered (still on disk), kept,
    rejected, and the masters with their integration time. "_hours" is the integration in
    hours (a number, for adding up)."""
    paths = P.TargetPaths.from_config(config, target)
    counts: Dict[tuple, Dict[str, Any]] = defaultdict(lambda: defaultdict(int))

    def add(files, column):
        for f in files:
            counts[(filter_of(f), exposure_of(f))][column] += 1

    add(P._images_under(paths.light_dir, exclude_dirs=()), "lights")
    add(P.calibrated_frames(paths), "calibrated")
    add(P.pending_registered_frames(paths), "waiting")
    kept = [p for p in P._images_under(paths.blinked_dir, exclude_dirs=()) if p.stem.endswith(P.REGISTERED_POSTFIX)]
    rejected = [p for p in P._images_under(paths.rejected_dir, exclude_dirs=()) if p.stem.endswith(P.REGISTERED_POSTFIX)]
    add(kept, "kept")
    add(rejected, "rejected")

    integrations = master_integrations(paths)
    primary = set(primary_masters([m["master"] for m in integrations]))
    for m in integrations:
        c = counts[(m["filter"], m.get("exptime") or None)]
        if m["master"] in primary:   # a drizzled copy integrates the same frames: count it once
            c["masters"] += 1
            c.setdefault("integration", []).append(m)
        else:
            c["variants"] += 1

    # files with no readable exposure go with the filter's exposure when it has just one
    exposures: Dict[str, set] = defaultdict(set)
    for filt, exp in counts:
        if exp is not None:
            exposures[filt].add(exp)
    merged: Dict[tuple, Dict[str, Any]] = {}
    for (filt, exp), c in counts.items():
        if exp is None and len(exposures[filt]) == 1:
            exp = next(iter(exposures[filt]))
        into = merged.setdefault((filt, exp), {"integration": []})
        for k, v in c.items():
            if k == "integration":
                into["integration"] += v
            else:
                into[k] = into.get(k, 0) + v

    rows = []
    from skystack.filters import sort_key

    for (filt, exp) in sorted(merged, key=lambda k: (k[0] == "?", sort_key(k[0]), k[1] is None, k[1] or 0)):
        c = defaultdict(int, merged[(filt, exp)])
        registered = c["waiting"] + c["kept"] + c["rejected"]
        integ = c["integration"]
        hours = sum(m["hours"] or 0 for m in integ) if integ else None
        rows.append({
            "Filter": filt,
            "Masters": c["masters"],
            "Exposure": f"{exp:g} s" if exp is not None else "?",
            "Lights": c["lights"],
            "Calibrated": c["calibrated"],
            "Registered": registered,
            "Waiting for triage": c["waiting"],
            "Kept": c["kept"],
            "Rejected": c["rejected"],
            "Integration": ("; ".join(_integration_text(m) for m in integ) or "—")
                           + (f" + {c['variants']} drizzled cop{'ies' if c['variants'] > 1 else 'y'}" if c["variants"] else ""),
            "Total integration": format_hours(hours) if integ else None,
            "_hours": hours,
        })
    return rows


def _integration_text(m: Dict[str, Any]) -> str:
    if m["hours"] is None:
        return "?"
    approx = "≈" if m["approximate"] else ""
    return f"{approx}{format_hours(m['hours'])} ({m['n_frames']} × {m['exptime']:g} s)"


def master_integrations(paths: "P.TargetPaths") -> List[Dict[str, Any]]:
    """Each current master's filter, exposure, frame count and hours. From
    integration_summary.json (this pipeline's stack stage); for WBPP masters,
    estimated from the frames in WBPP's matching registered/ group folder."""
    summary_path = paths.summary_file
    summary = {}
    if summary_path.exists():
        try:
            for g in json.loads(summary_path.read_text()):
                if g.get("status") == "ok" and g.get("output_path"):
                    summary[Path(g["output_path"]).name.lower()] = g
                    if g.get("drizzle_path"):   # the drizzled master integrates the same frames
                        summary[Path(g["drizzle_path"]).name.lower()] = g
        except (OSError, json.JSONDecodeError):
            pass
    out = []
    for master in P.stacked_masters(paths):
        filt, exptime = master_filter_exposure(master)
        g = summary.get(master.name.lower())
        approximate = False
        if g:
            n = int(g.get("n_frames") or 0)
            exptime = exptime or float(g.get("exptime") or 0)
        else:
            group = next((d for d in paths.registered_dir.glob("*") if d.is_dir()
                          and master_filter_exposure(d) == (filt, exptime)), None) if paths.registered_dir.exists() else None
            n = len(P._images_under(group, exclude_dirs=("ln_reference_frame_data",))) if group else 0
            approximate = True
        hours = n * exptime / 3600 if (n and exptime) else None
        out.append({"master": master, "filter": filt, "exptime": exptime, "n_frames": n,
                    "hours": hours, "approximate": approximate})
    return out


# ---------------------------------------------------------------------------
# Master previews
# ---------------------------------------------------------------------------

def preview_path(master: Path) -> Path:
    return master.parent / PREVIEW_DIR / f"{master.stem}.jpg"


def master_previews(paths: "P.TargetPaths") -> Dict[Path, Optional[Path]]:
    """{master: its preview JPEG, or None if not made yet}, one master per integration
    (not the drizzled copies, unless that's all there is)."""
    return {m: (preview_path(m) if preview_path(m).exists() else None)
            for m in primary_masters(P.stacked_masters(paths))}


def make_master_previews(paths: "P.TargetPaths", size: int = 1600, quality: int = 85,
                         force: bool = False) -> List[Path]:
    """Auto-stretched JPEGs of the masters (master/previews/<master>.jpg), the same
    stretch as the triage page. Skips ones that are newer than their master."""
    made = make_previews(primary_masters(P.stacked_masters(paths)), size, quality, force)
    if made:
        logger.info("Made %d master preview(s) in %s", len(made), made[0].parent)
    return made


def make_previews(images, size: int = 1600, quality: int = 85, force: bool = False) -> List[Path]:
    """Auto-stretched JPEG of each image in <its folder>/previews/<stem>.jpg, skipping
    ones newer than their image. Returns the ones made; never raises over one image."""
    from QuickBlink import auto_stretch, downsample_linear, downsample_preview, load_image

    made = []
    for image in images:
        out = preview_path(image)
        if not force and out.exists() and out.stat().st_mtime >= image.stat().st_mtime:
            continue
        try:
            data = load_image(image)
            img = downsample_preview(auto_stretch(downsample_linear(data, round(size * 1.2))), size)
            out.parent.mkdir(parents=True, exist_ok=True)
            tmp = out.with_name(out.stem + ".tmp.jpg")   # a page loading meanwhile never gets half a JPEG
            img.save(tmp, "JPEG", quality=quality)
            tmp.replace(out)
            made.append(out)
        except Exception as e:   # a preview is a nicety; never fail a stage over it
            logger.warning("No preview for %s: %s", image.name, e)
    return made


# ---------------------------------------------------------------------------
# Latest session
# ---------------------------------------------------------------------------

def latest_session(light_dir: Path) -> Optional[date]:
    """Date of the target's most recent session folder (from its name, e.g.
    2026-08-19_ID0562, else its modification time)."""
    light_dir = Path(light_dir)
    if not light_dir.exists():
        return None
    best = None
    for d in light_dir.iterdir():
        if not d.is_dir():
            continue
        m = _SESSION_DATE_RE.match(d.name)
        try:
            day = datetime.strptime(m.group(1), "%Y-%m-%d").date() if m else \
                datetime.fromtimestamp(d.stat().st_mtime).date()
        except (ValueError, OSError):
            continue
        best = day if best is None or day > best else best
    return best


# ---------------------------------------------------------------------------
# Personal copies (not client data)
# ---------------------------------------------------------------------------

REJECTION_LABELS = {   # PixInsight's names, as in WBPP's logs and earlier summaries
    "PercentileClip": "Percentile Clipping",
    "SigmaClip": "Sigma Clipping",
    "WinsorizedSigmaClip": "Winsorized Sigma Clipping",
    "AveragedSigmaClip": "Averaged Sigma Clipping",
    "RCR": "Robust Chauvenet Rejection",
    "NoRejection": "No Rejection",
    "LinearFit": "Linear Fit Clipping",
    "ESD": "Generalized Extreme Studentized Deviate",
}
SUMMARY_HEADER = "FILTER,EXPOSURE,BINNING,REJECTION METHOD,NUM FRAMES,INT TIME (HRS),DATE CREATED"


def integration_summary_csv(paths: "P.TargetPaths") -> Optional[str]:
    """The integration summary CSV (same layout as share_master_lights.py's, from
    WBPP logs) for masters this pipeline stacked: one row per master, then the
    total. None if the target has no integration_summary.json."""
    summary_path = paths.summary_file
    if not summary_path.exists():
        return None
    try:
        groups = [g for g in json.loads(summary_path.read_text()) if g.get("status") == "ok"]
    except (OSError, json.JSONDecodeError):
        return None
    lines, total, drizzled = [SUMMARY_HEADER], 0.0, []
    for g in groups:
        master = Path(g["output_path"])
        try:
            exptime = float(g.get("exptime") or 0)
        except (TypeError, ValueError):
            exptime = 0.0
        n = int(g.get("n_frames") or 0)
        hours = exptime * n / 3600
        total += hours
        binning = re.search(r"BIN-(\d+)", g.get("name", ""))
        created = (datetime.fromtimestamp(master.stat().st_mtime).date() if master.exists()
                   else str(g.get("completed", ""))[:10])
        lines.append(f"{g.get('filter')},{exptime:.2f}s,{binning.group(1) if binning else 1},"
                     f"{REJECTION_LABELS.get(g.get('rejection'), g.get('rejection') or '')},{n},{hours:.2f},{created}")
        if g.get("drizzle_path"):
            d = g.get("drizzle") or {}
            drizzled.append(f"# Drizzled master ({d.get('scale', '?')}x, {d.get('kernel', '?')} kernel) of the same "
                            f"{n} frames: {Path(g['drizzle_path']).name}")
    lines += ["", f"# TOTAL INTEGRATION TIME: {format_hours(total)}", *drizzled]
    return "\n".join(lines) + "\n"


def write_integration_summary(paths: "P.TargetPaths", dest: Path, target: str) -> Optional[Path]:
    """<dest>/<target>_integration_summary.csv -- from this pipeline's stacking, or
    for WBPP-stacked targets from WBPP's logs (share_master_lights.create_summary)."""
    out = Path(dest) / f"{target}_integration_summary.csv"
    text = integration_summary_csv(paths)
    if text is not None:
        out.write_text(text, encoding="utf-8")
        return out
    log_dir = next((d for d in (paths.logs_dir / "wbpp", paths.wbpp_logs_dir, paths.logs_dir)
                    if d.exists() and any(d.glob("*.log"))), None)
    if log_dir is not None:
        from share_master_lights import create_summary
        create_summary(target, Path(dest), log_dir)
        return out if out.exists() else None
    logger.warning("No integration summary for %s: no integration_summary.json and no WBPP logs", target)
    return None


def personal_share_dir(config: Mapping[str, Any]) -> Optional[Path]:
    d = config.get("personal_share_dir")
    return Path(d) if d else None


def share_masters(
    config: Mapping[str, Any],
    target: str,
    include_processed: bool = False,
    include_raw_lights: Optional[str] = "none",
    include_calibrated_lights: Optional[str] = "none",
    include_calibration_masters: Optional[bool] = False,
    include_color: bool = False,
    only_solved: Optional[bool] = None,
    include_calibration_frames: Optional[bool] = False,
    include_rejected: Optional[bool] = False,
    separate_rejected: Optional[bool] = None,
) -> Dict[str, Any]:
    """Copy the target's masters, as the XISF files the stack stage wrote, to
    <personal_share_dir>/<target>/ (e.g. Dropbox SKYSHARE/TO PROCESS), and
    optionally the raw/calibrated LIGHTs (none | kept | all) under raw_lights/
    and calibrated_lights/, the flats/darks and their raw frames under calibration/ and
    the colour images under color/,
    laid out as in the client zip. Files already there with the same size and
    an equal or newer date are skipped."""
    from skystack.client_export import calibration_entries, light_entries

    dest_root = personal_share_dir(config)
    if dest_root is None:
        raise RuntimeError("Set personal_share_dir in config.yaml (e.g. your Dropbox SKYSHARE\\TO PROCESS folder).")
    paths = P.TargetPaths.from_config(config, target)
    masters = [m for m in P.stacked_masters(paths) if m.suffix.lower() == ".xisf"]
    if include_processed:
        masters += [p for p in P.processed_masters(paths) if p.suffix.lower() == ".xisf"]
    if not masters:
        raise RuntimeError(f"No XISF masters in {paths.master_dir}" + (" or processed/" if include_processed else ""))
    # corrected masters go in processed/: they may have their master's file name
    files = [(f, Path("processed", f.name) if f.parent == paths.processed_dir else Path(f.name)) for f in masters]
    if include_color:
        from skystack.color import color_files
        files += [(f, Path("color", f.name)) for f in color_files(paths)]
    extra = P.export_contents(config, paths, include_raw_lights or "none", bool(include_calibration_masters),
                              None, include_calibrated_lights or "none", only_solved=only_solved,
                              include_calibration_frames=bool(include_calibration_frames),
                              include_rejected=bool(include_rejected), separate_rejected=separate_rejected)
    files += light_entries(extra["raw_lights"], extra["calibrated_lights"], extra["rejected_raw_lights"],
                           extra["rejected_calibrated_lights"], paths.light_dir, paths.calibrated_dir)
    files += calibration_entries(extra["calibration_masters"], extra["calibration_frames"])

    dest = dest_root / target
    dest.mkdir(parents=True, exist_ok=True)
    copied, skipped = [], []
    for f, rel in files:
        out = dest / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        if out.exists() and out.stat().st_size == f.stat().st_size and out.stat().st_mtime >= f.stat().st_mtime:
            skipped.append(rel.as_posix())
            continue
        shutil.copy2(f, out)
        copied.append(rel.as_posix())
    summary = write_integration_summary(paths, dest, target)
    logger.info("Copied %d file(s) to %s (%d already there)%s", len(copied), dest, len(skipped),
                f"; integration summary {summary.name}" if summary else "")
    info = {"dir": str(dest), "copied": copied, "skipped": skipped, "summary": str(summary) if summary else None,
            "raw_lights": extra["raw_mode"], "n_raw": len(extra["raw_lights"]),
            "calibrated_lights": extra["calibrated_mode"], "n_calibrated": len(extra["calibrated_lights"]),
            "n_calibration_masters": len(extra["calibration_masters"]),
            "n_calibration_frames": sum(map(len, extra["calibration_frames"].values())),
            "n_rejected": extra["n_rejected"],
            "n_color": sum(rel.parts[0] == "color" for _, rel in files)}
    P._record(paths, "share_masters", info)
    return info


def hours_minutes(hours) -> str:
    """Integration as <HH>h<MM>m: 9.5 -> "09h30m"."""
    h, m = divmod(int(round(float(hours or 0) * 60)), 60)
    return f"{h:02d}h{m:02d}m"


def integration_label(filt: str, n_frames: Optional[int], exptime: Optional[float], hours: Optional[float],
                      approximate: bool = False) -> str:
    """'H · 54 × 600 s · 09h00m': the filter, frames × exposure, and total integration."""
    parts = [filt]
    if n_frames and exptime:
        parts.append(f"{'≈' if approximate else ''}{n_frames} × {exptime:g} s")
    elif exptime:
        parts.append(f"{exptime:g} s")
    if hours:
        parts.append(hours_minutes(hours))
    return " · ".join(parts)


def labelled_preview(path: Path, label: str, title: str = "", quality: int = 92) -> bytes:
    """One preview with its title above and label below, as a JPEG to share."""
    from PIL import Image
    with Image.open(path) as im:
        size = max(im.size)
    return preview_sheet([("", [(path, label)])], title=title, tile=min(size, 2400), columns=1, quality=quality)


def preview_sheet(sections, title: str = "", tile: int = 640, columns: int = 3, quality: int = 90) -> bytes:
    """All previews on one JPEG, to share: sections is [(heading, [(jpg path, label), ...])],
    each section's tiles in rows of `columns`, labelled underneath, on a dark background."""
    import io

    from PIL import Image, ImageDraw, ImageFont

    def font(size):
        for name in ("segoeui.ttf", "arial.ttf", "DejaVuSans.ttf"):
            try:
                return ImageFont.truetype(name, size)
            except OSError:
                continue
        return ImageFont.load_default()

    k = max(1.0, tile / 640)   # bigger tiles, bigger text
    big, mid, small = font(int(34 * k)), font(int(26 * k)), font(int(22 * k))
    pad, label_h, head_h = int(16 * k), int(36 * k), int(44 * k)
    sections = [(h, [(Image.open(p).convert("RGB"), lab) for p, lab in items]) for h, items in sections if items]
    columns = max(1, min(columns, max((len(items) for _, items in sections), default=1)))
    for _, items in sections:
        for i, (im, lab) in enumerate(items):
            im.thumbnail((tile, tile))
            items[i] = (im, lab)
    width = pad + columns * (tile + pad)
    y = pad + (int(50 * k) if title else 0)
    layout = []
    for heading, items in sections:
        if heading:
            layout.append(("head", heading, y))
            y += head_h
        for r in range(0, len(items), columns):
            row = items[r:r + columns]
            h = max(im.height for im, _ in row)
            for c, (im, lab) in enumerate(row):
                layout.append(("tile", (im, lab), (pad + c * (tile + pad) + (tile - im.width) // 2, y + (h - im.height) // 2, y + h)))
            y += h + label_h + pad
    sheet = Image.new("RGB", (width, y), (14, 17, 23))
    d = ImageDraw.Draw(sheet)
    if title:
        d.text((pad, pad), title, fill=(255, 255, 255), font=big)
    for kind, what, where in layout:
        if kind == "head":
            d.text((pad, where + int(6 * k)), what, fill=(190, 190, 190), font=mid)
        else:
            im, lab = what
            x, top, bottom = where
            sheet.paste(im, (x, top))
            d.text((x, bottom + int(6 * k)), lab, fill=(220, 220, 220), font=small)
    buf = io.BytesIO()
    sheet.save(buf, "JPEG", quality=quality)
    return buf.getvalue()
