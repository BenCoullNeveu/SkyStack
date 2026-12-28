"""Coverage images for Astro Coverage Planner (ACP; github.com/astro-roro/Astro-Coverage-Planner).

ACP scans a folder of FITS/XISF files and draws every field on a sky map. Its scanner
(scripts/build_archive_manifest.py) needs, per file:
  - the footprint: a WCS (CRVAL/CD) plus the real image size (NAXIS1/2), with a pixel
    scale that agrees with XPIXSZ/FOCALLEN (else it trusts those and the image size);
  - hours: EXPTIME x NCOMBINE; IMAGETYP "Master Light"; FILTER, OBJECT, DATE-OBS and
    the gear keywords (TELESCOP, INSTRUME, FOCALLEN, XPIXSZ, XBINNING, GAIN, OFFSET).
It reads pixels only to flag an SII master that's a copy of the Ha one.

So each export is the master, cropped to the area with data (its own crop, not a
common one: a filter shot over fewer nights really covers less), plate solved with
ASTAP on exactly that cropped image, and written as a FITS with the full header and
the real image size but blank pixels (zeros, tile-compressed: well under 1 MB per
master). ACP reads everything it uses from the header; its Ha/SII check skips blank
pairs.

When ASTAP can't solve a master (a dense Milky Way field can defeat its star matching
while another filter of the same field solves at once), the solution of a sibling
master is reused: one of the same target, solved in this push or already pushed. The
masters of one stack share the registration's pixel grid, so its WCS only needs
shifting by the difference between the two crops. It's used only after checking that
the two images really line up (cross-correlation of downsampled copies).

Files: <acp_export.dir>/<target>/masterLight_<filter>_<exposure>s.fits, one per filter
(the plain, not drizzled, master with the most integration), replaced on every push.
The masters themselves are never changed.
"""
from __future__ import annotations

import logging
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

import numpy as np

from skystack import pipeline as P

logger = logging.getLogger(__name__)

DEFAULTS = {"dir": None, "after_stack": True,
            "autocrop": True, "crop_tolerance": 0.002, "crop_margin": 4}
# carried over from the master's header (when present)
KEEP_KEYS = ("OBJECT", "FILTER", "EXPTIME", "EXPOSURE", "DATE-OBS", "DATE-END", "TELESCOP", "INSTRUME",
             "FOCALLEN", "APTDIA", "XPIXSZ", "YPIXSZ", "XBINNING", "YBINNING", "GAIN", "OFFSET", "EGAIN",
             "SET-TEMP", "CCD-TEMP", "SITELAT", "SITELONG", "SITEELEV", "OBSERVER", "ROTATOR", "ROTATANG")


def settings(config: Mapping[str, Any]) -> Dict[str, Any]:
    return {**DEFAULTS, **((config.get("acp_export") or {}) if config else {})}


def _safe(name: str) -> str:
    return "".join(c if c.isalnum() or c in "-_ ." else "_" for c in str(name)).strip()


def target_dir(config: Mapping[str, Any], target: str) -> Optional[Path]:
    d = settings(config)["dir"]
    return Path(d) / _safe(target) if d else None


def export_name(filt: str, exptime: Optional[float]) -> str:
    exp = f"_{exptime:g}s" if exptime else ""
    return f"masterLight_{_safe(filt or 'nofilter')}{exp}.fits"


# ---------------------------------------------------------------------------
# What to export, what's there
# ---------------------------------------------------------------------------

def candidates(paths: "P.TargetPaths") -> List[Dict[str, Any]]:
    """One master per filter: the plain (not drizzled) one with the most integration.
    [{master, filter, exptime, n_frames, hours, name}]"""
    from skystack.target_summary import master_integrations

    best: Dict[str, Dict[str, Any]] = {}
    for m in master_integrations(paths):
        if "drizzle" in m["master"].stem.lower() or not m["filter"]:
            continue
        key = str(m["filter"]).upper()
        if key not in best or (m["hours"] or 0) > (best[key]["hours"] or 0):
            best[key] = m
    return [{**m, "name": export_name(m["filter"], m["exptime"])}
            for m in sorted(best.values(), key=lambda m: str(m["filter"]))]


def exported(config: Mapping[str, Any], target: str) -> List[Dict[str, Any]]:
    """Files in the target's ACP folder: [{file, name, size, modified, filter, ncombine, solved}]."""
    from astropy.io import fits

    d = target_dir(config, target)
    if d is None or not d.exists():
        return []
    out = []
    for f in sorted(d.glob("*.fit*")):
        info = {"file": f, "name": f.name, "size": f.stat().st_size,
                "modified": datetime.fromtimestamp(f.stat().st_mtime)}
        try:
            with fits.open(f) as hdul:
                h = next((x.header for x in hdul if x.header.get("NAXIS", 0) >= 2), hdul[0].header)
                info.update(filter=h.get("FILTER"), ncombine=h.get("NCOMBINE"), solved="CRVAL1" in h,
                            source=h.get("SKYSRC"))
        except Exception as e:   # a file we didn't write, or a broken one: still listed, so it can be removed
            info["error"] = str(e)
        out.append(info)
    return out


def status(config: Mapping[str, Any], target: str) -> List[Dict[str, Any]]:
    """Per candidate master: whether its export is missing, current or out of date."""
    paths = P.TargetPaths.from_config(config, target)
    there = {e["name"]: e for e in exported(config, target)}
    rows = []
    for c in candidates(paths):
        e = there.get(c["name"])
        state = ("not pushed" if e is None else
                 "out of date" if e["file"].stat().st_mtime < c["master"].stat().st_mtime else "current")
        rows.append({**c, "export": e, "state": state})
    return rows


# ---------------------------------------------------------------------------
# Making one export
# ---------------------------------------------------------------------------

FILL_MIN_SHARE = 0.05   # of the outermost pixels, for one exact value to count as an empty-area fill


def border_fill(plane: np.ndarray) -> Optional[float]:
    """The constant an integration put where no frame has data, if it isn't 0.

    PixInsight's ImageIntegration (1.9.x) can fill the empty canvas of a union
    registration with a small positive constant instead of 0. Real data almost
    never repeats one exact float value, so it's the most common exact value on the
    outermost rows/columns, when it's common there and darker than the image median
    (that leaves out a saturated or clipped edge). None if there is no such value."""
    edge = np.concatenate([plane[0], plane[-1], plane[:, 0], plane[:, -1]])
    edge = edge[np.isfinite(edge) & (edge > 0)]
    if not edge.size:
        return None
    values, counts = np.unique(edge, return_counts=True)
    i = int(counts.argmax())
    total = 2 * (plane.shape[0] + plane.shape[1])
    if counts[i] < max(16, FILL_MIN_SHARE * total) or not values[i] < np.nanmedian(plane):
        return None
    return values[i].item()


def crop_box(data: np.ndarray, tolerance: float = 0.002, margin: int = 4) -> Tuple[int, int, int, int]:
    """(y0, y1, x0, x1): the area with data, peeling off the worst edge (rows or columns
    with empty pixels, as a union-canvas registration leaves) until every edge is
    within tolerance, then a small margin. Same idea as WBPP's autocrop."""
    valid = np.isfinite(data) & (data != 0)
    channels_first = valid.ndim == 3 and valid.shape[0] <= 4
    planes = (data if channels_first else np.moveaxis(data, 2, 0)) if valid.ndim == 3 else data[None]
    masks = (valid if channels_first else np.moveaxis(valid, 2, 0)) if valid.ndim == 3 else valid[None]
    for plane, mask in zip(planes, masks):   # masks are views of valid
        fill = border_fill(plane)
        if fill is not None:
            mask &= plane != fill
    if valid.ndim == 3:
        valid = valid.all(axis=0 if valid.shape[0] <= 4 else 2)
    rows, cols = np.flatnonzero(valid.any(axis=1)), np.flatnonzero(valid.any(axis=0))
    if not len(rows) or not len(cols):   # nothing but empty pixels: keep it all
        return 0, valid.shape[0], 0, valid.shape[1]
    y0, y1, x0, x1 = rows[0], rows[-1] + 1, cols[0], cols[-1] + 1   # fully empty rows/columns at once
    while y1 - y0 > 16 and x1 - x0 > 16:
        sub = valid[y0:y1, x0:x1]
        edges = [1 - sub[0].mean(), 1 - sub[-1].mean(), 1 - sub[:, 0].mean(), 1 - sub[:, -1].mean()]
        worst = int(np.argmax(edges))
        if edges[worst] <= tolerance:
            break
        if worst == 0:
            y0 += 1
        elif worst == 1:
            y1 -= 1
        elif worst == 2:
            x0 += 1
        else:
            x1 -= 1
    m = margin
    return int(y0 + m), int(y1 - m), int(x0 + m), int(x1 - m)


# gear a master's header often lacks (PixInsight doesn't carry them over), taken from one of
# the target's raw lights in the same filter; not the per-night ones (CCD-TEMP, ROTATANG...)
GEAR_KEYS = ("TELESCOP", "INSTRUME", "FOCALLEN", "APTDIA", "XPIXSZ", "YPIXSZ", "XBINNING", "YBINNING",
             "GAIN", "OFFSET", "SET-TEMP", "SITELAT", "SITELONG", "SITEELEV", "OBSERVER")


def gear_from_light(paths: "P.TargetPaths", filt: str) -> Dict[str, Any]:
    from astro_utils.fits_helpers import read_header_info

    if not paths.light_dir.exists():
        return {}
    for pattern in (f"LIGHT_{filt}_*.fit*", f"*_{filt}_*.fit*", "LIGHT_*.fit*"):
        light = next(paths.light_dir.rglob(pattern), None)
        if light is not None:
            try:
                hdr = read_header_info(light) or {}
            except Exception:
                continue
            return {k: hdr[k] for k in GEAR_KEYS if hdr.get(k) not in (None, "")}
    return {}


def _hints(header: Mapping[str, Any], paths: "P.TargetPaths") -> Dict[str, Any]:
    """RA/DEC for ASTAP: the master's own, else the centre of the registration canvas."""
    out = {k: header.get(k) for k in ("RA", "DEC", "OBJCTRA", "OBJCTDEC", "FOCALLEN", "XPIXSZ", "YPIXSZ",
                                       "XBINNING", "YBINNING") if header.get(k) is not None}
    if "RA" not in out or "DEC" not in out:
        canvas = (P.load_state(paths).get("reference") or {}).get("canvas")
        if canvas and canvas.get("crval"):
            out["RA"], out["DEC"] = float(canvas["crval"][0]), float(canvas["crval"][1])
    return out


THUMB = 8   # block size for the alignment check


def _thumb(data: np.ndarray) -> np.ndarray:
    """A small, high-passed, clipped copy of the full (uncropped) master, for the sibling check."""
    from scipy.ndimage import uniform_filter

    img = data.mean(axis=0) if data.ndim == 3 else data
    img = np.nan_to_num(img.astype(np.float32))
    h, w = (img.shape[0] // THUMB) * THUMB, (img.shape[1] // THUMB) * THUMB
    small = img[:h, :w].reshape(h // THUMB, THUMB, w // THUMB, THUMB).mean(axis=(1, 3))
    small = np.clip(small, None, np.percentile(small, 99.5))     # bright stars don't dominate
    return small - uniform_filter(small, 9)                      # stars and structure, not gradients


def _aligned(a: np.ndarray, b: np.ndarray) -> Tuple[bool, Tuple[int, int], float]:
    """Do two thumbnails show the same field on the same pixel grid? (ok, shift, corr):
    the phase-correlation peak must be at (0, 0) +-1 thumbnail pixel and the two must
    correlate clearly at zero shift."""
    if a.shape != b.shape:
        return False, (0, 0), 0.0
    fa, fb = np.fft.fft2(a), np.fft.fft2(b)
    r = np.fft.ifft2(fa * np.conj(fb) / (np.abs(fa * np.conj(fb)) + 1e-12)).real
    dy, dx = np.unravel_index(int(np.argmax(r)), r.shape)
    dy = dy - r.shape[0] if dy > r.shape[0] // 2 else dy
    dx = dx - r.shape[1] if dx > r.shape[1] // 2 else dx
    corr = float(np.corrcoef(a.ravel(), b.ravel())[0, 1])
    return abs(dy) <= 1 and abs(dx) <= 1 and corr > 0.3, (int(dy), int(dx)), corr


def existing_siblings(config: Mapping[str, Any], paths: "P.TargetPaths", target: str,
                      exclude: Iterable[str] = ()) -> List[Dict[str, Any]]:
    """Already-pushed files of this target that carry a solve, as siblings (loads their masters)."""
    from astropy.io import fits
    from astropy.wcs import WCS

    from QuickBlink import load_image

    out = []
    for e in exported(config, target):
        if not e.get("solved") or e["name"] in set(exclude) or not e.get("source"):
            continue
        master = paths.master_dir / e["source"]
        if not master.exists():
            continue
        try:
            with fits.open(e["file"]) as hdul:
                h = next(x.header for x in hdul if x.header.get("NAXIS", 0) >= 2)
            crop = [int(v) for v in str(h.get("SKYCROP", "0,0,0,0")).split(",")]
            data = np.asarray(load_image(master), dtype=np.float32)
            if data.ndim == 3 and data.shape[-1] <= 4:
                data = np.moveaxis(data, -1, 0)
            out.append({"name": e["name"], "wcs": WCS(h, naxis=2), "crop": crop, "shape": data.shape[-2:],
                        "thumb": _thumb(data)})
        except Exception as err:
            logger.warning("ACP: can't use %s as a sibling: %s", e["name"], err)
    return out


def export_master(config: Mapping[str, Any], paths: "P.TargetPaths", target: str, cand: Mapping[str, Any],
                  dest: Path, opts: Mapping[str, Any], siblings: Iterable[Mapping[str, Any]] = ()) -> Dict[str, Any]:
    """Crop, plate solve (or borrow a sibling's solve), write one FITS. Returns what was
    written, plus "_sibling": what another master can borrow from this one."""
    from astropy.io import fits

    from astro_utils.fits_helpers import read_header_info
    from QuickBlink import load_image
    from skystack.platesolve import DEFAULT_ASTAP_PATH, solve_frame

    master = Path(cand["master"])
    header = dict(read_header_info(master) or {})
    for k, v in gear_from_light(paths, str(cand["filter"])).items():
        header.setdefault(k, v)                      # the master's own values win
    data = np.asarray(load_image(master), dtype=np.float32)
    if data.ndim == 3 and data.shape[-1] <= 4:   # channel-last (XISF colour) -> FITS channel-first
        data = np.moveaxis(data, -1, 0)
    full_shape, thumb = data.shape[-2:], _thumb(data)
    crop = [0, 0, data.shape[-1], data.shape[-2]]
    if opts["autocrop"]:
        y0, y1, x0, x1 = crop_box(data, opts["crop_tolerance"], opts["crop_margin"])
        data = data[..., y0:y1, x0:x1]
        crop = [x0, y0, x1, y1]

    with tempfile.TemporaryDirectory(prefix="skystack_acp_") as tmp:
        plain = Path(tmp) / "solve.fits"
        hint = fits.Header()
        for k, v in _hints(header, paths).items():
            hint[k] = v
        fits.PrimaryHDU(data=data if data.ndim == 2 else data.mean(axis=0), header=hint).writeto(plain)
        ps = dict(config.get("platesolve", {}) or {})
        solved = solve_frame(plain, ps.get("astap_path", DEFAULT_ASTAP_PATH), ps.get("search_radius_deg", 10.0),
                             ps.get("timeout_s", 120), force=True)
    wcs, how = (solved.wcs, "ASTAP, on this cropped image") if solved is not None else (None, None)
    if wcs is None:
        for sib in siblings:
            ok, shift, corr = _aligned(thumb, sib["thumb"]) if tuple(sib["shape"]) == tuple(full_shape) else \
                (False, (0, 0), 0.0)
            if ok:
                wcs = sib["wcs"].deepcopy()
                wcs.wcs.crpix = [wcs.wcs.crpix[0] + sib["crop"][0] - crop[0], wcs.wcs.crpix[1] + sib["crop"][1] - crop[1]]
                how = f"from {sib['name']} (same pixel grid, corr {corr:.2f})"[:68]
                logger.info("ACP: %s wouldn't solve; using the solve of %s (same pixel grid: shift %s, "
                            "correlation %.2f)", master.name, sib["name"], shift, corr)
                break
            logger.info("ACP: %s doesn't line up with %s (shift %s, correlation %.2f)", master.name, sib["name"],
                        shift, corr)
    if wcs is None:
        raise RuntimeError(f"ASTAP couldn't plate solve {master.name} (cropped), and no solved master of this "
                           "target lines up with it; nothing written")

    h = fits.Header()
    for k in KEEP_KEYS:
        if header.get(k) not in (None, ""):
            h[k] = header[k]
    h["OBJECT"] = str(header.get("OBJECT") or target)
    h["FILTER"] = str(cand["filter"])
    if cand.get("exptime"):
        h["EXPTIME"] = float(cand["exptime"])
    h["IMAGETYP"] = "Master Light"
    if cand.get("n_frames"):
        h["NCOMBINE"] = (int(cand["n_frames"]), "frames integrated (approximate)" if cand.get("approximate")
                         else "frames integrated")
    h.update(wcs.to_header())
    h["PLTSOLVD"] = (True, how)
    h["SKYCROP"] = (",".join(map(str, crop)), "x0,y0,x1,y1 of the master kept")
    h["SKYSRC"] = (master.name[:60], "SkyStack master")
    h["SKYPIX"] = ("blank", "pixels are zeros: coverage only")
    h["HISTORY"] = "Coverage image for Astro Coverage Planner, written by SkyStack"

    # zeros, tile-compressed: the real size (NAXIS) without the bulk
    hdu = fits.CompImageHDU(data=np.zeros(data.shape, dtype=np.int16), header=h, compression_type="RICE_1")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = dest.with_name(dest.name + ".partial")
    fits.HDUList([fits.PrimaryHDU(), hdu]).writeto(tmp_out, overwrite=True)
    tmp_out.replace(dest)   # a scan never sees a half-written file
    return {"master": str(master), "file": str(dest), "filter": cand["filter"], "ncombine": cand.get("n_frames"),
            "crop": crop, "size": dest.stat().st_size, "solve": how,
            "_sibling": {"name": dest.name, "wcs": wcs, "crop": crop, "shape": full_shape, "thumb": thumb}}


# ---------------------------------------------------------------------------
# Stage + removal
# ---------------------------------------------------------------------------

def stage_acp_export(config: Mapping[str, Any], target: str,
                     filters: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """Push (or replace) the target's coverage images. Raises if none could be written."""
    opts = settings(config)
    dest_dir = target_dir(config, target)
    if dest_dir is None:
        raise RuntimeError("Set acp_export.dir in config.yaml (the folder ACP scans).")
    paths = P.TargetPaths.from_config(config, target)
    wanted = {str(f).upper() for f in filters} if filters else None
    cands = [c for c in candidates(paths) if wanted is None or str(c["filter"]).upper() in wanted]
    if not cands:
        raise RuntimeError(f"No masters to push for {target}" + (f" (filters {sorted(wanted)})" if wanted else ""))
    done, failed, siblings, retry = [], [], [], []
    for c in cands:   # pass 1: ASTAP (and the siblings solved so far)
        try:
            logger.info("ACP: %s -> %s", Path(c["master"]).name, dest_dir / c["name"])
            done.append(export_master(config, paths, target, c, dest_dir / c["name"], opts, siblings))
            siblings.append(done[-1].pop("_sibling"))
            logger.info("ACP: wrote %s (%.1f MB; %s)", c["name"], done[-1]["size"] / 1e6, done[-1]["solve"])
        except Exception as e:
            retry.append((c, e))
    if retry:          # pass 2: siblings solved later in this push, then ones pushed before
        # never a file this push replaces (it may be stale), nor one already in the list
        siblings += existing_siblings(config, paths, target,
                                      exclude={s["name"] for s in siblings} | {c["name"] for c in cands})
    for c, first_error in retry:
        try:
            done.append(export_master(config, paths, target, c, dest_dir / c["name"], opts, siblings))
            done[-1].pop("_sibling")
            logger.info("ACP: wrote %s (%.1f MB; %s)", c["name"], done[-1]["size"] / 1e6, done[-1]["solve"])
        except Exception as e:
            logger.error("ACP: %s failed: %s", Path(c["master"]).name, e)
            failed.append({"master": str(c["master"]), "error": str(e)})
    info = {"dir": str(dest_dir), "written": done, "failed": failed}
    P._record(paths, "acp_export", info)
    if not done:
        raise RuntimeError("No coverage image was written: " + "; ".join(f["error"] for f in failed))
    return info


def remove(config: Mapping[str, Any], target: str, names: Optional[Iterable[str]] = None) -> List[str]:
    """Delete exported files (all of the target's, or those named); the folder too when empty."""
    d = target_dir(config, target)
    if d is None or not d.exists():
        return []
    names = set(names) if names else None
    gone = []
    for e in exported(config, target):
        if names is None or e["name"] in names:
            e["file"].unlink(missing_ok=True)
            gone.append(e["name"])
    if d.exists() and not any(d.iterdir()):
        d.rmdir()
    if gone:
        logger.info("ACP: removed %s from %s", ", ".join(gone), d)
    return gone
