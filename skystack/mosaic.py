"""Mosaic projects: targets that are panels of one mosaic, grouped by name, and where
each panel lies on the sky.

A target is a panel when its name ends in "Panel <n>" ("IC 434 Panel 3",
"Lagoon Mosaic panel 1", "Ursa Major Mosaic Panel 4"). Panels with the same name
before that form one project, named "<name> Mosaic". A name with anything after
the number ("Lagoon Mosaic panel 1 WRONG FRAMING") is not a panel.

A panel's footprint comes from the header of one of its frames: the WCS N.I.N.A.
writes (CRVAL/CD), or without one, RA/DEC + OBJCTROT and the pixel scale from
XPIXSZ/FOCALLEN. The same frame, stretched and warped onto that footprint, is the
panel's sky preview on the project's map (render_background).
"""
from __future__ import annotations

import math
import os
import re
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Tuple

PANEL_RE = re.compile(r"^\s*(?P<base>.*?)[\s_-]*panel[\s_-]*(?P<n>\d+)\s*$", re.IGNORECASE)
PROJECT_SUFFIX = " Mosaic"
FITS_EXT = (".fits", ".fit", ".fts")


def panel_of(name: str) -> Optional[Tuple[str, int]]:
    """(project name, panel number) for a panel target, else None."""
    m = PANEL_RE.match(name)
    if not m or not m.group("base"):
        return None
    base = re.sub(r"[\s_-]*mosaic$", "", m.group("base").strip(), flags=re.IGNORECASE).strip()
    if not base:
        return None
    return base + PROJECT_SUFFIX, int(m.group("n"))


def group_projects(names: Iterable[str]) -> Dict[str, List[str]]:
    """{project: [panel targets, by panel number]}. Projects are case-insensitive on
    the base name; a "project" of one panel is kept (the others may not be shot yet)."""
    found: Dict[str, List[Tuple[int, str]]] = {}
    display: Dict[str, str] = {}
    for name in names:
        p = panel_of(name)
        if p is None:
            continue
        key = p[0].lower()
        display.setdefault(key, p[0])
        found.setdefault(key, []).append((p[1], name))
    return {display[k]: [n for _, n in sorted(v)] for k, v in found.items()}


# ---------------------------------------------------------------------------
# Footprints
# ---------------------------------------------------------------------------

def _num(h: Mapping, key: str) -> Optional[float]:
    v = h.get(key)
    try:
        return float(v) if v is not None and v != "" else None
    except (TypeError, ValueError):
        return None


def footprint_from_header(h: Mapping) -> Optional[dict]:
    """{"ra", "dec", "corners", "width", "height" (deg), "size": (nx, ny)} or None. The corners
    are (ra, dec) of the pixel corners (0, 0), (nx, 0), (nx, ny), (0, ny), in that order."""
    nx, ny = _num(h, "NAXIS1"), _num(h, "NAXIS2")
    if not nx or not ny:
        return None
    pix = [(0.5, 0.5), (nx + 0.5, 0.5), (nx + 0.5, ny + 0.5), (0.5, ny + 0.5)]
    if str(h.get("CTYPE1", "")).startswith("RA---") and _num(h, "CRVAL1") is not None:
        try:
            from astropy.wcs import WCS
            w = WCS({k: h[k] for k in h if k not in ("COMMENT", "HISTORY", "")}, naxis=2)
            corners = [tuple(map(float, w.all_pix2world([[x, y]], 1)[0])) for x, y in pix]
            ra, dec = map(float, w.all_pix2world([[(nx + 1) / 2, (ny + 1) / 2]], 1)[0])
            scale = abs(float(w.proj_plane_pixel_scales()[0].value))
            return {"ra": ra % 360, "dec": dec, "corners": corners, "width": nx * scale, "height": ny * scale,
                    "size": (int(nx), int(ny))}
        except Exception:
            pass   # fall back to the pointing below
    ra, dec = _num(h, "RA"), _num(h, "DEC")
    if ra is None or dec is None:
        ra, dec = _sexagesimal(h.get("OBJCTRA"), 15.0), _sexagesimal(h.get("OBJCTDEC"), 1.0)
    pixsz, focal = _num(h, "XPIXSZ"), _num(h, "FOCALLEN")
    if ra is None or dec is None or not pixsz or not focal:
        return None
    scale = pixsz * (_num(h, "XBINNING") or 1.0) / focal * 206.265 / 3600.0   # deg / pixel
    w, hgt = nx * scale, ny * scale
    pa = math.radians(_num(h, "OBJCTROT") or 0.0)   # sky position angle, east of north
    corners = []
    # the pixel corners in the order above, assuming the usual orientation (x to the west, y
    # to the north at position angle 0), as offsets on the sky (east, north) turned by the angle
    for sx, sy in ((1, -1), (-1, -1), (-1, 1), (1, 1)):
        e, n = sx * w / 2, sy * hgt / 2
        de = e * math.cos(pa) + n * math.sin(pa)
        dn = -e * math.sin(pa) + n * math.cos(pa)
        corners.append(_from_tangent(ra, dec, de, dn))
    return {"ra": ra % 360, "dec": dec, "corners": corners, "width": w, "height": hgt,
            "size": (int(nx), int(ny))}


def _sexagesimal(v, unit: float) -> Optional[float]:
    if v is None:
        return None
    parts = re.split(r"[\s:]+", str(v).strip())
    try:
        sign = -1.0 if parts[0].startswith("-") else 1.0
        d = [abs(float(p)) for p in parts if p not in ("", "+", "-")]
    except ValueError:
        return None
    if not d:
        return None
    val = d[0] + (d[1] if len(d) > 1 else 0) / 60 + (d[2] if len(d) > 2 else 0) / 3600
    return sign * val * unit


def read_header(path: Path) -> dict:
    """FITS keywords of a FITS or XISF image (an XISF's NAXIS1/2 from its geometry)."""
    if str(path).lower().endswith(".xisf"):
        from xisf import XISF
        meta = XISF(str(path)).get_images_metadata()[0]
        h: Dict[str, object] = {}
        for k, v in (meta.get("FITSKeywords") or {}).items():
            val = v[0].get("value") if v else None
            if isinstance(val, str):
                val = val.strip().strip("'").strip()
                try:
                    val = float(val)
                except ValueError:
                    pass
            h[k] = val
        h["NAXIS1"], h["NAXIS2"] = meta["geometry"][:2]
        return h
    from astropy.io import fits
    return dict(fits.getheader(path))


FILTER_RE = re.compile(r"^LIGHT_([^_]+)_", re.IGNORECASE)
FILTER_PREFERENCE = ["H", "Ha", "L", "O", "OIII", "S", "SII", "R", "G", "B"]


def frame_filter(path: Path) -> Optional[str]:
    """The filter in a N.I.N.A. light's name (LIGHT_<filter>_...), else None."""
    m = FILTER_RE.match(Path(path).name)
    return m.group(1) if m else None


def raw_stem(path: Path) -> str:
    """The raw light's stem a frame came from (calibrated: <raw stem>__<night>_c)."""
    return Path(path).stem.split("__")[0]


def panel_frames(light_dir: Path, calibrated_dir: Optional[Path] = None) -> Tuple[List[Path], List[Path]]:
    """(calibrated frames, raw lights) of a panel, sorted."""
    cal: List[Path] = []
    d = Path(calibrated_dir) if calibrated_dir else None
    if d is not None and d.is_dir():
        cal = sorted(f for f in d.iterdir() if f.suffix.lower() in (".xisf", *FITS_EXT))
    raw: List[Path] = []
    if Path(light_dir).is_dir():
        for root, dirs, files in os.walk(light_dir):
            raw += [Path(root) / f for f in files if f.lower().endswith(FITS_EXT)]
    return cal, sorted(raw)


def default_filter(filters_per_panel: Iterable[Iterable[str]]) -> Optional[str]:
    """The filter the most panels have (ties: by FILTER_PREFERENCE, then name)."""
    counts: Dict[str, int] = {}
    for fs in filters_per_panel:
        for f in set(fs):
            counts[f] = counts.get(f, 0) + 1
    if not counts:
        return None
    rank = {f.lower(): i for i, f in enumerate(FILTER_PREFERENCE)}
    return min(counts, key=lambda f: (-counts[f], rank.get(f.lower(), len(rank)), f))


def choose_frame(cal: List[Path], raw: List[Path], filt: Optional[str] = None,
                 scores: Optional[Mapping[str, float]] = None) -> List[Path]:
    """Frames to try for a panel's preview, best first: calibrated before raw (no dust
    donuts or vignetting), the chosen filter before others; within those, the most
    stars when measured (trailed or clouded frames have few), else the middle frame
    of the night rather than the first (often taken before things settled)."""
    out: List[Path] = []
    for group in (cal, raw):
        for want in ((filt,) if filt else ()) + (None,):
            pool = [f for f in group if want is None or (frame_filter(f) or "").lower() == want.lower()]
            if not pool:
                continue
            if scores and any(raw_stem(f) in scores for f in pool):
                pool = sorted(pool, key=lambda f: -(scores.get(raw_stem(f)) or 0))
            else:
                mid = len(pool) // 2
                pool = [f for _, f in sorted(enumerate(pool), key=lambda e: abs(e[0] - mid))]
            out += [f for f in pool[:3] if f not in out]
    return out


def footprint(light_dir: Path, calibrated_dir: Optional[Path] = None, filt: Optional[str] = None,
              scores: Optional[Mapping[str, float]] = None) -> Optional[dict]:
    """The panel's footprint, read from the frame its preview shows (choose_frame), so
    the outline and the picture always agree. "path" is that frame."""
    cal, raw = panel_frames(light_dir, calibrated_dir)
    for f in choose_frame(cal, raw, filt, scores):
        try:
            fp = footprint_from_header(read_header(f))
        except Exception:
            fp = None
        if fp:
            fp["path"] = str(f)
            fp["filter"] = frame_filter(f)
            return fp
    return None


# ---------------------------------------------------------------------------
# Projection for drawing: gnomonic around the mosaic's centre
# ---------------------------------------------------------------------------

def to_tangent(ra0: float, dec0: float, ra: float, dec: float) -> Tuple[float, float]:
    """(east, north) offset in degrees of (ra, dec) from (ra0, dec0)."""
    a0, d0, a, d = map(math.radians, (ra0, dec0, ra, dec))
    cosc = math.sin(d0) * math.sin(d) + math.cos(d0) * math.cos(d) * math.cos(a - a0)
    x = math.cos(d) * math.sin(a - a0) / cosc
    y = (math.cos(d0) * math.sin(d) - math.sin(d0) * math.cos(d) * math.cos(a - a0)) / cosc
    return math.degrees(x), math.degrees(y)


def _from_tangent(ra0: float, dec0: float, x: float, y: float) -> Tuple[float, float]:
    a0, d0 = math.radians(ra0), math.radians(dec0)
    x, y = math.radians(x), math.radians(y)
    rho = math.hypot(x, y)
    if rho == 0:
        return ra0, dec0
    c = math.atan(rho)
    dec = math.asin(math.cos(c) * math.sin(d0) + y * math.sin(c) * math.cos(d0) / rho)
    ra = a0 + math.atan2(x * math.sin(c), rho * math.cos(d0) * math.cos(c) - y * math.sin(d0) * math.sin(c))
    return math.degrees(ra) % 360, math.degrees(dec)


def layout(footprints: Mapping[str, Optional[dict]]) -> Tuple[Optional[Tuple[float, float]], Dict[str, dict]]:
    """Centre (ra, dec) and, for each panel with a footprint, its centre and corners as
    (east, north) degrees from that centre. Panels without one are left out."""
    known = {k: f for k, f in footprints.items() if f}
    if not known:
        return None, {}
    # mean of unit vectors, so panels either side of RA 0 average correctly
    xs = ys = zs = 0.0
    for f in known.values():
        a, d = math.radians(f["ra"]), math.radians(f["dec"])
        xs += math.cos(d) * math.cos(a)
        ys += math.cos(d) * math.sin(a)
        zs += math.sin(d)
    ra0 = math.degrees(math.atan2(ys, xs)) % 360
    dec0 = math.degrees(math.atan2(zs, math.hypot(xs, ys)))
    out = {}
    for k, f in known.items():
        out[k] = {"center": to_tangent(ra0, dec0, f["ra"], f["dec"]),
                  "corners": [to_tangent(ra0, dec0, a, d) for a, d in f["corners"]]}
    return (ra0, dec0), out


def format_ra(ra: float) -> str:
    h = (ra % 360) / 15
    return f"{int(h):02d}h {int(h * 60 % 60):02d}m"


def format_dec(dec: float) -> str:
    s = "-" if dec < 0 else "+"
    d = abs(dec)
    return f"{s}{int(d):02d}° {int(d * 60 % 60):02d}′"


# ---------------------------------------------------------------------------
# Sky preview: each panel's own light, stretched and warped onto its outline
# ---------------------------------------------------------------------------

THUMB_SIZE = 800   # longest side of a panel's thumbnail, px


def stretch(data, target_background: float = 0.25, shadows_clip: float = -2.8):
    """AutoSTF-like stretch of a mono image to 0..255 (uint8): shadows clipped a few
    deviations below the median, the median lifted to target_background."""
    import numpy as np
    x = np.asarray(data, dtype=np.float32)
    ok = np.isfinite(x) & (x != 0)
    if not ok.any():
        return np.zeros(x.shape, np.uint8)
    lo, hi = float(np.min(x[ok])), float(np.percentile(x[ok], 99.98))
    if hi <= lo:
        return np.zeros(x.shape, np.uint8)
    x = np.clip((np.where(ok, x, lo) - lo) / (hi - lo), 0, 1)
    sample = x[ok][:: max(1, int(ok.sum()) // 200_000)]
    med = float(np.median(sample))
    mad = float(np.median(np.abs(sample - med))) * 1.4826
    c0 = min(max(med + shadows_clip * mad, 0.0), 0.99)
    x = np.clip((x - c0) / (1 - c0), 0, 1)
    m_in = (med - c0) / (1 - c0)
    # midtones balance that puts m_in at target_background (the MTF is its own inverse)
    t = target_background
    m = (t - 1) * m_in / ((2 * t - 1) * m_in - t) if 0 < m_in < 1 else 0.5
    y = (m - 1) * x / ((2 * m - 1) * x - m)
    return (np.clip(y, 0, 1) * 255).astype(np.uint8)


def thumbnail(path: Path, max_size: int = THUMB_SIZE):
    """(stretched uint8 thumbnail, factor): the light block-averaged by `factor` so its
    longest side is about max_size, then stretched. Colour/Bayer data is averaged to mono."""
    import numpy as np
    if str(path).lower().endswith(".xisf"):
        from xisf import XISF
        data = np.asarray(XISF.read(str(path)), dtype=np.float32).squeeze()   # (h, w[, channels])
        if data.ndim == 3:
            data = data.mean(axis=-1)
    else:
        from astropy.io import fits
        data = np.asarray(fits.getdata(path), dtype=np.float32).squeeze()
        if data.ndim == 3:   # colour planes first
            data = data.mean(axis=0)
    f = max(1, int(math.ceil(max(data.shape) / max_size)))
    h, w = (data.shape[0] // f) * f, (data.shape[1] // f) * f
    small = data[:h, :w].reshape(h // f, f, w // f, f).mean(axis=(1, 3))
    return stretch(small), f


def cached_thumbnail(path: Path, cache_dir: Path, max_size: int = THUMB_SIZE):
    """thumbnail(), kept as a PNG in cache_dir (named by the light's path, size and time)."""
    import hashlib
    import numpy as np
    from PIL import Image
    path = Path(path)
    st = path.stat()
    key = hashlib.sha1(f"{path.resolve()}|{st.st_size}|{st.st_mtime_ns}|{max_size}".encode()).hexdigest()[:20]
    png = Path(cache_dir) / f"{key}.png"
    meta = png.with_suffix(".factor")
    if png.exists() and meta.exists():
        try:
            return np.asarray(Image.open(png).convert("L")), int(meta.read_text())
        except (OSError, ValueError):
            pass
    img, f = thumbnail(path, max_size)
    try:
        png.parent.mkdir(parents=True, exist_ok=True)
        Image.fromarray(img).save(png)
        meta.write_text(str(f))
    except OSError:
        pass   # only a cache
    return img, f


def homography(src, dst):
    """3x3 projective transform mapping the 4 points src onto the 4 points dst."""
    import numpy as np
    a, b = [], []
    for (x, y), (u, v) in zip(src, dst):
        a.append([x, y, 1, 0, 0, 0, -u * x, -u * y]); b.append(u)
        a.append([0, 0, 0, x, y, 1, -v * x, -v * y]); b.append(v)
    h = np.linalg.solve(np.array(a, float), np.array(b, float))
    return np.append(h, 1.0).reshape(3, 3)


def extent(placed: Mapping[str, dict], margin: float = 0.06) -> Tuple[float, float, float, float]:
    """(xmin, xmax, ymin, ymax) of the drawing, x being west (-east) so east is on the left."""
    xs = [-c[0] for p in placed.values() for c in p["corners"]]
    ys = [c[1] for p in placed.values() for c in p["corners"]]
    pad = margin * max(max(xs) - min(xs), max(ys) - min(ys))
    return min(xs) - pad, max(xs) + pad, min(ys) - pad, max(ys) + pad


def render_background(placed: Mapping[str, dict], images: Mapping[str, Tuple], sizes: Mapping[str, Tuple[int, int]],
                      box: Tuple[float, float, float, float], width_px: int = 1100):
    """RGBA uint8 image covering `box` (see extent; row 0 at the top), each panel's
    thumbnail warped onto its outline, transparent where there's no panel. Overlaps
    are averaged. images: {panel: (thumbnail, factor)}; sizes: {panel: (nx, ny)}."""
    import numpy as np
    xmin, xmax, ymin, ymax = box
    height_px = max(1, int(round(width_px * (ymax - ymin) / (xmax - xmin))))
    gx = xmin + (np.arange(width_px) + 0.5) * (xmax - xmin) / width_px
    gy = ymax - (np.arange(height_px) + 0.5) * (ymax - ymin) / height_px
    X, Y = np.meshgrid(gx, gy)
    pts = np.stack([X.ravel(), Y.ravel(), np.ones(X.size)])
    total = np.zeros(X.size, np.float32)
    count = np.zeros(X.size, np.float32)
    for name, p in placed.items():
        if name not in images or name not in sizes:
            continue
        img, f = images[name]
        nx, ny = sizes[name]
        # pixel corners (0,0) (nx,0) (nx,ny) (0,ny), in thumbnail pixels
        dst = [(0, 0), (nx / f, 0), (nx / f, ny / f), (0, ny / f)]
        H = homography([(-c[0], c[1]) for c in p["corners"]], dst)
        uvw = H @ pts
        u = np.floor(uvw[0] / uvw[2]).astype(np.int64)
        v = np.floor(uvw[1] / uvw[2]).astype(np.int64)
        inside = (u >= 0) & (v >= 0) & (u < img.shape[1]) & (v < img.shape[0])
        total[inside] += img[v[inside], u[inside]]
        count[inside] += 1
    gray = np.where(count > 0, total / np.maximum(count, 1), 0).astype(np.uint8)
    rgba = np.zeros((X.size, 4), np.uint8)
    rgba[:, 0] = rgba[:, 1] = rgba[:, 2] = gray
    rgba[:, 3] = np.where(count > 0, 255, 0)
    return rgba.reshape(height_px, width_px, 4)


def map_png(placed: Mapping[str, dict], box: Tuple[float, float, float, float], panels: Mapping[str, Tuple[str, str]],
            background=None, title: str = "", subtitle: str = "", legend: Iterable[Tuple[str, str]] = ()) -> bytes:
    """The mosaic map as a PNG to share: the sky (an RGBA image covering box, as
    render_background makes it) under each panel's outline, numbered. panels:
    {name: (label, colour)}. East is on the left, north up, as on the sky."""
    import io

    from matplotlib.figure import Figure

    xmin, xmax, ymin, ymax = box
    w_in = 9.0
    h_in = max(w_in * (ymax - ymin) / (xmax - xmin), 3.0)
    fig = Figure(figsize=(w_in, h_in + 1.1), dpi=140, facecolor="#0e1117")
    ax = fig.add_axes((0.0, 0.45 / (h_in + 1.1), 1.0, h_in / (h_in + 1.1)))
    ax.set_facecolor("#0e1117")
    if background is not None:
        ax.imshow(background, extent=(xmin, xmax, ymin, ymax), origin="upper", interpolation="bilinear")
    for name, p in placed.items():
        label, colour = panels.get(name, (name, "#d9a33a"))
        xs = [-c[0] for c in p["corners"]] + [-p["corners"][0][0]]
        ys = [c[1] for c in p["corners"]] + [p["corners"][0][1]]
        if background is None:
            ax.fill(xs, ys, color=colour, alpha=0.3, lw=0)
        ax.plot(xs, ys, color=colour, lw=2)
        ax.text(-p["center"][0], p["center"][1], label, color="white", fontsize=16, ha="center", va="center",
                fontweight="bold", bbox=dict(boxstyle="circle,pad=0.45", fc=colour, ec="white", alpha=0.6, lw=1.5))
    ax.set_xlim(xmin, xmax)
    ax.set_ylim(ymin, ymax)
    ax.set_aspect("equal")
    ax.axis("off")
    top = 1 - 0.12 / (h_in + 1.1)
    fig.text(0.02, top, title, color="white", fontsize=15, fontweight="bold", va="top")
    fig.text(0.98, top, "north ↑   ← east", color="#bbbbbb", fontsize=10, ha="right", va="top")
    if subtitle:
        fig.text(0.02, top - 0.3 / (h_in + 1.1), subtitle, color="#bbbbbb", fontsize=10, va="top")
    x = 0.02
    for label, colour in legend:
        fig.text(x, 0.15 / (h_in + 1.1), f"■ {label}", color=colour, fontsize=10, va="bottom")
        x += 0.03 + 0.0105 * len(label)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=fig.get_facecolor())
    return buf.getvalue()
