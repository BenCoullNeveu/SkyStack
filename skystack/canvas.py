"""Registration canvas: the bounding box of a session's sky coverage.

Given the plate solutions of every frame in a session/target, this builds
a single tangent-plane canvas that covers either:

- the UNION of all frame footprints (default -- keeps every pixel of data,
  edges are ragged where only some frames reach), or
- the INTERSECTION (the largest axis-aligned rectangle every frame covers).

It then renders a reference image on that canvas by resampling one real
frame onto it. PixInsight's StarAlignment registers every light to that
reference, so all registered lights share the canvas geometry. The
resampled frame only needs to supply stars for matching; the canvas size
and orientation are what matter.

Coverage is worked out on a coarse grid (one cell per `grid_step` canvas
pixels) rather than with exact polygon clipping. That is plenty accurate
for picking a crop and keeps the intersection case simple (largest
rectangle in a binary mask).
"""
from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

import numpy as np
from astropy.wcs import WCS
from matplotlib.path import Path as MplPath
from scipy.ndimage import map_coordinates

from skystack.platesolve import SolvedFrame

logger = logging.getLogger(__name__)

CANVAS_MODES = ("union", "intersection")


@dataclass
class Canvas:
    wcs: WCS
    width: int
    height: int
    mode: str
    n_frames: int

    def to_dict(self) -> dict:
        return {
            "mode": self.mode,
            "width": self.width,
            "height": self.height,
            "n_frames": self.n_frames,
            "crval": [float(v) for v in self.wcs.wcs.crval],
            "crpix": [float(v) for v in self.wcs.wcs.crpix],
            "cd": np.asarray(self.wcs.wcs.cd).tolist(),
        }


# ---------------------------------------------------------------------------
# Geometry helpers
# ---------------------------------------------------------------------------

def frame_outline_pixels(width: int, height: int, n_per_side: int = 8) -> np.ndarray:
    """Points around a frame's outer pixel edges, as (N, 2) x/y (0-based)."""
    x0, y0, x1, y1 = -0.5, -0.5, width - 0.5, height - 0.5
    t = np.linspace(0.0, 1.0, n_per_side, endpoint=False)
    bottom = np.column_stack([x0 + t * (x1 - x0), np.full_like(t, y0)])
    right = np.column_stack([np.full_like(t, x1), y0 + t * (y1 - y0)])
    top = np.column_stack([x1 - t * (x1 - x0), np.full_like(t, y1)])
    left = np.column_stack([np.full_like(t, x0), y1 - t * (y1 - y0)])
    return np.vstack([bottom, right, top, left])


def _unit_vector(ra_deg, dec_deg):
    ra, dec = np.radians(ra_deg), np.radians(dec_deg)
    return np.array([np.cos(dec) * np.cos(ra), np.cos(dec) * np.sin(ra), np.sin(dec)])


def frame_center_world(frame: SolvedFrame) -> Tuple[float, float]:
    ra, dec = frame.wcs.pixel_to_world_values((frame.width - 1) / 2.0, (frame.height - 1) / 2.0)
    return float(ra), float(dec)


def mean_center(frames: Sequence[SolvedFrame]) -> Tuple[float, float]:
    vec = sum(_unit_vector(*frame_center_world(f)) for f in frames)
    vec = vec / np.linalg.norm(vec)
    ra = math.degrees(math.atan2(vec[1], vec[0])) % 360.0
    dec = math.degrees(math.asin(vec[2]))
    return ra, dec


def largest_rectangle(mask: np.ndarray) -> Optional[Tuple[int, int, int, int]]:
    """Largest all-True axis-aligned rectangle in a 2D bool mask.

    Returns (row0, col0, row1, col1) with row1/col1 exclusive, or None if
    the mask has no True cells. Classic histogram-stack algorithm, O(rows*cols).
    """
    rows, cols = mask.shape
    heights = np.zeros(cols, dtype=int)
    best, best_area = None, 0
    for r in range(rows):
        heights = np.where(mask[r], heights + 1, 0)
        stack: List[int] = []
        for c in range(cols + 1):
            h = heights[c] if c < cols else 0
            while stack and heights[stack[-1]] >= h:
                top = stack.pop()
                height = heights[top]
                left = stack[-1] + 1 if stack else 0
                area = height * (c - left)
                if area > best_area:
                    best_area = area
                    best = (r - height + 1, left, r + 1, c)
            stack.append(c)
    return best


# ---------------------------------------------------------------------------
# Canvas construction
# ---------------------------------------------------------------------------

def frame_rotation(frame: SolvedFrame) -> float:
    """Where the frame's +y axis points relative to north, in degrees, modulo 180
    (a meridian flip turns a frame 180 degrees without changing its footprint)."""
    cd = np.asarray(frame.wcs.pixel_scale_matrix, dtype=float)
    return math.degrees(math.atan2(cd[1][0], cd[1][1])) % 180.0


def rotation_difference(a: float, b: float) -> float:
    """Smallest difference between two rotations modulo 180, 0..90 degrees."""
    d = (a - b) % 180.0
    return min(d, 180.0 - d)


def majority_rotation(frames: Sequence[SolvedFrame]) -> float:
    """The main group's rotation, modulo 180: the frame rotation with the smallest total
    difference to all the others (a circular median). Unlike a mean, a few frames at
    another angle don't pull it towards them -- with a 5 degree threshold that matters."""
    rots = np.array([frame_rotation(f) for f in frames])
    candidates = np.unique(np.round(rots, 2))
    d = np.abs((candidates[:, None] - rots[None, :]) % 180.0)
    cost = np.minimum(d, 180.0 - d).sum(axis=1)
    return float(candidates[int(np.argmin(cost))])


def _pixel_scale(frame: SolvedFrame) -> float:
    return math.sqrt(abs(np.linalg.det(np.asarray(frame.wcs.pixel_scale_matrix, dtype=float))))


def plausible_solutions(
    frames: Sequence[SolvedFrame],
    max_offset_diagonals: float = 3.0,
    max_scale_error: float = 0.05,
) -> Tuple[List[SolvedFrame], List[SolvedFrame]]:
    """(good, bad) plate solutions. A solution is bad -- the solver matched the wrong
    part of the sky -- when its centre is more than `max_offset_diagonals` frame
    diagonals from the frames' median centre, or its pixel scale is off the median by
    more than `max_scale_error`. A frame really pointed that far off isn't the same
    target either. Such a frame would also wreck the canvas: on a tangent plane
    centred on the target, a field tens of degrees away projects as a huge sliver."""
    if len(frames) < 3:
        return list(frames), []
    vecs = np.array([_unit_vector(*frame_center_world(f)) for f in frames])
    center = np.median(vecs, axis=0)
    center /= np.linalg.norm(center)
    scales = np.array([_pixel_scale(f) for f in frames])
    median_scale = float(np.median(scales))
    good, bad = [], []
    for f, v, scale in zip(frames, vecs, scales):
        diagonal = math.hypot(f.width, f.height) * scale
        offset = math.degrees(math.acos(float(np.clip(np.dot(v, center), -1.0, 1.0))))
        ok = offset <= max_offset_diagonals * diagonal and abs(scale / median_scale - 1.0) <= max_scale_error
        (good if ok else bad).append(f)
    return good, bad


def choose_orientation_frame(
    frames: Sequence[SolvedFrame],
    filters: Optional[dict] = None,
    preferred_filters: Iterable[str] = ("L",),
) -> SolvedFrame:
    """Pick the frame whose centre is closest to the session's mean centre.

    Only frames in the main rotation group are considered (so a few frames shot at
    another camera angle can't set the canvas orientation), and among those, frames in
    a preferred filter (luminance by default -- most stars) first when any exist.
    `filters` maps frame path -> filter.
    """
    if not frames:
        raise ValueError("No solved frames to choose from")
    preferred = {f.upper() for f in preferred_filters}
    main = majority_rotation(frames)
    pool = [f for f in frames if rotation_difference(frame_rotation(f), main) <= 10.0] or list(frames)
    frames_for_center = frames
    if filters:
        in_pref = [f for f in pool if str(filters.get(f.path, "")).upper() in preferred]
        if in_pref:
            pool = in_pref

    center = _unit_vector(*mean_center(frames_for_center))
    return max(pool, key=lambda f: float(np.dot(_unit_vector(*frame_center_world(f)), center)))


def canonical_cd(cd) -> np.ndarray:
    """The orientation frame's CD matrix, turned 180 degrees if needed so that
    sky north is within 90 degrees of the canvas's +y axis.

    Frames from either side of a meridian flip are rotated 180 degrees from each
    other. Without this, which side the orientation frame happened to come from
    decided whether the whole canvas was upside down -- and a rebuilt reference
    could come out flipped relative to frames registered against the old one.
    """
    cd = np.asarray(cd, dtype=float)
    angle = math.degrees(math.atan2(cd[1][0], cd[1][1]))   # where +y points, relative to north
    return -cd if (angle > 90.0 or angle <= -90.0) else cd


def canvas_id(canvas_dict: dict) -> str:
    """A short fingerprint of a canvas's geometry (size, centre, orientation)."""
    import hashlib

    key = {k: canvas_dict[k] for k in ("mode", "width", "height")}
    key.update({k: np.round(np.asarray(canvas_dict[k], dtype=float), 9).tolist() for k in ("crval", "crpix", "cd")})
    return hashlib.sha1(json.dumps(key, sort_keys=True).encode()).hexdigest()[:12]


def canvas_wcs_from_dict(d: dict) -> WCS:
    w = WCS(naxis=2)
    w.wcs.ctype = ["RA---TAN", "DEC--TAN"]
    w.wcs.crval = list(d["crval"])
    w.wcs.crpix = list(d["crpix"])
    w.wcs.cd = np.asarray(d["cd"], dtype=float)
    return w


def canvas_covers(old: dict, new: "Canvas", tolerance_px: float = 32.0) -> bool:
    """Whether the old canvas has the same orientation and scale as `new` and
    already contains all of it (within tolerance_px), so the old reference
    can stay -- and frames registered against it stay valid."""
    old_cd, new_cd = np.asarray(old["cd"], dtype=float), np.asarray(new.wcs.wcs.cd, dtype=float)
    if not np.allclose(old_cd, new_cd, rtol=2e-3, atol=float(np.abs(new_cd).max()) * 2e-3):
        return False
    old_wcs = canvas_wcs_from_dict(old)
    corners = np.array([[-0.5, -0.5], [new.width - 0.5, -0.5],
                        [new.width - 0.5, new.height - 0.5], [-0.5, new.height - 0.5]])
    ra, dec = new.wcs.pixel_to_world_values(corners[:, 0], corners[:, 1])
    x, y = old_wcs.world_to_pixel_values(ra, dec)
    return bool((x >= -0.5 - tolerance_px).all() and (x <= old["width"] - 0.5 + tolerance_px).all()
                and (y >= -0.5 - tolerance_px).all() and (y <= old["height"] - 0.5 + tolerance_px).all())


def frame_footprints(frames: Sequence[SolvedFrame], orientation: SolvedFrame) -> Tuple[WCS, List[np.ndarray]]:
    """The tangent plane a canvas is cut from (centred on the frames' mean centre,
    `orientation`'s scale and rotation, north up-ish) and each frame's outline on
    it, as (N, 2) x/y pixel arrays."""
    base = WCS(naxis=2)
    base.wcs.ctype = ["RA---TAN", "DEC--TAN"]
    base.wcs.crval = list(mean_center(frames))
    base.wcs.crpix = [1.0, 1.0]  # canvas pixel (0, 0) sits on crval until cropped
    base.wcs.cd = canonical_cd(orientation.wcs.pixel_scale_matrix)

    polygons = []
    for f in frames:
        outline = frame_outline_pixels(f.width, f.height)
        ra, dec = f.wcs.pixel_to_world_values(outline[:, 0], outline[:, 1])
        x, y = base.world_to_pixel_values(ra, dec)
        polygons.append(np.column_stack([x, y]))
    return base, polygons


def _signed_area(poly: np.ndarray) -> float:
    x, y = poly[:, 0], poly[:, 1]
    return 0.5 * float(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1)))


def _clip(subject: np.ndarray, clip: np.ndarray) -> np.ndarray:
    """Sutherland-Hodgman: the part of `subject` inside the convex, counter-clockwise `clip`."""
    out = subject
    for a, b in zip(clip, np.roll(clip, -1, axis=0)):
        if len(out) == 0:
            break
        edge = b - a
        side = edge[0] * (out[:, 1] - a[1]) - edge[1] * (out[:, 0] - a[0])   # >= 0: inside
        kept = []
        for i in range(len(out)):
            p, q, sp, sq = out[i], out[(i + 1) % len(out)], side[i], side[(i + 1) % len(out)]
            if sp >= 0:
                kept.append(p)
            if (sp >= 0) != (sq >= 0):
                kept.append(p + (q - p) * (sp / (sp - sq)))
        out = np.array(kept) if kept else np.empty((0, 2))
    return out


def overlap_fraction(a: np.ndarray, b: np.ndarray) -> float:
    """Area two (convex) footprints share, as a fraction of the smaller one. Works on the
    actual area, so outlines that lie on top of each other -- the same field after a
    meridian flip, corners on the other's edges -- come out as ~1, not as 'no contact'."""
    a = a if _signed_area(a) >= 0 else a[::-1]
    b = b if _signed_area(b) >= 0 else b[::-1]
    common = _clip(a, b)
    smaller = min(abs(_signed_area(a)), abs(_signed_area(b)))
    return abs(_signed_area(common)) / smaller if len(common) >= 3 and smaller > 0 else 0.0


DEFAULT_MAX_ROTATION = 5.0
DITHER_ALLOWANCE = 1.05   # canvas growth from dithering alone (dithers move < 0.04 x the shorter side)


def split_rotated(frames: Sequence[SolvedFrame], max_rotation: float = DEFAULT_MAX_ROTATION
                  ) -> Tuple[List[SolvedFrame], List[SolvedFrame]]:
    """(aligned, rotated): frames turned more than `max_rotation` degrees (modulo 180, so a
    meridian flip doesn't count) from the main rotation. Rotated frames are still registered
    and stacked -- they add signal -- but stay out of the canvas geometry, so a few of them
    can't blow the canvas up into mostly-empty corners."""
    if not frames:
        return [], []
    main = majority_rotation(frames)
    aligned, rotated = [], []
    for f in frames:
        (rotated if rotation_difference(frame_rotation(f), main) > max_rotation else aligned).append(f)
    return aligned, rotated


def rotation_allowance(max_rotation: float, width: float = 1.5, height: float = 1.0) -> dict:
    """What frames turned up to `max_rotation` degrees do to a WxH frame's canvas:
    'canvas_growth' -- union of the frame and its turned copy, as a multiple of one frame
    (roughly how much larger each registered image gets) -- and 'min_overlap', the area
    they still share (the intersection canvas). `max_canvas_area: auto` is
    DITHER_ALLOWANCE x canvas_growth."""
    t = math.radians(abs(float(max_rotation)) % 180.0)
    t = min(t, math.pi - t)
    w, h = float(width), float(height)
    bw, bh = w * math.cos(t) + h * math.sin(t), w * math.sin(t) + h * math.cos(t)
    corners = np.array([[-w, -h], [w, -h], [w, h], [-w, h]]) / 2.0
    rot = np.array([[math.cos(t), -math.sin(t)], [math.sin(t), math.cos(t)]])
    growth = max(bw, w) * max(bh, h) / (w * h)
    overlap = overlap_fraction(corners, corners @ rot.T)
    return {"max_rotation": float(max_rotation), "canvas_growth": round(growth, 3),
            "min_overlap": round(overlap, 3), "max_canvas_area": round(DITHER_ALLOWANCE * growth, 2)}


def disjoint_frames(frames: Sequence[SolvedFrame], orientation: SolvedFrame) -> List[SolvedFrame]:
    """Frames that don't overlap the main group at all: their footprint shares no sky
    with the footprint of the frame closest to the median centre. Such a frame can't be
    registered onto the others (no stars in common). Only a minority counts -- when half
    or more are apart, it's a mosaic of separate panels, and nothing is dropped."""
    if len(frames) < 3:
        return []
    base, polygons = frame_footprints(frames, orientation)
    centers = np.array([poly.mean(axis=0) for poly in polygons])
    core = polygons[int(np.argmin(np.hypot(*(centers - np.median(centers, axis=0)).T)))]
    apart = [f for f, poly in zip(frames, polygons) if overlap_fraction(core, poly) <= 0.0]
    return apart if len(apart) * 2 < len(frames) else []


def _box(polygons: Sequence[np.ndarray]) -> Tuple[float, float, float, float]:
    pts = np.vstack(polygons)
    return float(pts[:, 0].min()), float(pts[:, 1].min()), float(pts[:, 0].max()), float(pts[:, 1].max())


def check_canvas(
    frames: Sequence[SolvedFrame],
    orientation: SolvedFrame,
    max_area_ratio: float = 1.3,
    far_offset: float = 0.1,
) -> dict:
    """Is the union canvas too large, and which frames make it so?

    A frame stands out when its centre is more than `far_offset` x its shorter side
    from the median centre of all frames (so the majority defines where the target
    is; dithering and small pointing differences stay well inside that). Rotation
    doesn't make a frame stand out: frames turned beyond registration.max_rotation
    are kept out of the canvas before this (split_rotated) and are always stacked.
    The canvas is "too large" when its area exceeds `max_area_ratio` x one frame's.
    Only proposes leaving frames out when fewer than half stand out -- an even split
    is a mosaic or two equal sessions, not a few strays.
    """
    base, polygons = frame_footprints(frames, orientation)
    centers = np.array([poly.mean(axis=0) for poly in polygons])
    median = np.median(centers, axis=0)
    base_scale = math.sqrt(abs(np.linalg.det(np.asarray(base.wcs.cd, dtype=float))))
    main = majority_rotation(frames)
    offset_idx = []
    for i, (f, c) in enumerate(zip(frames, centers)):
        scale = _pixel_scale(f) / base_scale
        if float(np.hypot(*(c - median))) > far_offset * min(f.width, f.height) * scale:
            offset_idx.append(i)
    far_idx = sorted(offset_idx)
    if len(far_idx) * 2 >= len(frames):
        far_idx = []
    frame_area = float(orientation.width * orientation.height)

    def size(polys):
        x0, y0, x1, y1 = _box(polys)
        return int(round(x1 - x0)), int(round(y1 - y0))

    w, h = size(polygons)
    far_set = set(far_idx)
    kept = [poly for i, poly in enumerate(polygons) if i not in far_set]
    kw, kh = size(kept) if kept else (w, h)
    ratio = w * h / frame_area
    return {
        "size": [w, h], "ratio": round(ratio, 2), "too_large": ratio > max_area_ratio,
        "max_area_ratio": max_area_ratio, "far_offset": far_offset, "n_frames": len(frames),
        "far": [frames[i] for i in far_idx], "far_index": far_idx,
        "n_offset": len(far_idx),
        "main_rotation": round(main, 1),
        "size_without_far": [kw, kh], "ratio_without_far": round(kw * kh / frame_area, 2),
        "_base": base, "_polygons": polygons, "_frames": list(frames),
    }


def outlines_on(base: WCS, frames: Sequence[SolvedFrame]) -> List[np.ndarray]:
    """Each frame's outline on `base` (e.g. a check's "_base"), as (N, 2) x/y pixel arrays."""
    out = []
    for f in frames:
        outline = frame_outline_pixels(f.width, f.height)
        ra, dec = f.wcs.pixel_to_world_values(outline[:, 0], outline[:, 1])
        out.append(np.column_stack(base.world_to_pixel_values(ra, dec)))
    return out


def representative_frames(frames: Sequence[SolvedFrame], polygons: Sequence[np.ndarray],
                          limit: int = 4) -> List[SolvedFrame]:
    """One frame per pointing: frames grouped by where they're centred (to a tenth of a
    frame) and how they're turned (to 5 degrees); the middle frame of each of the
    `limit` largest groups. Enough to show what the sky under every outline looks like
    without reading every frame."""
    groups = {}
    for f, poly in zip(frames, polygons):
        c = poly.mean(axis=0)
        step = 0.1 * min(f.width, f.height)
        key = (int(round(c[0] / step)), int(round(c[1] / step)), int(round(frame_rotation(f) % 180 / 5.0)) % 36)
        groups.setdefault(key, []).append(f)
    biggest = sorted(groups.values(), key=len, reverse=True)[:limit]
    return [g[len(g) // 2] for g in biggest]


def sky_background(frames: Sequence[SolvedFrame], base: WCS, box: Tuple[float, float, float, float],
                   width_px: int = 900) -> np.ndarray:
    """RGBA uint8 image of `box` (x0, y0, x1, y1 in `base` pixels; row 0 at y0) with each
    frame's picture, stretched, where it lies on the sky; transparent elsewhere, overlaps
    averaged. Each frame is read once and downsampled (skystack.mosaic.thumbnail)."""
    from skystack.mosaic import thumbnail
    x0, y0, x1, y1 = box
    height_px = max(1, int(round(width_px * (y1 - y0) / (x1 - x0))))
    gx = x0 + (np.arange(width_px) + 0.5) * (x1 - x0) / width_px
    gy = y0 + (np.arange(height_px) + 0.5) * (y1 - y0) / height_px
    X, Y = np.meshgrid(gx, gy)
    ra, dec = base.pixel_to_world_values(X.ravel(), Y.ravel())
    total = np.zeros(X.size, np.float32)
    count = np.zeros(X.size, np.float32)
    for f in frames:
        try:
            img, k = thumbnail(f.path)
        except Exception as e:   # unreadable: that frame just isn't drawn
            logger.warning("No sky preview from %s: %s", Path(f.path).name, e)
            continue
        px, py = f.wcs.world_to_pixel_values(ra, dec)
        ok = np.isfinite(px) & np.isfinite(py)
        u = np.full(X.size, -1, np.int64)
        v = np.full(X.size, -1, np.int64)
        u[ok] = np.floor((px[ok] + 0.5) / k).astype(np.int64)
        v[ok] = np.floor((py[ok] + 0.5) / k).astype(np.int64)
        inside = ok & (u >= 0) & (v >= 0) & (u < img.shape[1]) & (v < img.shape[0])
        total[inside] += img[v[inside], u[inside]]
        count[inside] += 1
    gray = np.where(count > 0, total / np.maximum(count, 1), 0).astype(np.uint8)
    rgba = np.zeros((X.size, 4), np.uint8)
    rgba[:, 0] = rgba[:, 1] = rgba[:, 2] = gray
    rgba[:, 3] = np.where(count > 0, 255, 0)
    return rgba.reshape(height_px, width_px, 4)


def plot_footprints(check: dict, out_path: Path, without_far: bool = False,
                    rotated: Sequence[SolvedFrame] = (), sky: Optional[np.ndarray] = None,
                    sky_box: Optional[Tuple[float, float, float, float]] = None) -> Path:
    """PNG of the frame footprints: each frame's outline, the far ones in red, and the
    canvas they make (dashed). With without_far, the far frames are left out and the
    full canvas is drawn faintly (dotted) for comparison. `rotated` frames (kept out of
    the canvas) are outlined in orange, so frames the canvas cuts off show. `sky`
    (sky_background over sky_box, in base pixels) is drawn underneath."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    base, polygons, far = check["_base"], check["_polygons"], set(check["far_index"])
    turned = outlines_on(base, rotated) if rotated else []
    arcmin = math.sqrt(abs(np.linalg.det(np.asarray(base.wcs.cd, dtype=float)))) * 60.0
    x0, y0, x1, y1 = _box(polygons)
    cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0

    def to_arcmin(box):
        bx0, by0, bx1, by1 = box
        return [(bx0 - cx) * arcmin, (by0 - cy) * arcmin, (bx1 - cx) * arcmin, (by1 - cy) * arcmin]

    fig, ax = plt.subplots(figsize=(6.4, 4.8), dpi=110)
    fig.patch.set_facecolor("white")
    if sky is not None and sky_box is not None:
        ex = to_arcmin(sky_box)
        ax.set_facecolor("#111111")
        ax.imshow(sky, extent=[ex[0], ex[2], ex[1], ex[3]], origin="lower", interpolation="bilinear", zorder=0)
    on_sky = sky is not None
    for i, poly in enumerate(polygons):
        if without_far and i in far:
            continue
        closed = np.vstack([poly, poly[:1]])
        x, y = (closed[:, 0] - cx) * arcmin, (closed[:, 1] - cy) * arcmin
        if i in far:
            ax.fill(x, y, color="#d62728", alpha=min(0.08, 0.6 / len(far)), lw=0)
            ax.plot(x, y, color="#ff4d4d" if on_sky else "#d62728", lw=1.3, zorder=3)
        else:   # light fills add up, so where most frames overlap reads darker
            if not on_sky:
                ax.fill(x, y, color="#2f6db3", alpha=min(0.25, 2.0 / len(polygons)), lw=0, zorder=1)
            ax.plot(x, y, color="#5fa8ff" if on_sky else "#2f6db3", lw=0.7, alpha=0.5 if on_sky else 0.35,
                    zorder=2)
    for poly in turned:
        closed = np.vstack([poly, poly[:1]])
        ax.plot((closed[:, 0] - cx) * arcmin, (closed[:, 1] - cy) * arcmin, color="#ff9f1a", lw=1.0,
                ls="-.", alpha=0.8, zorder=3)

    edge = "#f0f0f0" if on_sky else "#222222"

    def rect(box, **style):
        bx0, by0, bx1, by1 = box
        ax.plot([bx0, bx1, bx1, bx0, bx0], [by0, by0, by1, by1, by0], **style)

    full = to_arcmin((x0, y0, x1, y1))
    n_far = len(far)
    if without_far:
        kept = [poly for i, poly in enumerate(polygons) if i not in far]
        rect(full, color="#888888", lw=0.8, ls=":", zorder=1)
        rect(to_arcmin(_box(kept)), color=edge, lw=1.2, ls="--", zorder=4)
        w, h = check["size_without_far"]
        title = (f"Without the {n_far} far frame{'s' if n_far != 1 else ''}: {w} x {h} px, "
                 f"{check['ratio_without_far']:g}x one frame")
    else:
        rect(full, color=edge, lw=1.2, ls="--", zorder=4)
        w, h = check["size"]
        title = (f"All {len(polygons)} frames: {w} x {h} px, {check['ratio']:g}x one frame"
                 + (f" ({n_far} far, in red)" if n_far else ""))
    if turned:
        title += f"\n{len(turned)} rotated frame{'s' if len(turned) != 1 else ''} (orange): stacked, outside the canvas"
    ax.set_title(title, fontsize=9.5)
    ax.set_xlabel("x offset (arcmin)", fontsize=8.5)
    ax.set_ylabel("y offset (arcmin)", fontsize=8.5)
    ax.tick_params(labelsize=8)
    ax.set_aspect("equal")
    shown = to_arcmin(_box(list(polygons) + turned))
    pad = 0.04 * max(shown[2] - shown[0], shown[3] - shown[1])
    ax.set_xlim(shown[0] - pad, shown[2] + pad)
    ax.set_ylim(shown[1] - pad, shown[3] + pad)
    ax.grid(True, lw=0.3, alpha=0.25 if on_sky else 0.4)
    fig.tight_layout()
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path)
    plt.close(fig)
    return out_path


def build_canvas(
    frames: Sequence[SolvedFrame],
    orientation: SolvedFrame,
    mode: str = "union",
    grid_step: int = 16,
) -> Canvas:
    """Build the canvas covering `frames`.

    The canvas uses `orientation`'s pixel scale and rotation (so a session
    shot at one rotation gets a canvas no bigger than it needs), turned so
    north is "up-ish" whichever side of the meridian that frame was taken
    on (canonical_cd), centred on the mean centre of all frames.
    """
    if mode not in CANVAS_MODES:
        raise ValueError(f"Unknown canvas mode {mode!r}; use one of {CANVAS_MODES}")
    if not frames:
        raise ValueError("No solved frames to build a canvas from")

    base, polygons = frame_footprints(frames, orientation)

    # Outer pixel edges, in base-canvas pixel coordinates
    xmin, ymin, xmax, ymax = _box(polygons)

    if mode == "union":
        x0, y0, x1, y1 = xmin, ymin, xmax, ymax
    else:
        # Coverage count at the centre of each coarse cell
        gx = np.arange(xmin + grid_step / 2.0, xmax, grid_step)
        gy = np.arange(ymin + grid_step / 2.0, ymax, grid_step)
        GX, GY = np.meshgrid(gx, gy)
        pts = np.column_stack([GX.ravel(), GY.ravel()])
        coverage = np.zeros(pts.shape[0], dtype=int)
        for poly in polygons:
            coverage += MplPath(poly).contains_points(pts)
        rect = largest_rectangle(coverage.reshape(GX.shape) >= len(frames))
        if rect is None:
            raise ValueError(
                "The frames have no area in common; use canvas mode 'union' "
                "or pick a reference frame explicitly."
            )
        r0, c0, r1, c1 = rect
        x0, y0 = xmin + c0 * grid_step, ymin + r0 * grid_step
        x1, y1 = xmin + c1 * grid_step, ymin + r1 * grid_step

    # Canvas pixel 0 is centred half a pixel inside the outer edge x0.
    # Base pixel p (0-based) sits at 1-based crpix 1 + p, so the new crpix
    # (where crval lands) is 1 + (0 - (x0 + 0.5)).
    canvas_wcs = base.deepcopy()
    canvas_wcs.wcs.crpix = [0.5 - x0, 0.5 - y0]
    width, height = int(round(x1 - x0)), int(round(y1 - y0))

    ref_area = orientation.width * orientation.height
    logger.info(
        "Canvas (%s) is %dx%d px, %.2fx the area of one frame",
        mode, width, height, width * height / ref_area,
    )
    return Canvas(canvas_wcs, width, height, mode, len(frames))


# ---------------------------------------------------------------------------
# Reference image rendering
# ---------------------------------------------------------------------------

def resample_to_canvas(
    data: np.ndarray,
    source_wcs: WCS,
    canvas: Canvas,
    sample_step: int = 32,
    chunk_rows: int = 512,
) -> np.ndarray:
    """Resample a 2D frame onto the canvas (bilinear, zeros outside).

    The exact WCS mapping is only evaluated on a coarse grid (every
    `sample_step` pixels) and interpolated in between -- both projections
    are smooth, so this is effectively exact and orders of magnitude faster
    than transforming tens of millions of pixels through astropy.
    """
    H, W = canvas.height, canvas.width
    cy = np.arange(0, H + sample_step, sample_step, dtype=float)
    cx = np.arange(0, W + sample_step, sample_step, dtype=float)
    CX, CY = np.meshgrid(cx, cy)
    ra, dec = canvas.wcs.pixel_to_world_values(CX, CY)
    SX, SY = source_wcs.world_to_pixel_values(ra, dec)
    SX, SY = SX.astype(np.float32), SY.astype(np.float32)

    out = np.zeros((H, W), dtype=np.float32)
    cols = (np.arange(W, dtype=np.float32) / sample_step)
    for r0 in range(0, H, chunk_rows):
        r1 = min(H, r0 + chunk_rows)
        rows = (np.arange(r0, r1, dtype=np.float32) / sample_step)
        RR, CC = np.meshgrid(rows, cols, indexing="ij")
        sx = map_coordinates(SX, [RR, CC], order=1, mode="nearest")
        sy = map_coordinates(SY, [RR, CC], order=1, mode="nearest")
        out[r0:r1] = map_coordinates(data, [sy, sx], order=1, mode="constant", cval=0.0)
    return out


def write_reference(
    data: np.ndarray,
    canvas: Canvas,
    out_path: Path,
    extra_keywords: Optional[dict] = None,
) -> Path:
    """Write the reference as XISF so PixInsight reads it in the same row
    order as the calibrated XISF lights it will be matched against."""
    from xisf import XISF

    keywords = {}
    for card in canvas.wcs.to_header().cards:
        keywords[card.keyword] = [{"value": str(card.value), "comment": str(card.comment)}]
    keywords["NAXIS1"] = [{"value": str(canvas.width), "comment": ""}]
    keywords["NAXIS2"] = [{"value": str(canvas.height), "comment": ""}]
    for k, v in (extra_keywords or {}).items():
        if v is not None:
            keywords[k] = [{"value": str(v), "comment": ""}]
    keywords["SSCANVAS"] = [{"value": canvas.mode, "comment": "SkyStack registration canvas mode"}]

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    XISF.write(
        str(out_path),
        np.atleast_3d(np.ascontiguousarray(data, dtype=np.float32)),
        creator_app="SkyStack",
        image_metadata={"FITSKeywords": keywords},
        xisf_metadata={},
        codec=None,
        shuffle=True,
    )
    return out_path


def render_reference(
    source: SolvedFrame,
    canvas: Canvas,
    out_path: Path,
    extra_keywords: Optional[dict] = None,
) -> Path:
    from QuickBlink import load_image

    data = load_image(source.path)
    if data.ndim == 3:
        data = data.mean(axis=2)
    resampled = resample_to_canvas(data, source.wcs, canvas)
    out = write_reference(resampled, canvas, out_path, extra_keywords)

    meta_path = Path(out_path).with_suffix(".json")
    meta_path.write_text(json.dumps({**canvas.to_dict(), "source_frame": str(source.path)}, indent=2))
    logger.info("Wrote registration reference %s", out)
    return out
