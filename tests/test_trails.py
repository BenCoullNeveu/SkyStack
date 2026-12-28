"""Satellite trails: found in a frame (even below the per-pixel noise), masked to 0, and
nothing else taken for one (stars, a nebula's edge, the frame's own edge)."""
import json
import math
from pathlib import Path

import numpy as np
import pytest
from astropy.io import fits

from skystack import trails as T

H, W, SKY, NOISE = 900, 1300, 0.01, 0.0005


def _frame(seed=0, stars=150):
    rng = np.random.default_rng(seed)
    img = rng.normal(SKY, NOISE, (H, W)).astype(np.float32)
    yy, xx = np.mgrid[0:H, 0:W]
    for _ in range(stars):
        x, y, a = rng.uniform(0, W), rng.uniform(0, H), rng.uniform(5, 200) * NOISE
        r = 2.5 if a < 50 * NOISE else 4.0
        sl = (slice(max(int(y) - 12, 0), int(y) + 12), slice(max(int(x) - 12, 0), int(x) + 12))
        img[sl] += a * np.exp(-((xx[sl] - x) ** 2 + (yy[sl] - y) ** 2) / (2 * r * r))
    return img


def _add_trail(img, x0, y0, x1, y1, level_sigma, half_width=1.5):
    yy, xx = np.mgrid[0:H, 0:W]
    d = np.array([x1 - x0, y1 - y0], float)
    L = np.linalg.norm(d)
    d /= L
    t = (xx - x0) * d[0] + (yy - y0) * d[1]
    dist = np.abs(-(xx - x0) * d[1] + (yy - y0) * d[0])
    img += (level_sigma * NOISE * np.exp(-dist ** 2 / (2 * half_width ** 2)) * ((t > 0) & (t < L))).astype(np.float32)
    return img


def _on_line(t, x0, y0, x1, y1, tol=4):
    d = np.array([t["x1"] - t["x0"], t["y1"] - t["y0"]])
    d /= np.linalg.norm(d)
    n = np.array([-d[1], d[0]])
    return all(abs((np.array(p, float) - np.array([t["x0"], t["y0"]])) @ n) < tol for p in ((x0, y0), (x1, y1)))


def test_a_trail_below_the_noise_is_found_and_masked():
    img = _add_trail(_frame(), 40, 820, 1250, 130, level_sigma=1.0)
    found = T.detect(img)
    assert len(found) == 1 and _on_line(found[0], 40, 820, 1250, 130)
    t = found[0]
    assert math.hypot(t["x1"] - t["x0"], t["y1"] - t["y0"]) > 0.85 * math.hypot(1210, 690)   # its whole length
    mask = T.mask_of(img.shape, found)
    yy, xx = np.mgrid[0:H, 0:W]
    near = np.abs(-(xx - 40) * 690 / 1392.7 - (yy - 820) * 1210 / 1392.7) < 4   # within 4 px of the trail
    inside = near & (xx > 100) & (xx < 1200)
    assert mask[inside].all()                       # the trail and its wings
    assert mask.mean() < 0.05                       # and not much else


def test_a_short_trail_is_followed_to_its_ends_only():
    img = _add_trail(_frame(1), 450, 300, 850, 600, level_sigma=2.0)   # a third of the frame
    (t,) = T.detect(img)
    assert not t["extended"]
    xs = sorted((t["x0"], t["x1"]))
    assert 450 - 80 <= xs[0] <= 450 + 20 and 850 - 20 <= xs[1] <= 850 + 80


def test_a_long_trail_is_masked_across_the_whole_frame_faint_stretches_included():
    # plain for 60% of the way, then far too faint to follow (0.3 sigma per pixel)
    img = _add_trail(_frame(11), 0, 150, 780, 600, level_sigma=2.0)
    img = _add_trail(img, 780, 600, 1299, 900, level_sigma=0.3)
    (t,) = T.detect(img)
    assert t["extended"] and _on_line(t, 0, 150, 1299, 900)
    mask = T.mask_of(img.shape, [t])
    assert mask[150, :6].any() and mask[895:, 1290:].any()          # edge to edge
    t = T.detect(img, {"full_length": 0})[0]
    assert max(t["x0"], t["x1"]) < 1000         # switched off: only the plain part


def test_a_bright_trail_too():
    img = _add_trail(_frame(2), 0, 100, 1299, 600, level_sigma=40.0)
    found = T.detect(img)
    assert len(found) == 1 and _on_line(found[0], 0, 100, 1299, 600)



def test_a_flashing_satellite_short_bright_pieces_along_one_line_is_found():
    img = _frame(13)
    x0, y0, x1, y1 = 40, 820, 1250, 130
    d = np.array([x1 - x0, y1 - y0], float) / math.hypot(x1 - x0, y1 - y0)
    opts = {"min_length": 0.25}   # 395 px: in chunks, as long as on a full-size frame
    for a, b in ((60, 220), (430, 590), (800, 960), (1150, 1310)):   # each shorter than a trail may be
        img = _add_trail(img, *(np.array([x0, y0]) + a * d), *(np.array([x0, y0]) + b * d), level_sigma=15.0)
    (t,) = T.detect(img, opts)
    assert _on_line(t, x0, y0, x1, y1) and t["extended"]
    one = _add_trail(_frame(13), *(np.array([x0, y0]) + 430 * d), *(np.array([x0, y0]) + 590 * d),
                     level_sigma=15.0)
    assert T.detect(one, opts) == []                              # one short piece alone: not a trail

@pytest.mark.parametrize("seed", [3, 4, 5])
def test_no_trail_in_stars_and_noise(seed):
    assert T.detect(_frame(seed, stars=400)) == []


def test_a_nebula_edge_or_the_frame_edge_is_not_a_trail():
    img = _frame(6)
    yy, xx = np.mgrid[0:H, 0:W]
    img += np.where(xx * 0.6 + yy > 700, 3 * NOISE, 0).astype(np.float32)        # a sharp, straight step
    img[:, :90] = 0                                                              # registration's empty canvas
    img[(yy - 0.3 * xx) > 700] = 0                                               # a rotated frame's edge
    assert T.detect(img) == []


def test_mask_frames_writes_masked_copies_once(tmp_path):
    from xisf import XISF

    trail = _add_trail(_frame(7), 40, 820, 1250, 130, level_sigma=3.0)
    a, b, c = tmp_path / "a_r.xisf", tmp_path / "b_r.xisf", tmp_path / "c_r.fits"
    XISF.write(str(a), trail[..., None], image_metadata={"FITSKeywords": {"FILTER": [{"value": "O", "comment": ""}]}})
    XISF.write(str(b), _frame(8)[..., None])
    fits.PrimaryHDU(trail, header=fits.Header({"FILTER": "O"})).writeto(c)
    work = tmp_path / "trails"
    opts = {**T.DEFAULTS, "workers": 1}
    mapping, report = T.mask_frames([a, b, c], work, opts)
    assert mapping[b] == b and mapping[a] == work / a.name and mapping[c] == work / c.name
    assert set(report["masked"]) == {a.name, c.name}
    masked = XISF.read(str(mapping[a]))[..., 0]
    meta = XISF(str(mapping[a])).get_images_metadata()[0]
    assert meta["FITSKeywords"]["FILTER"][0]["value"] == "O"          # the frame's header goes with it
    m = T.mask_of(trail.shape, report["masked"][a.name])
    assert (masked[m] == 0).all() and np.array_equal(masked[~m], trail[~m])
    assert np.array_equal(XISF.read(str(a))[..., 0], trail)            # the frame itself is untouched
    fm = fits.getdata(mapping[c])
    assert (fm[m] == 0).all() and fits.getheader(mapping[c])["FILTER"] == "O"
    cache = json.loads((work / T.CACHE).read_text())
    assert set(cache) == {str(a), str(b), str(c)}
    # nothing changed: nothing looked at again
    import skystack.trails as mod
    calls = []
    orig = mod.process
    mod.process = lambda *x, **k: calls.append(x) or orig(*x, **k)
    try:
        assert T.mask_frames([a, b, c], work, opts)[0] == mapping and not calls
    finally:
        mod.process = orig
    assert T.mask_frames([a, b], work, {**opts, "enabled": False}) == ({a: a, b: b}, {"enabled": False})


def test_stacking_uses_the_masked_copies_and_logs_them(tmp_path, monkeypatch):
    from skystack import pipeline as P

    paths = type("Paths", (), {"trails_dir": tmp_path / "trails"})()
    frames = [tmp_path / f"f{i}_r.fits" for i in range(3)]
    for f in frames:
        fits.PrimaryHDU(_frame(9)).writeto(f)
    fits.PrimaryHDU(_add_trail(_frame(10), 40, 820, 1250, 130, level_sigma=3.0)).writeto(frames[1], overwrite=True)
    group = {"name": "G", "files": list(frames), "weights": {f: 1.0 + i for i, f in enumerate(frames)}}
    P._mask_trails({"stacking": {"trail_masking": {"workers": 1}}}, paths, [group], {"trail_masking": True})
    assert group["source_files"] == frames
    assert group["files"] == [frames[0], tmp_path / "trails" / frames[1].name, frames[2]]
    assert group["weights"][group["files"][1]] == 2.0
    assert list(group["trails"]) == [frames[1].name]
    off = {"name": "G", "files": list(frames)}
    P._mask_trails({}, paths, [off], {"trail_masking": False})
    assert off["files"] == frames and "trails" not in off


def test_the_trail_image_shows_each_frame_with_its_trail(tmp_path):
    import cv2
    from skystack import ledger

    frame = tmp_path / "f1_r.fits"
    img = _add_trail(_frame(12), 40, 820, 1250, 130, level_sigma=3.0)
    fits.PrimaryHDU(img).writeto(frame)
    found = T.detect(img)
    log = tmp_path / "LOGS" / "stacks" / "20261202-120000_masterLight_X.json"
    log.parent.mkdir(parents=True)
    log.write_text(json.dumps({"target": "T", "filter": "O", "made": "2026-12-02T12:00:00", "frames": [
        {"registered": str(frame), "trails": found}, {"registered": str(tmp_path / "gone_r.fits")}]}))
    out = ledger.make_trail_image(log)
    assert out == log.with_name("20261202-120000_masterLight_X.trails.jpg")
    pic = cv2.imread(str(out))
    assert pic is not None and pic.shape[1] == 900
    red = (pic[..., 2].astype(int) - pic[..., 1] > 80) & (pic[..., 2] > 150)
    assert red.sum() > 500                                           # the band's two lines
    # a frame no longer there is left out; with none left, no image
    log.write_text(json.dumps({"frames": [{"registered": str(tmp_path / "gone_r.fits"), "trails": found}]}))
    assert ledger.make_trail_image(log) is None
