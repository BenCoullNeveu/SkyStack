"""A log of every client export: exactly what went in, so a deleted zip can be made again.

Each export (stage_export) writes one JSON file to <data_root>/LOGS/client_exports/
(older layout: pipeline_jobs/export_logs/), outside the Dropbox folder clients see:

    target, zip (where it was written), exported (when), by
    settings      the export options as given and as resolved (none/kept/all, rejected, flats/darks, ...)
    command       the run_routine.py command that makes the same export again
    masters       the masterLights used (name, size, date); dataset: an earlier set's id
    files         [name in the zip, file it came from] for every entry
    counts        how many of each

When the clean tool (skystack/zip_cleanup.py) removes the zip, its log is marked
deleted (zips made before these logs have none); a re-export to the same zip marks the earlier log replaced. Logs are
removed by the clean tool client_export.cleanup.log_max_age_days (180) after
their zip was deleted or replaced. `run_routine.py export --like <log>` (or
Recreate in the dashboard) exports again with the logged settings and, when the
masters have changed since, the earlier set they now belong to, if it's still there.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

from skystack import jobs

logger = logging.getLogger(__name__)

LOG_DIR = Path("LOGS") / "client_exports"


def log_dir(config: Mapping[str, Any]) -> Path:
    from skystack import layout

    root = layout.data_root(config)
    return (Path(root) / LOG_DIR) if root else (jobs.DEFAULT_JOBS_DIR / "export_logs")


def _file_info(p: Path) -> Dict[str, Any]:
    p = Path(p)
    try:
        st = p.stat()
        return {"name": p.name, "path": str(p), "bytes": st.st_size,
                "modified": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds")}
    except OSError:
        return {"name": p.name, "path": str(p)}


def _read(p: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(Path(p).read_text(encoding="utf-8"))
        data["log_file"] = str(p)
        data.setdefault("id", Path(p).stem)
        return data
    except (OSError, ValueError):
        return None


def _save(p: Path, data: Mapping[str, Any]) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({k: v for k, v in data.items() if k != "log_file"}, indent=2, default=str),
                   encoding="utf-8")
    tmp.replace(p)


def logs(config: Mapping[str, Any], target: Optional[str] = None) -> List[Dict[str, Any]]:
    """Every export log (of one target), newest first."""
    d = log_dir(config)
    out = [x for x in (_read(p) for p in d.glob("*.json")) if x] if d.exists() else []
    if target is not None:
        out = [x for x in out if x.get("target") == target]
    return sorted(out, key=lambda x: x.get("exported") or "", reverse=True)


def find(config: Mapping[str, Any], log_id: str) -> Dict[str, Any]:
    """A log by its id (file name without .json) or path."""
    p = Path(log_id)
    data = _read(p) if p.suffix == ".json" and p.exists() else _read(log_dir(config) / f"{log_id}.json")
    if not data:
        raise ValueError(f"No export log {log_id!r} in {log_dir(config)}")
    return data


def target_of(config: Mapping[str, Any], zip_path: Path) -> str:
    """The target folder a client zip is in: <output_dir>/<target>/[<date folder>/]<zip>."""
    from skystack.zip_cleanup import output_dir

    root = output_dir(config)
    try:
        return Path(zip_path).relative_to(root).parts[0]
    except (ValueError, TypeError, IndexError):
        return Path(zip_path).parent.parent.name


def _same_zip(config, log: Mapping[str, Any], zip_path: Path) -> bool:
    """Its zip: the same file, or the same name for the same target (the date folder is
    renamed _recent -> _superseded when the masters are re-stacked)."""
    z = Path(log.get("zip", ""))
    return z == Path(zip_path) or (z.name == Path(zip_path).name and log.get("target") == target_of(config, zip_path))


def _live(config, zip_path: Path) -> List[Dict[str, Any]]:
    return [x for x in logs(config) if _same_zip(config, x, zip_path) and not x.get("deleted")
            and not x.get("replaced")]


def record(config: Mapping[str, Any], target: str, out_zip: Path, settings: Mapping[str, Any],
           command: List[str], masters: Iterable[Path], files: List[List[str]], counts: Mapping[str, Any],
           dataset: Optional[Mapping[str, Any]] = None, stack_id: Optional[str] = None) -> Optional[Path]:
    """Write the log of an export just made (never raises: an export mustn't fail over its log)."""
    try:
        now = datetime.now()
        for old in _live(config, out_zip):   # the zip this overwrote
            old.update(replaced=now.isoformat(timespec="seconds"))
            _save(Path(old["log_file"]), old)
        log_id = f"{Path(out_zip).stem}__{now:%Y%m%d-%H%M%S}"
        p, k = log_dir(config) / f"{log_id}.json", 1
        while p.exists():   # two exports within a second
            k += 1
            p = log_dir(config) / f"{log_id}-{k}.json"
        log_id = p.stem
        _save(p, {"id": log_id, "target": target, "zip": str(out_zip), "exported": now.isoformat(timespec="seconds"),
                  "by": os.environ.get(jobs.REQUESTED_BY_ENV) or "owner", "settings": dict(settings),
                  "command": list(command), "stack_id": stack_id, "dataset": dict(dataset) if dataset else None,
                  "masters": [_file_info(m) for m in masters], "counts": dict(counts),
                  "zip_bytes": Path(out_zip).stat().st_size if Path(out_zip).exists() else None,
                  "files": files, "deleted": None, "replaced": None})
        return p
    except Exception as e:
        logger.warning("Couldn't write the export log for %s: %s", Path(out_zip).name, e)
        return None


def mark_deleted(config: Mapping[str, Any], zip_path: Path, by: Optional[str], how: str) -> Optional[Path]:
    """Before a zip is removed: mark its log deleted. A zip made before export logs were
    kept has none, and goes without one."""
    live = _live(config, Path(zip_path))
    if not live:
        return None
    log = live[0]
    log.update(deleted=datetime.now().isoformat(timespec="seconds"), deleted_by=by, deleted_how=how)
    _save(Path(log["log_file"]), log)
    return Path(log["log_file"])


def prune(config: Mapping[str, Any], days: float, now: Optional[datetime] = None) -> List[str]:
    """Remove logs whose zip was deleted or replaced more than `days` ago. Returns their ids."""
    cutoff = (now or datetime.now()) - timedelta(days=float(days))
    gone = []
    for log in logs(config):
        ended = log.get("deleted") or log.get("replaced")
        try:
            if ended and datetime.fromisoformat(ended) < cutoff:
                Path(log["log_file"]).unlink()
                gone.append(log["id"])
        except (OSError, ValueError):
            continue
    if gone:
        logger.info("Removed %d export log(s) of zips deleted/replaced over %g days ago", len(gone), days)
    return gone


def recreate_options(config: Mapping[str, Any], log: Mapping[str, Any]) -> Dict[str, Any]:
    """stage_export keywords for the logged export, and {"note": ...} on what differs now.
    Masters: an earlier set's export uses that set; otherwise the current masters if
    they're the ones logged, else the earlier set holding them (if still there)."""
    from skystack import datasets
    from skystack import pipeline as P

    s = log.get("settings")
    if not s:
        raise ValueError("This export was made before export logs were kept; only its file list is known.")
    opts = {k: s.get(k) for k in ("include_raw_lights", "include_calibration_masters", "sessions",
                                  "include_processed", "include_calibrated_lights", "include_color",
                                  "preview", "only_solved", "include_calibration_frames", "include_rejected",
                                  "separate_rejected")}
    opts["dataset"] = (log.get("dataset") or {}).get("id")
    note = []
    if not opts["dataset"]:
        paths = P.TargetPaths.from_config(config, log["target"])
        logged = sorted((m["name"], m.get("bytes")) for m in log.get("masters") or [])
        current = sorted((m.name, m.stat().st_size) for m in P.stacked_masters(paths))
        if logged and logged != current:
            match = next((d for d in datasets.superseded_datasets(paths)
                          if sorted((m["name"], Path(m["path"]).stat().st_size if Path(m["path"]).exists()
                                     else None) for m in d["masters"]) == logged), None)
            if match:
                opts["dataset"] = match["id"]
                note.append(f"The masters have been re-stacked since; using the earlier set they're in "
                            f"({datasets.label(match)}).")
            else:
                note.append("The masters have changed since and the logged ones are gone: this uses the "
                            "current masters.")
    sources = [src for _, src in log.get("files") or [] if src]
    missing = sum(1 for src in sources if not Path(src).exists())
    if missing:
        note.append(f"{missing} of the {len(sources)} logged files no longer exist.")
    opts["note"] = " ".join(note)
    return opts
