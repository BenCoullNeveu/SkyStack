"""Earlier sets of masters ("datasets"), for exporting one to a client after a re-stack.

Each stack moves the masters it replaces to master/superseded/ with the time they
were replaced (masterLight_..._FILTER-L_20261113205906.xisf); "Redo from scratch"
moves the whole set to master/superseded/<YYYYmmdd-HHMMSS>/. A dataset is the set
of masters that were current together just before a re-stack (or a redo) -- for
a filter that wasn't re-stacked then, the master it still had. The stack logs
(LOGS/stacks/) give each master's frames and integration.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

_STAMPED = re.compile(r"^(?P<name>masterLight.+)_(?P<ts>\d{14})$")
_REDO_DIR = re.compile(r"^\d{8}-\d{6}$")
_LOG = re.compile(r"^(?P<ts>\d{8}-\d{6})_(?P<name>.+)$")
RUN_GAP = timedelta(minutes=10)   # supersedes this close together are one stack run


def _images(d: Path) -> List[Path]:
    from skystack.pipeline import IMAGE_SUFFIXES

    return sorted(p for p in d.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES) if d.exists() else []


def _mtime(p: Path) -> datetime:
    return datetime.fromtimestamp(p.stat().st_mtime)


def _versions(paths) -> List[Dict[str, Any]]:
    """Every master that is or was current: {path, name (its name when current), made, replaced}."""
    from skystack.pipeline import stacked_masters

    out = [{"path": p, "name": p.stem, "suffix": p.suffix, "made": _mtime(p), "replaced": None}
           for p in stacked_masters(paths)]
    for p in _images(paths.master_dir / "superseded"):
        m = _STAMPED.match(p.stem)
        if m:
            out.append({"path": p, "name": m["name"], "suffix": p.suffix, "made": _mtime(p),
                        "replaced": datetime.strptime(m["ts"], "%Y%m%d%H%M%S")})
    return out


def _logs(paths) -> Dict[str, List[tuple]]:
    """{master name: [(time, stack log path), ...]} in time order."""
    from skystack.ledger import stack_log_dir

    out: Dict[str, List[tuple]] = {}
    d = stack_log_dir(paths)
    for p in sorted(d.glob("*.json")) if d.exists() else []:
        m = _LOG.match(p.stem)
        if m:
            out.setdefault(m["name"], []).append((datetime.strptime(m["ts"], "%Y%m%d-%H%M%S"), p))
    return out


def _log_for(logs: Dict[str, List[tuple]], name: str, made: datetime, until: Optional[datetime]) -> Optional[Path]:
    """The stack log written when this master was made: the first after it, before its successor."""
    for t, p in logs.get(name, []):
        if t >= made - timedelta(minutes=1) and (until is None or t <= until):
            return p
    return None


def _read_log(p: Optional[Path]) -> Optional[Dict[str, Any]]:
    import json

    if p is None:
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _dataset(id_: str, kind: str, until: datetime, masters: List[Dict[str, Any]], logs, processed=()) -> Dict[str, Any]:
    integration, frames = [], []
    for m in masters:
        log = _read_log(_log_for(logs, m["name"], m["made"], m.get("replaced")))
        m["log"] = log
        if log:
            integration.append({**(log.get("result") or {}), "output_path": m["name"] + m["suffix"],
                                "filter": log.get("filter"), "exptime": log.get("exptime"),
                                "rejection": log.get("rejection")})
            frames += [Path(f["registered"]) for f in log.get("frames", []) if f.get("registered")]
    made = [m["made"] for m in masters]
    return {"id": id_, "kind": kind, "until": until, "made_from": min(made), "made_to": max(made),
            "masters": [{"path": m["path"], "name": m["name"] + m["suffix"]} for m in masters],
            "integration": integration, "frames": frames, "processed": list(processed)}


def superseded_datasets(paths) -> List[Dict[str, Any]]:
    """The earlier sets of masters, newest first. Each: {id, kind ("restack" | "redo"),
    until (when it was replaced), made_from/made_to, masters [{path, name}], integration
    (rows as in integration_summary.json), frames (the registered frames stacked), processed}."""
    logs = _logs(paths)
    versions = _versions(paths)
    out = []

    runs: List[datetime] = []   # each re-stack: the first supersede of a cluster
    for t in sorted(v["replaced"] for v in versions if v["replaced"]):
        if not runs or t - runs[-1] > RUN_GAP:
            runs.append(t)
    seen = set()
    for t in runs:
        current: Dict[str, Dict[str, Any]] = {}
        for v in versions:   # current at t: made before, replaced at or after
            if v["made"] <= t and (v["replaced"] is None or v["replaced"] >= t):
                if v["name"] not in current or v["made"] > current[v["name"]]["made"]:
                    current[v["name"]] = dict(v)
        if not any(v["replaced"] for v in current.values()):
            continue   # nothing in it was replaced: it's the current set
        sig = frozenset(str(v["path"]) for v in current.values())
        if sig in seen:
            continue
        seen.add(sig)
        out.append(_dataset(t.strftime("%Y%m%d%H%M%S"), "restack", t, sorted(current.values(), key=lambda v: v["name"]),
                            logs))

    for d in sorted((paths.master_dir / "superseded").iterdir()) if (paths.master_dir / "superseded").exists() else []:
        if not (d.is_dir() and _REDO_DIR.match(d.name)):
            continue
        files = _images(d)
        masters = [{"path": p, "name": p.stem, "suffix": p.suffix, "made": _mtime(p), "replaced": None}
                   for p in files if p.stem.startswith("masterLight")]
        if masters:
            out.append(_dataset("redo-" + d.name, "redo", datetime.strptime(d.name, "%Y%m%d-%H%M%S"), masters, logs,
                                processed=[p for p in files if not p.stem.startswith("masterLight")]))
    return sorted(out, key=lambda d: d["until"], reverse=True)


def find(paths, dataset_id: str) -> Dict[str, Any]:
    for d in superseded_datasets(paths):
        if d["id"] == dataset_id:
            return d
    known = ", ".join(d["id"] for d in superseded_datasets(paths)) or "none"
    raise ValueError(f"No superseded dataset {dataset_id!r} for this target (have: {known})")


def label(d: Dict[str, Any]) -> str:
    """'Stacked 13 Nov 19:26 · B, G, L, R · 53 frames · 4h25m · replaced 13 Nov 20:59'."""
    from skystack.client_export import format_hours
    from skystack.target_summary import master_filter_exposure

    filters = []
    for m in d["masters"]:
        f, _ = master_filter_exposure(Path(m["name"]))
        if f and "drizzle" not in m["name"] and f not in filters:
            filters.append(f)
    rows = [g for g in d["integration"] if g.get("status", "ok") == "ok"]
    n = sum(int(g.get("n_frames") or 0) for g in rows)
    hours = sum(float(g.get("exptime") or 0) * int(g.get("n_frames") or 0) for g in rows) / 3600
    when = d["made_to"].strftime("%d %b %H:%M")
    return (f"Stacked {when} · {', '.join(filters) or '?'}"
            + (f" · {n} frames · {format_hours(hours)}" if rows else " · no stack log")
            + f" · {'redo' if d['kind'] == 'redo' else 'replaced'} {d['until']:%d %b %H:%M}")


# ---------------------------------------------------------------------------
# Removing earlier stacks (an ongoing project re-stacks after every session)
# ---------------------------------------------------------------------------

REMOVED_LOG = "removed_stacks.json"


def _superseded_dir(paths) -> Path:
    return paths.master_dir / "superseded"


def _own_files(paths, d: Dict[str, Any]) -> List[Path]:
    """The dataset's files that live in master/superseded/ (a set can include a current
    master -- for a filter not re-stacked since -- which is never removed with it)."""
    root = _superseded_dir(paths).resolve()
    out = []
    for p in [*(Path(m["path"]) for m in d["masters"]), *map(Path, d.get("processed") or [])]:
        if p.exists() and root in p.resolve().parents:
            out.append(p)
    return out


def _stray_files(paths) -> List[Path]:
    """Everything in master/superseded/ (files no dataset claims go with any keep-N removal)."""
    d = _superseded_dir(paths)
    return sorted(p for p in d.rglob("*") if p.is_file()) if d.exists() else []


def removal_plan(paths, ids: Optional[List[str]] = None, keep: Optional[int] = None) -> Dict[str, Any]:
    """What remove() would delete: {datasets: [...], files: [Path], bytes, kept: [ids]}.
    ids: these datasets; else keep: all but the newest `keep` (0: all of them, and any
    other file in master/superseded/)."""
    found = superseded_datasets(paths)
    if ids is not None:
        unknown = set(ids) - {d["id"] for d in found}
        if unknown:
            raise ValueError(f"No superseded dataset {sorted(unknown)!r} for this target")
        drop = [d for d in found if d["id"] in set(ids)]
    else:
        drop = found[max(int(keep or 0), 0):]
    stay = [d for d in found if d not in drop]
    keep_files = {p.resolve() for d in stay for p in _own_files(paths, d)}
    files = {p.resolve(): p for d in drop for p in _own_files(paths, d)}
    if ids is None:   # leftovers no set claims can't be exported either
        files.update({p.resolve(): p for p in _stray_files(paths)})
    files = [p for r, p in sorted(files.items()) if r not in keep_files]
    return {"datasets": drop, "files": files, "bytes": sum(p.stat().st_size for p in files),
            "kept": [d["id"] for d in stay]}


def remove(paths, ids: Optional[List[str]] = None, keep: Optional[int] = None, by: Optional[str] = None,
           permanent: bool = False) -> Dict[str, Any]:
    """Remove earlier stacks (see removal_plan): to the Recycle Bin, or permanently.
    Current masters, the stack logs (LOGS/stacks/: which frames each master was made
    from) and the frames themselves are left alone, so any of these can be stacked
    again. Each removal is logged in LOGS/removed_stacks.json."""
    import json

    plan = removal_plan(paths, ids=ids, keep=keep)
    if not plan["files"]:
        return {**plan, "removed": 0}
    if not permanent:
        try:
            from send2trash import send2trash
        except ImportError:   # no Recycle Bin support installed: say so rather than delete outright
            raise RuntimeError("send2trash is not installed; install it, or remove permanently")
    removed = 0
    for p in plan["files"]:
        if permanent:
            p.unlink()
        else:
            send2trash(str(p))
        removed += 1
    root = _superseded_dir(paths)
    for d in sorted((x for x in root.rglob("*") if x.is_dir()), key=lambda x: len(x.parts), reverse=True) \
            if root.exists() else []:
        if not any(d.iterdir()):
            d.rmdir()
    if root.exists() and not any(root.iterdir()):
        root.rmdir()

    log_file = paths.logs_dir / REMOVED_LOG
    try:
        log = json.loads(log_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        log = []
    log.append({"when": datetime.now().isoformat(timespec="seconds"), "by": by,
                "how": "permanently" if permanent else "recycle bin",
                "datasets": [{"id": d["id"], "label": label(d), "masters": [m["name"] for m in d["masters"]],
                              "integration": d["integration"]} for d in plan["datasets"]],
                "files": [str(p) for p in plan["files"]], "bytes": plan["bytes"]})
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text(json.dumps(log, indent=2, default=str), encoding="utf-8")
    return {**plan, "removed": removed}


def keep_setting(config, state: Dict[str, Any]) -> Optional[int]:
    """How many earlier stacks to keep after each stack: the target's own setting, else
    stacking.keep_superseded; None keeps them all."""
    v = state.get("keep_superseded", "default")
    if v == "default":
        v = (config.get("stacking", {}) or {}).get("keep_superseded")
    return None if v is None else max(int(v), 0)
