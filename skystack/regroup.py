"""Splitting and combining targets, with a log that undoes either.

Split: frames with a different framing (or nights, or filters) go to a target of their
own -- e.g. a re-framed field that registers onto less than a fifth of the old canvas.
Combine: one target's frames join another's -- an overlapping framing shot under another
name, or a client's data used for one of our own targets.

Every operation is written to <data_root>/regroup_log.json before anything moves, with
each frame's files (raw light, calibrated files) and where they went. Undo puts them
back -- also months later: it finds a frame's calibrated files by its frame key, so
recalibrated copies go back too, and files that arrived in the meantime stay where they
are. Moving changes no file contents.

    move  the frames leave the source target (split; combine of our own targets). Their
          registered/kept/rejected files (WORK/, rebuildable, registered against the old
          reference) are set aside in the source's WORK/regrouped/<op>/ and come back on undo.
          Their triage decisions and measurements go with them.
    copy  the source target keeps everything (default when the source is a client's:
          their data stays theirs, and new data they send still arrives there). Undo
          deletes the copies. Combining again copies only the frames not copied yet.

A combine that moves every frame also moves what's left of the source folder (masters,
logs, triage pages) to <data_root>/Regrouped/<op> <source>/, so it leaves the target
list; undo moves it back.

The masters already made from moved frames are not changed: stack the target again.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

LOG_FILE = "regroup_log.json"
ARCHIVE_DIR = "Regrouped"
ASIDE_DIR = "regrouped"        # WORK/regrouped/<op>/: registered files of frames that left
SPLIT, COMBINE = "split", "combine"
MOVE, COPY = "move", "copy"
_SESSION_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")


# ---------------------------------------------------------------------------
# The log
# ---------------------------------------------------------------------------

def _root(config: Mapping[str, Any]) -> Path:
    from skystack import layout

    root = layout.data_root(config)
    if root is None:
        raise RuntimeError("Splitting and combining targets needs data_root in config.yaml "
                           "(run `run_routine.py migrate-layout`)")
    return root


def log_path(config: Mapping[str, Any]) -> Path:
    return _root(config) / LOG_FILE


def load_log(config: Mapping[str, Any]) -> Dict[str, Any]:
    p = log_path(config)
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return {"operations": []}


def _save_log(config: Mapping[str, Any], log: Dict[str, Any]) -> None:
    p = log_path(config)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(log, indent=2, default=str), encoding="utf-8")
    tmp.replace(p)


def _put(config: Mapping[str, Any], op: Dict[str, Any]) -> None:
    log = load_log(config)
    ops = log.setdefault("operations", [])
    for i, o in enumerate(ops):
        if o["id"] == op["id"]:
            ops[i] = op
            break
    else:
        ops.append(op)
    _save_log(config, log)


def operations(config: Mapping[str, Any], target: Optional[str] = None) -> List[Dict[str, Any]]:
    """Logged operations, newest first; with target, the ones it took part in."""
    try:
        ops = load_log(config).get("operations", [])
    except RuntimeError:
        return []
    if target is not None:
        ops = [o for o in ops if target in (o["source"], o["dest"])]
    return list(reversed(ops))


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# A target's frames
# ---------------------------------------------------------------------------

@dataclass
class Frame:
    raw: Path                    # the raw light
    rel: Path                    # relative to the target's LIGHT/
    key: Optional[str] = None    # frame key (raw name + night) once calibrated
    calibrated: List[Path] = field(default_factory=list)   # every file of it in CALIBRATED/ (.xisf, .ini, ...)

    @property
    def session(self) -> str:
        return self.rel.parts[0] if len(self.rel.parts) > 1 else ""

    @property
    def filter(self) -> str:
        from skystack.target_summary import filter_of
        return filter_of(self.raw)

    @property
    def night(self) -> Optional[str]:
        m = _SESSION_DATE.match(self.session)
        return f"{m.group(3)}{m.group(2)}{m.group(1)}" if m else None


def _cal_key(name: str) -> Optional[str]:
    """Frame key of a calibrated file's name (<raw>__<night>_c.xisf / .ini), else None."""
    stem = Path(name).stem
    if "__" in stem and stem.endswith("_c"):
        return stem[:-2]
    return None


def _work_key(name: str) -> Optional[str]:
    """Frame key of a WORK/ file (<raw>__<night>_c_r.xisf, _c_r.xdrz, _c_r_n.xisf, ...)."""
    i = name.rfind("__")
    if i < 0:
        return None
    j = name.find("_c", i)
    return name[:j] if j > 0 else None


def _db(config: Mapping[str, Any], db_path: Optional[Path]) -> Path:
    from skystack.pipeline import SKYSTACK_DIR
    return Path(db_path or SKYSTACK_DIR / "skystack.db")


def frames_of(config: Mapping[str, Any], target: str, db_path: Optional[Path] = None) -> List[Frame]:
    """Every raw light of the target, each with its calibrated files."""
    from skystack import pipeline as P

    paths = P.TargetPaths.from_config(config, target)
    raws = P._images_under(paths.light_dir, exclude_dirs=())
    cal: Dict[str, List[Path]] = defaultdict(list)          # frame key -> files
    if paths.calibrated_dir.exists():
        for f in paths.calibrated_dir.iterdir():
            k = _cal_key(f.name) if f.is_file() else None
            if k:
                cal[k].append(f)
    by_raw_stem: Dict[str, List[str]] = defaultdict(list)
    for k in cal:
        by_raw_stem[k.rsplit("__", 1)[0]].append(k)
    known: Dict[str, str] = {}                                # raw path -> frame key, as calibration recorded
    db = _db(config, db_path)
    if db.exists():
        with sqlite3.connect(db) as conn:
            try:
                known = {os.path.normcase(r[0]): r[1] for r in conn.execute(
                    "SELECT raw_path, frame_key FROM frame_index WHERE target = ?", (target,))}
            except sqlite3.Error:
                known = {}
    out = []
    for raw in raws:
        fr = Frame(raw=raw, rel=raw.relative_to(paths.light_dir))
        candidates = by_raw_stem.get(raw.stem, [])
        k = known.get(os.path.normcase(str(raw)))
        if k not in cal:
            k = None
            if len(candidates) == 1:
                k = candidates[0]
            elif fr.night and f"{raw.stem}__{fr.night}" in cal:
                k = f"{raw.stem}__{fr.night}"
        if k is None and fr.night:
            k = f"{raw.stem}__{fr.night}"   # not calibrated yet: its key once it is
        fr.key = k
        fr.calibrated = sorted(cal.get(k, [])) if k else []
        out.append(fr)
    return out


# ---------------------------------------------------------------------------
# Framings: frames that point the same way
# ---------------------------------------------------------------------------

def _pointing(path: Path) -> Optional[dict]:
    from skystack import mosaic

    try:
        fp = mosaic.footprint_from_header(mosaic.read_header(path))
    except Exception as e:   # unreadable header: the frame is left out of the framings
        logger.debug("No footprint for %s: %s", path, e)
        return None
    if not fp:
        return None
    (e0, n0), (e1, n1) = (mosaic.to_tangent(fp["ra"], fp["dec"], *c) for c in fp["corners"][:2])
    fp["pa"] = math.degrees(math.atan2(e1 - e0, n1 - n0)) % 180.0   # the x axis; a meridian flip is the same
    return fp


def _pa_difference(a: float, b: float) -> float:
    d = abs(a - b) % 180.0
    return min(d, 180.0 - d)


def _separation(a: dict, b: dict) -> float:
    from skystack import mosaic
    return math.hypot(*mosaic.to_tangent(a["ra"], a["dec"], b["ra"], b["dec"]))


def framings(frames: Sequence[Frame], offset: float = 0.25, rotation: float = 5.0,
             pointings: Optional[Mapping[Path, Optional[dict]]] = None) -> List[Dict[str, Any]]:
    """Groups of frames that point the same way: centres within `offset` x the frame's
    shorter side, position angles within `rotation` degrees (a meridian flip is the same
    framing). Largest group first; each with its centre, angle, nights, filters, and how
    much of it overlaps the largest group's field ("overlap", 0-1)."""
    import numpy as np

    from skystack import mosaic
    from skystack.canvas import overlap_fraction

    pointings = pointings if pointings is not None else {f.raw: _pointing(f.raw) for f in frames}
    groups: List[Dict[str, Any]] = []
    unknown = []
    for f in frames:
        fp = pointings.get(f.raw)
        if not fp:
            unknown.append(f)
            continue
        for g in groups:
            ref = g["ref"]
            if (_separation(ref, fp) <= offset * min(ref["width"], ref["height"])
                    and _pa_difference(ref["pa"], fp["pa"]) <= rotation):
                g["frames"].append(f)
                break
        else:
            groups.append({"ref": fp, "frames": [f]})
    groups.sort(key=lambda g: -len(g["frames"]))
    out = []
    main = groups[0]["ref"] if groups else None
    for i, g in enumerate(groups):
        ref = g["ref"]
        poly = [np.array([mosaic.to_tangent(main["ra"], main["dec"], *c) for c in fp["corners"]])
                for fp in (main, ref)]
        out.append({
            "index": i + 1,
            "frames": g["frames"],
            "ra": ref["ra"], "dec": ref["dec"], "pa": ref["pa"], "corners": ref["corners"],
            "offset": _separation(main, ref),
            "overlap": 1.0 if i == 0 else overlap_fraction(*poly),
            "nights": sorted({f.session for f in g["frames"]}),
            "filters": _count(f.filter for f in g["frames"]),
        })
    if unknown:
        out.append({"index": None, "frames": unknown, "ra": None, "dec": None, "pa": None, "corners": None,
                    "offset": None,
                    "overlap": None, "nights": sorted({f.session for f in unknown}),
                    "filters": _count(f.filter for f in unknown)})
    return out


def framing_overlap(a: Mapping[str, Any], b: Mapping[str, Any]) -> Optional[float]:
    """How much two framings (as framings() gives them, e.g. of two targets) share, 0-1."""
    import numpy as np

    from skystack import mosaic
    from skystack.canvas import overlap_fraction
    if not a.get("corners") or not b.get("corners"):
        return None
    poly = [np.array([mosaic.to_tangent(a["ra"], a["dec"], *c) for c in g["corners"]]) for g in (a, b)]
    return overlap_fraction(*poly)


# ---------------------------------------------------------------------------
# Sessions: the nights a target was shot, with the settings each used
# ---------------------------------------------------------------------------

# (column, config key, default header key)
SETTINGS = (("Exposure (s)", "header_exptime_key", "EXPTIME"), ("Gain", "header_gain_key", "GAIN"),
            ("Offset", "header_offset_key", "OFFSET"), ("Binning", None, "XBINNING"),
            ("Set temp (°C)", "header_temperature_key", "SET-TEMP"), ("Rotation (°)", "header_rotation_key", "ROTATANG"))


def _setting(value: Any, column: str) -> Optional[str]:
    if value is None or value == "":
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return str(value)
    if column.startswith("Rotation"):
        return f"{v:.1f}"
    return f"{v:g}"


def sessions(config: Mapping[str, Any], frames: Sequence[Frame]) -> List[Dict[str, Any]]:
    """Each session folder, oldest first: its frames, filters and the settings they were
    taken with (exposure, gain, offset, binning, set temperature, rotation). Settings come
    from the first and last frame of each filter in the session -- a few headers, not
    every frame; a setting that differs shows each value ("120 / 300")."""
    from astro_utils.fits_helpers import read_header_info

    by_session: Dict[str, List[Frame]] = defaultdict(list)
    for f in frames:
        by_session[f.session].append(f)
    keys = [(col, (config.get(ck) if ck else None) or hk) for col, ck, hk in SETTINGS]
    out = []
    for name in sorted(by_session):
        group = sorted(by_session[name], key=lambda f: f.raw.name)
        by_filter: Dict[str, List[Frame]] = defaultdict(list)
        for f in group:
            by_filter[f.filter].append(f)
        values: Dict[str, List[str]] = defaultdict(list)
        for fs in by_filter.values():
            for f in {id(x): x for x in (fs[0], fs[-1])}.values():
                try:
                    h = read_header_info(f.raw)
                except Exception as e:
                    logger.debug("No header for %s: %s", f.raw, e)
                    continue
                for col, key in keys:
                    v = _setting(h.get(key), col)
                    if v is not None and v not in values[col]:
                        values[col].append(v)
        row = {"Session": name, "Night": group[0].night, "Frames": len(group), "Filters": _count(f.filter for f in group)}
        for col, _ in keys:
            vs = values.get(col) or []
            row[col] = " / ".join(sorted(vs, key=lambda s: (_num_or_inf(s), s))) if vs else None
        out.append(row)
    return out


def _num_or_inf(s: str) -> float:
    try:
        return float(s)
    except ValueError:
        return math.inf


def numbered_name(config: Mapping[str, Any], target: str) -> str:
    """A name for frames split off a target: "<target> 1", or the first number no target
    has ("M33 for Jesse Fowl 2"). Its client stays the source's (see move_frames)."""
    from skystack import layout

    taken = {t.casefold() for t in layout.target_names(config)}
    n = 1
    while f"{target} {n}".casefold() in taken:
        n += 1
    return f"{target} {n}"


def _count(items: Iterable[str]) -> Dict[str, int]:
    from skystack.filters import sort_key
    c: Dict[str, int] = defaultdict(int)
    for x in items:
        c[x] += 1
    return {k: c[k] for k in sorted(c, key=sort_key)}


# ---------------------------------------------------------------------------
# Moving frames
# ---------------------------------------------------------------------------

def _transfer(src: Path, dst: Path, mode: str) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if mode == COPY:
        shutil.copy2(src, dst)
    else:
        shutil.move(str(src), str(dst))


def _prune_empty(folder: Path) -> None:
    """Remove the empty folders a move left under `folder` (not `folder` itself)."""
    if not folder.exists():
        return
    for d in sorted((d for d in folder.rglob("*") if d.is_dir()), key=lambda d: -len(d.parts)):
        try:
            d.rmdir()   # only succeeds when empty
        except OSError:
            pass


def _forget_rotated(paths, moved: set) -> None:
    """The source's reference state lists rotated frames; drop the ones that left."""
    from skystack import pipeline as P
    state = P.load_state(paths)
    ref = state.get("reference") or {}
    if ref.get("rotated"):
        keep = [r for r in ref["rotated"] if os.path.normcase(str(r)) not in moved]
        if len(keep) != len(ref["rotated"]):
            ref["rotated"] = keep
            P.save_state(paths, state)


def _target_paths(config, target):
    from skystack import pipeline as P
    return P.TargetPaths.from_config(config, target)


def _work_files(paths) -> Dict[str, List[Path]]:
    """frame key -> its files in WORK/ (not the ones already set aside)."""
    out: Dict[str, List[Path]] = defaultdict(list)
    work = paths.work_dir
    if not work.exists():
        return out
    for f in work.rglob("*"):
        if not f.is_file() or ASIDE_DIR in [p.lower() for p in f.relative_to(work).parts[:-1]]:
            continue
        k = _work_key(f.name)
        if k:
            out[k].append(f)
    return out


def _move_ledger(src_paths, dst_paths, keys: Sequence[str], copy: bool, note: str) -> Dict[str, Any]:
    """Move (or copy) frames' triage decisions from one target's ledger to the other's.
    Returns what was moved, by key."""
    from skystack import ledger

    if not keys:
        return {}
    src = ledger.load(src_paths)
    frames = src.get("frames") or {}
    moving = {k: frames[k] for k in keys if k in frames}
    if not moving:
        return {}
    dst = ledger.load(dst_paths)
    dst.setdefault("frames", {}).update({k: {**v, "regrouped": note} for k, v in moving.items()})
    ledger._save(dst_paths, dst)
    if not copy:
        for k in moving:
            frames.pop(k, None)
        ledger._save(src_paths, src)
    return moving


def _move_db_rows(db: Path, src: str, dst: str, keys: Sequence[str], path_map: Dict[str, str], copy: bool) -> None:
    """frame_metrics and frame_index rows of these frames: to the other target, paths updated."""
    if not db.exists() or not keys:
        return
    tables = (("frame_metrics", "raw_stem", ("file_path",)), ("frame_index", "frame_key", ("raw_path", "calibrated_path")))
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table, key_col, path_cols in tables:
            if table not in have:
                continue
            for k in keys:
                rows = [dict(r) for r in conn.execute(f"SELECT * FROM {table} WHERE target = ? AND {key_col} = ?",
                                                      (src, k))]
                for r in rows:
                    r["target"] = dst
                    for c in path_cols:
                        if r.get(c):
                            r[c] = path_map.get(os.path.normcase(str(r[c])), r[c])
                    cols = list(r)
                    conn.execute(f"INSERT OR REPLACE INTO {table} ({', '.join(cols)}) "
                                 f"VALUES ({', '.join('?' for _ in cols)})", [r[c] for c in cols])
                if rows and not copy:
                    conn.execute(f"DELETE FROM {table} WHERE target = ? AND {key_col} = ?", (src, k))
        conn.commit()
    finally:
        conn.close()


def _refresh_stats(config, db: Path, *targets: str) -> None:
    from skystack import layout
    from skystack_db import SkyStackDatabase, compute_target_stats

    names = set(layout.target_names(config))
    try:
        with SkyStackDatabase(db) as d:
            for t in targets:
                if t in names:
                    d.upsert_target_stats(t, compute_target_stats(t, paths=_target_paths(config, t)))
    except Exception as e:   # stats catch up at the next rescan anyway
        logger.warning("Couldn't refresh target stats: %s", e)


def _new_id(kind: str) -> str:
    import uuid
    return f"{datetime.now():%Y%m%d-%H%M%S}-{kind}-{uuid.uuid4().hex[:4]}"


def move_frames(config: Mapping[str, Any], source: str, dest: str, frames: Sequence[Frame], *,
                kind: str, mode: str = MOVE, client: Optional[bool] = None, by: str = "",
                note: str = "", db_path: Optional[Path] = None) -> Dict[str, Any]:
    """Move (or copy) frames, with their calibrated files, triage decisions and
    measurements, from one target to another (made if it doesn't exist: under Client
    Data/ with client=True, else next to the source). Logged first; returns the
    operation. Copying skips frames the destination has already."""
    from skystack import layout

    if source == dest:
        raise ValueError("The source and destination are the same target")
    if mode not in (MOVE, COPY):
        raise ValueError(f"Unknown mode {mode!r}")
    if not frames:
        raise ValueError("No frames to move")
    root = _root(config)
    src = _target_paths(config, source)
    created = dest not in layout.target_names(config)
    if created:
        as_client = layout.named_for_client(dest) or (client if client is not None else layout.is_client(config, source))
        group = layout.CLIENT_DATA if as_client else layout.DATA
        (root / group / dest / "LIGHT").mkdir(parents=True, exist_ok=True)
    dst = _target_paths(config, dest)
    op_id = _new_id(kind)
    work = _work_files(src) if mode == MOVE else {}

    plan, clashes, skipped = [], [], 0
    for f in frames:
        raw_to = dst.light_dir / f.rel
        cal = [(c, dst.calibrated_dir / c.name) for c in f.calibrated]
        if any(t.exists() for t in [raw_to, *(t for _, t in cal)]):
            if mode == COPY and raw_to.exists():
                skipped += 1   # copied before
                continue
            clashes.append(str(raw_to))
            continue
        aside = [(w, src.work_dir / ASIDE_DIR / op_id / w.relative_to(src.work_dir)) for w in work.get(f.key, [])]
        plan.append({"key": f.key, "raw": [str(f.raw), str(raw_to)],
                     "calibrated": [[str(a), str(b)] for a, b in cal],
                     "work": [[str(a), str(b)] for a, b in aside]})
    if clashes:
        if created:
            shutil.rmtree(dst.root, ignore_errors=True)
        raise FileExistsError(f"{len(clashes)} frame(s) are in {dest} already, e.g. {clashes[0]}")
    if not plan:
        if created:
            shutil.rmtree(dst.root, ignore_errors=True)
        raise ValueError(f"Nothing to {mode}: {dest} has all {skipped} of these frames already")

    op = {"id": op_id, "kind": kind, "mode": mode, "when": _now(), "by": by, "note": note,
          "source": source, "dest": dest, "dest_root": str(dst.root), "source_root": str(src.root),
          "dest_created": created, "archived": None, "state": "running", "skipped": skipped,
          "frames": plan, "undone": None}
    _put(config, op)   # logged before anything moves

    path_map: Dict[str, str] = {}
    for p in plan:
        _transfer(Path(p["raw"][0]), Path(p["raw"][1]), mode)
        path_map[os.path.normcase(p["raw"][0])] = p["raw"][1]
        for a, b in p["calibrated"]:
            _transfer(Path(a), Path(b), mode)
            path_map[os.path.normcase(a)] = b
        for a, b in p["work"]:
            _transfer(Path(a), Path(b), MOVE)
    if mode == MOVE:
        _prune_empty(src.light_dir)
        _forget_rotated(src, set(path_map))
    keys = [p["key"] for p in plan if p["key"]]
    op["decisions"] = sorted(_move_ledger(src, dst, keys, mode == COPY, f"{kind} {op_id} from {source}"))
    db = _db(config, db_path)
    _move_db_rows(db, source, dest, keys, path_map, mode == COPY)

    if kind == COMBINE and mode == MOVE and not any(True for _ in frames_of(config, source, db_path)):
        archive = root / ARCHIVE_DIR / f"{op_id} {source}"
        archive.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src.root), str(archive))
        op["archived"] = str(archive)
    op["state"] = "done"
    op["client"] = _keep_client(config, source, dest) if created else None
    _put(config, op)
    _refresh_stats(config, db, source, dest)
    logger.info("%s: %s %d frame(s) from %s to %s%s (log %s, operation %s)", kind.capitalize(),
                "copied" if mode == COPY else "moved", len(plan), source, dest,
                f", {skipped} already there" if skipped else "", log_path(config), op_id)
    return op


def _keep_client(config: Mapping[str, Any], source: str, dest: str) -> Optional[str]:
    """A client target made from another one's frames is for the same client, whatever its
    name says ("M33 for Jesse Fowl 1" would otherwise be for "Jesse Fowl 1"). Returns the
    client set, if one had to be."""
    from skystack import clients, layout

    try:
        if not layout.is_client(config, dest):
            return None
        was = clients.client_of(config, source)
        if was and clients.clean(clients.client_of(config, dest) or "").casefold() != was.casefold():
            clients.set_client(config, dest, was, by="split")
            return was
    except Exception as e:   # grouping only: never fail the move over it
        logger.warning("Couldn't set %s's client: %s", dest, e)
    return None


def split(config: Mapping[str, Any], source: str, new_target: str, frames: Sequence[Frame], *,
          by: str = "", note: str = "", client: Optional[bool] = None, db_path: Optional[Path] = None) -> Dict[str, Any]:
    """Move these frames out of `source` into `new_target` (or into an existing target)."""
    return move_frames(config, source, new_target.strip(), frames, kind=SPLIT, mode=MOVE, by=by, note=note,
                       client=client, db_path=db_path)


def default_combine_mode(config: Mapping[str, Any], source: str) -> str:
    """Copy a client's frames (theirs stay theirs); move our own."""
    from skystack import layout
    return COPY if layout.is_client(config, source) else MOVE


def combine(config: Mapping[str, Any], source: str, into: str, *, mode: Optional[str] = None, by: str = "",
            note: str = "", db_path: Optional[Path] = None) -> Dict[str, Any]:
    """Join every frame of `source` to `into`."""
    from skystack import layout

    if into not in layout.target_names(config):
        raise FileNotFoundError(f"No target {into!r}")
    return move_frames(config, source, into, frames_of(config, source, db_path), kind=COMBINE,
                       mode=mode or default_combine_mode(config, source), by=by, note=note, db_path=db_path)


# ---------------------------------------------------------------------------
# Undo
# ---------------------------------------------------------------------------

def _merge_move(src: Path, dst: Path) -> None:
    """Move a folder's contents into another, never replacing a file."""
    for f in sorted(src.rglob("*")):
        if f.is_file():
            to = dst / f.relative_to(src)
            if not to.exists():
                to.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(f), str(to))
    shutil.rmtree(src, ignore_errors=True)


def blockers(config: Mapping[str, Any], op_id: str) -> List[str]:
    """Later operations, not undone, that moved some of the same frames: undo those first."""
    ops = load_log(config).get("operations", [])
    ids = [o["id"] for o in ops]
    if op_id not in ids:
        raise KeyError(f"No operation {op_id!r} in {log_path(config)}")
    op = ops[ids.index(op_id)]
    keys = {p["key"] for p in op["frames"]}
    return [o["id"] for o in ops[ids.index(op_id) + 1:]
            if not o.get("undone") and keys & {p["key"] for p in o["frames"]}]


def undo(config: Mapping[str, Any], op_id: str, by: str = "", db_path: Optional[Path] = None) -> Dict[str, Any]:
    """Put an operation's frames back where they came from (deleting copies), with their
    calibrated files (also ones made since), decisions and measurements."""
    from skystack import layout

    log = load_log(config)
    op = next((o for o in log.get("operations", []) if o["id"] == op_id), None)
    if op is None:
        raise KeyError(f"No operation {op_id!r} in {log_path(config)}")
    if op.get("undone"):
        raise ValueError(f"{op_id} was undone already ({op['undone']['when']})")
    later = blockers(config, op_id)
    if later:
        raise ValueError(f"Undo {', '.join(later)} first: they moved some of the same frames again")
    source, dest, copy = op["source"], op["dest"], op["mode"] == COPY

    if op.get("archived") and Path(op["archived"]).exists():
        back = Path(op["source_root"])
        if back.exists():
            _merge_move(Path(op["archived"]), back)   # the source came back meanwhile (new data)
        else:
            back.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(op["archived"], str(back))
    src = _target_paths(config, source)
    if not src.root.exists():
        src.light_dir.mkdir(parents=True, exist_ok=True)
        src = _target_paths(config, source)
    dst = _target_paths(config, dest)
    dst_cal: Dict[str, List[Path]] = defaultdict(list)
    if dst.calibrated_dir.exists():
        for f in dst.calibrated_dir.iterdir():
            k = _cal_key(f.name) if f.is_file() else None
            if k:
                dst_cal[k].append(f)
    dst_work = _work_files(dst)

    path_map: Dict[str, str] = {}
    moved = deleted = missing = 0
    for p in op["frames"]:
        orig_raw, now_raw = Path(p["raw"][0]), Path(p["raw"][1])
        k = p["key"]
        if now_raw.exists():
            if copy and orig_raw.exists():
                now_raw.unlink()
                deleted += 1
            elif not orig_raw.exists():
                _transfer(now_raw, orig_raw, MOVE)
                moved += 1
        elif not orig_raw.exists():
            missing += 1
        path_map[os.path.normcase(str(now_raw))] = str(orig_raw)
        for f in dst_cal.get(k, []):
            back = src.calibrated_dir / f.name
            path_map[os.path.normcase(str(f))] = str(back)
            if copy and back.exists():
                f.unlink()
            elif not back.exists():
                _transfer(f, back, MOVE)
        for f in dst_work.get(k, []):   # registered against the destination's reference: set aside
            _transfer(f, dst.work_dir / ASIDE_DIR / f"undo-{op_id}" / f.relative_to(dst.work_dir), MOVE)
        for a, b in p["work"]:
            if Path(b).exists() and not Path(a).exists():
                _transfer(Path(b), Path(a), MOVE)
    _prune_empty(dst.light_dir)
    keys = [p["key"] for p in op["frames"] if p["key"]]
    if copy:
        from skystack import ledger
        led = ledger.load(dst)
        for k in keys:
            (led.get("frames") or {}).pop(k, None)
        ledger._save(dst, led)
        db = _db(config, db_path)
        if db.exists():
            with sqlite3.connect(db) as conn:
                conn.executemany("DELETE FROM frame_metrics WHERE target = ? AND raw_stem = ?", [(dest, k) for k in keys])
                conn.executemany("DELETE FROM frame_index WHERE target = ? AND frame_key = ?", [(dest, k) for k in keys])
    else:
        _move_ledger(dst, src, keys, False, f"undo {op_id}")
        _move_db_rows(_db(config, db_path), dest, source, keys, path_map, False)
    # a target the operation made, left with nothing but logs and rebuildable files: remove it
    if op.get("dest_created") and dst.root.exists() and not any(
            f.is_file() and f.name != layout.STATE_FILE
            and f.relative_to(dst.root).parts[0].upper() not in ("LOGS", "WORK")
            for f in dst.root.rglob("*")):
        shutil.rmtree(dst.root, ignore_errors=True)
        if op.get("client"):
            from skystack import clients
            clients.drop(config, dest)
    op["undone"] ={"when": _now(), "by": by, "moved_back": moved, "copies_deleted": deleted, "missing": missing}
    _put(config, op)
    _refresh_stats(config, _db(config, db_path), source, dest)
    logger.info("Undid %s: %d frame(s) back in %s, %d copies deleted, %d missing", op_id, moved, source,
                deleted, missing)
    return op


# ---------------------------------------------------------------------------
# Framing projects: a target and the framings split off from it, shown together
# ---------------------------------------------------------------------------

def framing_projects(config: Mapping[str, Any], existing: Optional[Iterable[str]] = None) -> Dict[str, List[str]]:
    """{project: [targets]} from the splits on record (not undone): the target that was
    split first, then the targets split off from it (or from them), in the order they
    were made. Named after the first target; only targets that exist, at least two."""
    from skystack import layout

    try:
        ops = [o for o in load_log(config).get("operations", [])
               if o["kind"] == SPLIT and o.get("state") == "done" and not o.get("undone")]
    except (RuntimeError, OSError, ValueError):
        return {}
    root: Dict[str, str] = {}
    members: Dict[str, List[str]] = {}
    for o in ops:
        r = root.get(o["source"], o["source"])
        root.setdefault(o["source"], r)
        group = members.setdefault(r, [r])
        if o["dest"] not in group and o["dest"] not in root:
            group.append(o["dest"])
            root[o["dest"]] = r
    names = set(existing if existing is not None else layout.target_names(config))
    out = {}
    for r, group in members.items():
        alive = [t for t in group if t in names]
        if len(alive) >= 2:
            out[r] = alive
    return out
