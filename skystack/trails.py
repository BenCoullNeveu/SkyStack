"""Satellite and aircraft trails: found in each registered frame and masked before stacking.

Sigma clipping judges pixel by pixel, so a faint trail (around the noise level per
pixel, like a satellite in the twilight) gets through it, and with local
normalization even brighter ones can. Along its whole length, though, a trail is
plain to see. So, for each frame to be stacked:

  1. 2x2 binning (a trail a few pixels wide keeps its level, the noise halves),
     background removed, stars blanked out, pixels above `threshold_sigma` kept;
  2. straight lines among them (probabilistic Hough transform), collinear pieces
     joined;
  3. each line checked at full resolution: along its length, the band must be
     brighter than both sides by `min_snr` (a nebula's edge, brighter on one side
     only, isn't a trail), which also gives its width; then followed to where it
     really starts and ends -- or, when it runs along at least `full_length` of the
     frame, taken to cross all of it (a satellite almost always does: its stretches
     too faint to follow are masked as well);
  4. a band `grow` x its width (+ `pad` pixels) wide is set to 0 -- black.

0 is "no data" to the integration (range rejection: rangeClipLow), so the masked
pixels are left out of the average -- not averaged in as black -- and, with
drizzle, ImageIntegration writes that rejection into the frame's .xdrz.

Frames with a trail are stacked from a masked copy in WORK/trails/ (the
registered frame itself is never changed); the others as they are. Results are
cached per frame (trails.json), so a re-stack only looks at new or changed frames.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

import numpy as np

logger = logging.getLogger(__name__)

DEFAULTS: Dict[str, Any] = {
    "enabled": True,
    "threshold_sigma": 2.0,     # binned pixels above this (after background and stars) vote for lines
    "min_length": 0.12,         # shortest trail, as a fraction of the image diagonal
    "min_snr": 10.0,            # how far the band must stand out along its length (in noise units)
    "grow": 2.0,                # mask half-width = grow x the trail's half-width + pad: its wings too
    "pad": 4,                   # pixels
    "full_length": 0.5,         # found along at least this fraction of the frame: masked edge to edge (0: never)
    "max_trails": 8,            # more lines than this in one frame: something else (clouds, a bad frame)
    "workers": 4,               # frames looked at in parallel
    "image": False,             # also an image of every frame with a trail, the masked band marked (LOGS/stacks/)
}
CACHE = "trails.json"
VERSION = 4   # bump when detection changes: cached results are then looked at again


def settings(config: Mapping[str, Any], enabled: Optional[bool] = None) -> Dict[str, Any]:
    cfg = dict(((config.get("stacking") or {}).get("trail_masking")) or {})
    opts = {**DEFAULTS, **{k: v for k, v in cfg.items() if k in DEFAULTS}}
    if enabled is not None:
        opts["enabled"] = bool(enabled)
    return opts


# ---------------------------------------------------------------------------
# Reading and writing frames
# ---------------------------------------------------------------------------

def _read(path: Path) -> Tuple[np.ndarray, Dict[str, Any]]:
    """(data as (h, w) or (h, w, c) float32, what writing it back needs)."""
    if path.suffix.lower() == ".xisf":
        from xisf import XISF

        img_meta: Dict[str, Any] = {}
        file_meta: Dict[str, Any] = {}
        data = XISF.read(str(path), n=0, image_metadata=img_meta, xisf_metadata=file_meta)
        data = np.asarray(data)
        if data.ndim == 3 and data.shape[2] == 1:
            data = data[..., 0]
        return data, {"kind": "xisf", "image": img_meta, "file": file_meta, "dtype": data.dtype}
    from astropy.io import fits

    with fits.open(path, memmap=False) as hdul:
        data = np.asarray(hdul[0].data)
        header = hdul[0].header.copy()
    if data.ndim == 3:   # colour planes first in FITS
        data = np.moveaxis(data, 0, -1)
    return data, {"kind": "fits", "header": header, "dtype": data.dtype}


def _write(path: Path, data: np.ndarray, meta: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.stem + ".tmp" + path.suffix)
    if meta["kind"] == "xisf":
        from xisf import XISF
        from astro_utils.fits_helpers import to_native_endian

        out = data if data.ndim == 3 else data[..., None]
        XISF.write(str(tmp), to_native_endian(np.ascontiguousarray(out)),
                   creator_app=(meta["file"].get("XISF:CreatorApplication") or {}).get("value", "SkyStack"),
                   image_metadata=meta["image"], xisf_metadata=meta["file"])
    else:
        from astropy.io import fits

        out = np.moveaxis(data, -1, 0) if data.ndim == 3 else data
        fits.PrimaryHDU(out, header=meta["header"]).writeto(tmp, overwrite=True)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Finding trails
# ---------------------------------------------------------------------------

def _mono(data: np.ndarray) -> np.ndarray:
    return (data.mean(axis=2) if data.ndim == 3 else data).astype(np.float32, copy=False)


def _bin2(a: np.ndarray) -> np.ndarray:
    h, w = a.shape[0] // 2 * 2, a.shape[1] // 2 * 2
    return a[:h, :w].reshape(h // 2, 2, w // 2, 2).mean(axis=(1, 3))


def _background(a: np.ndarray, valid: np.ndarray, block: int = 32) -> np.ndarray:
    """Smooth background: the median of each block (valid pixels only), interpolated."""
    import cv2

    h, w = a.shape
    hb, wb = math.ceil(h / block), math.ceil(w / block)
    pad = np.full((hb * block, wb * block), np.nan, np.float32)
    pad[:h, :w] = np.where(valid, a, np.nan)
    blocks = pad.reshape(hb, block, wb, block).transpose(0, 2, 1, 3).reshape(hb, wb, -1)
    with np.errstate(all="ignore"):
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            med = np.nanmedian(blocks, axis=2)
    fill = np.nanmedian(med) if np.isfinite(med).any() else 0.0
    med = np.where(np.isfinite(med), med, fill).astype(np.float32)
    return cv2.resize(med, (wb * block, hb * block), interpolation=cv2.INTER_LINEAR)[:h, :w]


def _votes(binned: np.ndarray, valid: np.ndarray, threshold: float):
    """(faint votes, bright votes, stars, the noise sigma of the binned image). Faint: pixels
    above `threshold` with the stars blanked out. Bright: everything above 5 sigma, stars
    included -- a bright trail breaks into blobs that look like stars."""
    import cv2

    r = binned - _background(binned, valid)
    sigma = 1.4826 * float(np.median(np.abs(r[valid] - np.median(r[valid])))) if valid.any() else 0.0
    if not sigma > 0:
        empty = np.zeros(binned.shape, np.uint8)
        return empty, empty, empty > 0, 0.0
    z = np.where(valid, r / sigma, 0.0)
    # stars: bright, compact blobs, blanked out with their halos; long bright blobs (a
    # bright trail) stay
    bright = (z > 5).astype(np.uint8)
    n, labels, stats, _ = cv2.connectedComponentsWithStats(bright, connectivity=8)
    area = stats[:, cv2.CC_STAT_AREA]
    length = np.maximum(stats[:, cv2.CC_STAT_WIDTH], stats[:, cv2.CC_STAT_HEIGHT]).astype(float)
    elongated = (length >= 30) & (length ** 2 > 8 * np.maximum(area, 1))
    # a star is a blob of a few pixels; single bright pixels are noise -- on a faint trail,
    # its brightest pixels, which mustn't blank the trail out
    star = (area >= 4) & ~elongated
    star[0] = False
    small = star & (area < 30)
    stars = cv2.dilate((small[labels] & (bright > 0)).astype(np.uint8), np.ones((5, 5), np.uint8)) > 0
    stars |= cv2.dilate(((star & ~small)[labels] & (bright > 0)).astype(np.uint8), np.ones((15, 15), np.uint8)) > 0
    # the frame's own edge (registration leaves the canvas outside it empty) isn't a trail
    inside = cv2.erode(valid.astype(np.uint8), np.ones((25, 25), np.uint8)) > 0
    # a slight blur gathers a trail's few pixels of width: a faint one stands out more
    z = np.where(stars | ~inside, 0.0, np.clip(z, -3, 6)).astype(np.float32)
    zs = cv2.GaussianBlur(z, (0, 0), 1.0)
    s = 1.4826 * float(np.median(np.abs(zs[inside] - np.median(zs[inside])))) if inside.any() else 0.0
    votes = (zs > threshold * s) & inside & ~stars if s > 0 else np.zeros_like(inside)
    return votes.astype(np.uint8), ((bright > 0) & inside).astype(np.uint8), stars, sigma


def _lines(votes: np.ndarray, most: int) -> List[Dict[str, Any]]:
    """Candidate lines (infinite, in binned pixels): {"p": a point, "d": unit direction, "t0", "t1"}
    with t0..t1 spanning the image."""
    import cv2

    h, w = votes.shape
    p0 = float(votes.mean())
    diag = math.hypot(h, w)
    # an infinite line through noise collects about p0 * diag votes (more, with the blur
    # correlating neighbours): ask for far more
    thresh = int(max(60, p0 * diag + 10 * math.sqrt(max(p0 * diag, 1.0))))
    found = cv2.HoughLines(votes * 255, 1, np.pi / 1440, threshold=thresh)
    out: List[Dict[str, Any]] = []
    for rho, theta in ([] if found is None else [tuple(l[0]) for l in found]):
        if any(abs(rho - r) < 8 and min(abs(theta - t), np.pi - abs(theta - t)) < 0.01 for r, t in
               ((o["rho"], o["theta"]) for o in out)):
            continue   # the same line again
        n = np.array([math.cos(theta), math.sin(theta)])
        d = np.array([-n[1], n[0]])
        p = rho * n
        # where it crosses the image
        ts = []
        for axis, lim in ((0, w), (1, h)):
            if abs(d[axis]) > 1e-9:
                ts += [(0 - p[axis]) / d[axis], (lim - 1 - p[axis]) / d[axis]]
        ts = sorted(ts)
        if len(ts) < 4:
            continue
        out.append({"p": p, "d": d, "t0": ts[1], "t1": ts[2], "rho": rho, "theta": theta})
        if len(out) >= most:
            break
    return out


def _samples(a: np.ndarray, p, d, ts: np.ndarray, offset: float):
    n = np.array([-d[1], d[0]])
    xs = np.rint(p[0] + ts * d[0] + offset * n[0]).astype(int)
    ys = np.rint(p[1] + ts * d[1] + offset * n[1]).astype(int)
    ok = (xs >= 0) & (ys >= 0) & (xs < a.shape[1]) & (ys < a.shape[0])
    out = np.full(ts.shape, np.nan, np.float32)
    out[ok] = a[ys[ok], xs[ok]]
    return out


CHUNK = 64   # pixels along a line, for following a trail to its ends


def _nanmedian(a, axis=None):
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        return np.nanmedian(a, axis=axis)


def _piece_level(prof: np.ndarray, offsets: np.ndarray, off: float, piece: Tuple[int, int]) -> float:
    """How far a piece of a line (chunks a..b) peaks above its sides: from its own profile
    across the line, so a line a pixel or two off the trail still finds it."""
    a, b = piece
    pg = _nanmedian(prof[:, a:b + 1], axis=1)
    near = np.abs(offsets - off) <= 6
    far = (np.abs(offsets - off) >= 12) & np.isfinite(pg)
    if not far.any() or not np.isfinite(pg[near]).any():
        return 0.0
    return float(np.nanmax(pg[near]) - np.median(pg[far]))


def _check(img: np.ndarray, valid: np.ndarray, sigma: float, line, opts) -> Optional[Dict[str, Any]]:
    """The trail on `line` (full-resolution coordinates, spanning the image), or None.

    Along the line, in chunks of CHUNK pixels, the band is compared with both sides; the
    longest stretch where it's brighter (short gaps allowed) is the trail, which must be
    long enough and stand out by min_snr over that stretch."""
    p, d = np.asarray(line["p"], float), np.asarray(line["d"], float)
    n = np.array([-d[1], d[0]])
    data = np.where(valid, img, np.nan).astype(np.float32)
    ts = np.arange(line["t0"], line["t1"], 1.0)
    nch = len(ts) // CHUNK
    if nch < 3:
        return None
    ts = ts[: nch * CHUNK]
    offsets = np.arange(-30, 31)
    # median across each chunk, per offset: (offsets, chunks)
    prof = np.stack([_nanmedian(_samples(data, p, d, ts, o).reshape(nch, CHUNK), axis=1) for o in offsets])
    noise = 1.2533 * sigma / math.sqrt(CHUNK)

    def side(k, off):
        """The brighter of the two sides of the band at `off`, per chunk."""
        lo = _nanmedian(prof[(offsets <= off - k - 6) & (offsets >= off - k - 14)], axis=0)
        hi = _nanmedian(prof[(offsets >= off + k + 6) & (offsets <= off + k + 14)], axis=0)
        return np.fmax(lo, hi)

    # where across the line the trail is (the Hough line is only good to a few pixels)
    near = np.flatnonzero(np.abs(offsets) <= 6)
    with np.errstate(all="ignore"):
        gain = [np.nanmean(prof[i] - side(1, offsets[i])) for i in near]
    if not np.isfinite(gain).any():
        return None
    ci = near[int(np.nanargmax(gain))]
    off = offsets[ci]
    band = prof[(offsets >= off - 1) & (offsets <= off + 1)].mean(axis=0)
    unit = noise / math.sqrt(3)
    with np.errstate(all="ignore"):
        excess = (band - side(1, off)) / unit       # per chunk, in its own noise
    present = (excess > 3.0) & np.isfinite(band)
    # stretches of chunks with the trail in, gaps of up to 2 chunks allowed
    stretches, start, last = [], None, None
    for k in np.flatnonzero(present):
        if start is not None and k - last > 3:
            stretches.append((start, last))
            start = None
        if start is None:
            start = k
        last = k
    if start is not None:
        stretches.append((start, last))
    if not stretches:
        return None
    min_len = opts["min_length"] * math.hypot(*img.shape)
    main = max(stretches, key=lambda r: r[1] - r[0])
    # other pieces along the line, each plain by itself: a faint trail fading in and out
    # runs from its first piece to its last
    strong = [(a, b) for a, b in stretches if b > a
              and np.nansum(excess[a:b + 1]) / math.sqrt(b - a + 1) >= 6.0]
    pieces = sorted({main, *strong})
    if (main[1] - main[0] + 1) * CHUNK < min_len:
        # no stretch a trail's length: a flashing (tumbling) satellite, short pieces far apart
        # along one line -- bright ones (a nebula's filaments, lined up by chance, are faint)
        pieces = [r for r in strong if _piece_level(prof, offsets, off, r) / sigma >= 3.0]
        span = (pieces[-1][1] - pieces[0][0] + 1) * CHUNK if pieces else 0
        if len(pieces) < 2 or sum(b - a + 1 for a, b in pieces) * CHUNK < min_len / 2 or span < min_len:
            return None
    sel = np.concatenate([np.arange(a, b + 1) for a, b in pieces])
    k0, k1 = pieces[0][0], pieces[-1][1]
    t0, t1 = ts[k0 * CHUNK], ts[min((k1 + 1) * CHUNK, len(ts)) - 1]
    # across the trail: the profile, its peak, width and significance
    whole = _nanmedian(prof[:, sel], axis=1)
    peak_i = int(np.nanargmax(np.where(np.abs(offsets - off) <= 2, whole, -np.inf)))
    off = offsets[peak_i]
    base = max(_nanmedian(whole[offsets <= off - 12]), _nanmedian(whole[offsets >= off + 12]))
    peak = whole[peak_i] - base
    samples = len(sel) * CHUNK
    snr = peak / (1.2533 * sigma / math.sqrt(samples))
    if not snr >= opts["min_snr"]:
        return None
    above = (whole - base) > 0.15 * peak
    lo = hi = peak_i
    while lo > 0 and above[lo - 1]:
        lo -= 1
    while hi < len(offsets) - 1 and above[hi + 1]:
        hi += 1
    half_width = int(max(off - offsets[lo], offsets[hi] - off, 1))
    # the Hough angle is good to ~0.1 degree: thousands of pixels away that's several pixels
    # off. So where the trail is across the line, in a few stretches along it, fitted straight
    fit_t, fit_o = [], []
    groups = min(6, len(sel) // 3)
    for g in np.array_split(sel, groups) if groups >= 2 else []:
        pg = _nanmedian(prof[:, g], axis=1)
        near_g = np.abs(offsets - off) <= 6
        if not np.isfinite(pg[near_g]).all():
            continue
        i = int(np.flatnonzero(near_g)[np.argmax(pg[near_g])])
        bg = _nanmedian(np.r_[pg[offsets <= off - 12], pg[offsets >= off + 12]])
        if not (pg[i] - bg) > 4 * 1.2533 * sigma / math.sqrt(len(g) * CHUNK) or i in (0, len(offsets) - 1):
            continue   # too faint here to place
        y0, y1, y2 = pg[i - 1], pg[i], pg[i + 1]
        den = y0 - 2 * y1 + y2
        fit_o.append(offsets[i] + (0.5 * (y0 - y2) / den if den < 0 else 0.0))
        fit_t.append(float(ts[g[len(g) // 2] * CHUNK + CHUNK // 2]))
    slope = 0.0
    fit_t, fit_o = np.array(fit_t), np.array(fit_o)
    while len(fit_t) >= 3:
        sl, icpt = np.polyfit(fit_t, fit_o, 1)
        res = np.abs(fit_o - (icpt + sl * fit_t))
        if res.max() > 2.0 and len(fit_t) > 3:   # one stretch placed on something else: without it
            keep = res < res.max()
            fit_t, fit_o = fit_t[keep], fit_o[keep]
            continue
        if res.max() <= 2.0 and abs(sl) < 0.004:   # within the Hough angle's step (~0.002 rad)
            slope, off = float(sl), float(icpt)   # the trail at t: p + t d + (off + slope t) n
        break
    length = t1 - t0 + CHUNK
    # the frame along this line: from the first chunk with data to the last
    has = np.flatnonzero(np.isfinite(prof[offsets == 0][0]))
    span = (has[-1] - has[0] + 1) if len(has) else nch
    full = float(opts.get("full_length") or 0)
    extended = 0 < full <= (k1 - k0 + 1) / span
    if extended:   # long: it crosses the whole frame, faint stretches included (past the corners
        t0, t1 = line["t0"] - CHUNK, line["t1"] + CHUNK   # a little: drawing clips to the frame)
    else:
        t0, t1 = t0 - CHUNK / 2, t1 + CHUNK / 2
    e0, e1 = (p + t * d + (off + slope * t) * n for t in (t0, t1))
    return {"x0": float(e0[0]), "y0": float(e0[1]), "x1": float(e1[0]), "y1": float(e1[1]),
            "half_width": half_width, "snr": round(float(snr), 1),
            "level_sigma": round(float(peak / sigma), 2), "length": round(float(length)),
            "extended": bool(extended)}


def detect(data: np.ndarray, opts: Optional[Mapping[str, Any]] = None) -> List[Dict[str, Any]]:
    """The trails in one frame, in full-resolution pixel coordinates."""
    opts = {**DEFAULTS, **(opts or {})}
    img = _mono(data)
    valid = np.isfinite(img) & (img > 0)
    binned = _bin2(np.where(valid, img, 0))
    bvalid = _bin2(valid.astype(np.float32)) > 0.99
    votes, bright, stars, bsigma = _votes(binned, bvalid, float(opts["threshold_sigma"]))
    if not bsigma > 0:
        return []
    # stars are left out of the check too: a line through a chance row of stars has their
    # halos all along it
    full_stars = np.zeros(img.shape, bool)
    up = np.repeat(np.repeat(stars, 2, axis=0), 2, axis=1)
    full_stars[: up.shape[0], : up.shape[1]] = up
    check_valid = valid & ~full_stars
    most = 4 * int(opts["max_trails"])
    candidates = _lines(votes, most) + _lines(bright, most)
    hp = img - _background(img, valid, block=64)
    sigma = 1.4826 * float(np.median(np.abs(hp[valid] - np.median(hp[valid]))))   # full-resolution noise
    # strongest first; each trail found is blanked out before the others are checked again,
    # so a line crossing it at a slight angle can't borrow its signal
    lines = [{"p": c["p"] * 2 + 0.5, "d": c["d"], "t0": c["t0"] * 2, "t1": c["t1"] * 2} for c in candidates]
    found: List[Dict[str, Any]] = []
    while lines and len(found) <= int(opts["max_trails"]):
        checked = [(t, line) for line in lines for t in [_check(img, check_valid, sigma, line, opts)] if t]
        if not checked:
            break
        best, line = max(checked, key=lambda c: c[0]["snr"])
        found.append(best)
        check_valid &= ~mask_of(img.shape, [best], opts)
        lines = [l for t, l in checked if l is not line and not _same(t, best)]
    return found


def _same(a, b, tol: float = 12.0) -> bool:
    da = np.array([a["x1"] - a["x0"], a["y1"] - a["y0"]])
    db = np.array([b["x1"] - b["x0"], b["y1"] - b["y0"]])
    da, db = da / (np.linalg.norm(da) or 1), db / (np.linalg.norm(db) or 1)
    if abs(da[0] * db[1] - da[1] * db[0]) > 0.02:
        return False
    n = np.array([-db[1], db[0]])
    mid = np.array([(a["x0"] + a["x1"]) / 2, (a["y0"] + a["y1"]) / 2])
    return abs((mid - np.array([b["x0"], b["y0"]])) @ n) < tol


def mask_of(shape: Tuple[int, int], trails: Iterable[Mapping[str, Any]], opts: Optional[Mapping[str, Any]] = None
            ) -> np.ndarray:
    """True where the trails (with their wings) are."""
    import cv2

    opts = {**DEFAULTS, **(opts or {})}
    m = np.zeros(shape[:2], np.uint8)
    for t in trails:
        half = int(math.ceil(opts["grow"] * t["half_width"] + opts["pad"]))
        cv2.line(m, (int(round(t["x0"])), int(round(t["y0"]))), (int(round(t["x1"])), int(round(t["y1"]))),
                 1, thickness=2 * half + 1, lineType=cv2.LINE_8)
    return m > 0


# ---------------------------------------------------------------------------
# Frames to stack
# ---------------------------------------------------------------------------

def _opts_key(opts: Mapping[str, Any]) -> str:
    keep = {k: opts[k] for k in sorted(opts) if k not in ("enabled", "workers", "image")}
    return hashlib.sha1(json.dumps({"v": VERSION, **keep}, sort_keys=True).encode()).hexdigest()[:12]


def _stamp(path: Path) -> List[float]:
    s = path.stat()
    return [s.st_size, round(s.st_mtime, 3)]


def process(src: Path, out: Path, opts: Mapping[str, Any]) -> Dict[str, Any]:
    """Look for trails in one frame; with any, write the masked copy to `out`."""
    data, meta = _read(src)
    trails = detect(data, opts)
    if len(trails) > int(opts["max_trails"]):
        return {"trails": trails, "masked": None, "pixels": 0,
                "note": f"{len(trails)} lines: more than max_trails, left as it is"}
    if not trails:
        return {"trails": [], "masked": None, "pixels": 0}
    mask = mask_of(data.shape, trails, opts)
    data = np.array(data, copy=True)
    data[mask] = 0   # black: "no data" to the integration (rangeClipLow)
    _write(out, data, meta)
    return {"trails": trails, "masked": str(out), "pixels": int(mask.sum())}


def _job(args):
    src, out, opts = args
    try:
        return process(Path(src), Path(out), opts)
    except Exception as e:   # a frame that can't be read or written is stacked as it is
        return {"trails": [], "masked": None, "pixels": 0, "error": f"{type(e).__name__}: {e}"}


def mask_frames(files: Iterable[Path], work_dir: Path, opts: Mapping[str, Any]) -> Tuple[Dict[Path, Path], Dict[str, Any]]:
    """({frame: file to stack it from}, report). Frames with a trail map to a masked copy
    in work_dir; the rest to themselves. Cached in work_dir/trails.json."""
    files = [Path(f) for f in files]
    work_dir = Path(work_dir)
    if not opts.get("enabled", True) or not files:
        return {f: f for f in files}, {"enabled": False}
    work_dir.mkdir(parents=True, exist_ok=True)
    cache_path = work_dir / CACHE
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    key = _opts_key(opts)
    todo, results = [], {}
    for f in files:
        c = cache.get(str(f))
        if (c and c.get("key") == key and c.get("stamp") == _stamp(f)
                and (not c.get("masked") or Path(c["masked"]).exists())):
            results[f] = c
        else:
            todo.append(f)
    if todo:
        logger.info("Trail masking: looking at %d frame(s)%s", len(todo),
                    f" ({len(files) - len(todo)} already done)" if len(files) > len(todo) else "")
        args = [(str(f), str(work_dir / f.name), dict(opts)) for f in todo]
        workers = max(1, min(int(opts.get("workers", 4)), len(todo)))
        outs = None
        if workers > 1:
            try:
                with ProcessPoolExecutor(max_workers=workers) as pool:
                    outs = list(pool.map(_job, args))
            except Exception as e:   # e.g. no worker processes in this environment: one at a time
                logger.warning("Trail masking: parallel run failed (%s); one frame at a time", e)
        if outs is None:
            outs = [_job(a) for a in args]
        for f, r in zip(todo, outs):
            r = {**r, "key": key, "stamp": _stamp(f)}
            results[f] = cache[str(f)] = r
            if r.get("error"):
                logger.warning("Trail masking: %s: %s (stacked as it is)", f.name, r["error"])
        tmp = cache_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache, indent=1), encoding="utf-8")
        tmp.replace(cache_path)
    mapping = {f: Path(results[f]["masked"]) if results[f].get("masked") else f for f in files}
    masked = {f.name: results[f]["trails"] for f in files if results[f].get("masked")}
    for name, trails in masked.items():
        logger.info("Trail masking: %s: %d trail(s) masked (%s)", name, len(trails),
                    ", ".join(f"{t['level_sigma']:.1f} sigma/px, {t['half_width'] * 2 + 1} px wide" for t in trails))
    report = {"enabled": True, "frames": len(files), "masked": masked,
              "skipped": {f.name: results[f]["note"] for f in files if results[f].get("note")}}
    return mapping, report


# ---------------------------------------------------------------------------
# An image of what was masked
# ---------------------------------------------------------------------------

def overview(frames: Iterable[Tuple[str, Path, List[Mapping[str, Any]]]], out: Path, title: str = "",
             tile: int = 900, cols: int = 2, opts: Optional[Mapping[str, Any]] = None) -> Optional[Path]:
    """A JPEG of each frame with trails (label, the frame, its trails): shrunk to `tile` pixels
    wide, stretched hard so faint trails show, the masked band between two red lines.
    Frames that can't be read are left out; None when none could be."""
    import cv2

    opts = {**DEFAULTS, **(opts or {})}
    tiles = []
    for label, path, found in frames:
        try:
            data, _ = _read(Path(path))
        except Exception as e:   # e.g. cleaned out of WORK/
            logger.warning("Trail image: %s: %s", Path(path).name, e)
            continue
        img = _mono(data)
        valid = np.isfinite(img) & (img > 0)
        scale = tile / img.shape[1]
        small = cv2.resize(np.where(valid, img, 0).astype(np.float32), (tile, max(1, round(img.shape[0] * scale))),
                           interpolation=cv2.INTER_AREA)
        sv = cv2.resize(valid.astype(np.float32), small.shape[::-1], interpolation=cv2.INTER_AREA) > 0.99
        r = small - _background(small, sv, block=16)
        v = r[sv] if sv.any() else r.ravel()
        med = float(np.median(v))
        sig = 1.4826 * float(np.median(np.abs(v - med))) or 1.0
        g = np.clip((cv2.GaussianBlur(r, (0, 0), 0.7) - med + 2.5 * sig) / (9 * sig), 0, 1)
        g = np.where(sv, g, 0.12)
        rgb = cv2.cvtColor((g * 255).astype(np.uint8), cv2.COLOR_GRAY2BGR)
        for t in found:
            p0, p1 = np.array([t["x0"], t["y0"]]) * scale, np.array([t["x1"], t["y1"]]) * scale
            d = (p1 - p0) / (np.linalg.norm(p1 - p0) or 1)
            n = np.array([-d[1], d[0]])
            half = max((opts["grow"] * t["half_width"] + opts["pad"]) * scale + 3, 5)
            for sgn in (-1, 1):
                a, b = p0 + sgn * half * n, p1 + sgn * half * n
                cv2.line(rgb, tuple(int(round(c)) for c in a), tuple(int(round(c)) for c in b),
                         (40, 40, 255), 2, cv2.LINE_AA)
        bar = np.full((44, tile, 3), 255, np.uint8)
        cv2.putText(bar, label if len(label) <= 70 else "..." + label[-67:], (8, 18), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (20, 20, 20), 1, cv2.LINE_AA)
        info = "; ".join(f"{t['level_sigma']:.2f} sigma/px, {2 * t['half_width'] + 1} px wide"
                         + (", edge to edge" if t.get("extended") else f", {t['length']} px long") for t in found)
        cv2.putText(bar, info[:110], (8, 37), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (40, 40, 200), 1, cv2.LINE_AA)
        tiles.append(np.vstack([bar, rgb]))
    if not tiles:
        return None
    h = max(t.shape[0] for t in tiles)
    tiles = [np.vstack([t, np.full((h - t.shape[0], tile, 3), 255, np.uint8)]) for t in tiles]
    gap = 8
    cols = max(1, min(cols, len(tiles)))
    rows = []
    for i in range(0, len(tiles), cols):
        row = tiles[i:i + cols] + [np.full((h, tile, 3), 255, np.uint8)] * (cols - len(tiles[i:i + cols]))
        rows.append(np.hstack([x for t in row for x in (t, np.full((h, gap, 3), 255, np.uint8))][:-1]))
    sheet = np.vstack([x for r in rows for x in (r, np.full((gap, r.shape[1], 3), 255, np.uint8))][:-1])
    head = np.full((40, sheet.shape[1], 3), 255, np.uint8)
    cv2.putText(head, (title or "Satellite trails masked")[:150], (8, 27), cv2.FONT_HERSHEY_SIMPLEX, 0.7,
                (0, 0, 0), 1, cv2.LINE_AA)
    sheet = np.vstack([head, sheet])
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    ok, buf = cv2.imencode(".jpg", sheet, [cv2.IMWRITE_JPEG_QUALITY, 90])
    if not ok:
        return None
    out.write_bytes(buf.tobytes())
    return out
