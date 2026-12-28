"""Master flats and darks that calibration can never pick, and removing them.

calibrate_images.find_best_masterv2 needs, of every master:

    format    .xisf (other formats in the master folders are never matched; older stacking
              also wrote a .fits copy of each master: client exports convert the .xisf
              when asked for FITS, and fall back to the .xisf where an old calibration log
              names the .fits copy, client_export.existing_master)
    GAIN      and OFFSET, matched exactly to the light's
    a date    the night in its name (or the header's)
    FILTER    flats: matched to the light's filter
    EXPTIME   darks: matched to the light's exposure

A master missing any of these is skipped every time (skystack_db.sync_master_calibrations
logs "Skipping master without GAIN/OFFSET" and reads its header again at every run).
check() lists them with why; remove() sends them to the Recycle Bin (or deletes them),
with their .sources.json sidecar, and logs each removal in
<data_root>/LOGS/removed_masters.json. Removing is the owner's (the dashboard only offers it
to them). The raw frames they were stacked from are in Calibration/<FLAT|DARK>/.../USED/,
so stacking doesn't make them again.

The check reads skystack.db's master index (synced first: only new or changed masters'
headers are read) and opens the header of only the masters the index left out.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

logger = logging.getLogger(__name__)

KINDS = {"FLAT": "flat_master_output", "DARK": "dark_master_output"}
LOG = Path("LOGS") / "removed_masters.json"


def master_dir(config: Mapping[str, Any], kind: str) -> Optional[Path]:
    d = config.get(KINDS[kind.upper()])
    return Path(d) if d else None


def _db_path() -> Path:
    from skystack.pipeline import SKYSTACK_DIR
    return SKYSTACK_DIR / "skystack.db"


def reasons(kind: str, row: Mapping[str, Any]) -> List[str]:
    """Why a master (as an index row: fmt, gain, offset, date, filter, exptime) can never be
    picked; [] if it can be."""
    import pandas as pd

    def missing(v) -> bool:
        return v is None or (isinstance(v, float) and v != v) or v is pd.NaT or str(v).strip() == ""

    out = []
    if str(row.get("fmt") or "").lower() != "xisf":
        path = Path(str(row.get("path") or ""))
        if path.name and path.with_suffix(".xisf").exists():
            return [f"a .fits copy of {path.stem}.xisf, which calibration uses"]   # a twin
        out.append(f"not XISF (.{row.get('fmt') or '?'}): only .xisf masters are matched")
    for key in ("gain", "offset"):
        if missing(row.get(key)):
            out.append(f"no {key.upper()} in its header")
    if missing(row.get("date")):
        out.append("no date (none in its name or header)")
    if kind == "FLAT" and missing(row.get("filter")):
        out.append("no FILTER in its header")
    if kind == "DARK" and missing(row.get("exptime")):
        out.append("no EXPTIME in its header")
    return out


TWIN = "a .fits copy"


def is_twin(item: Mapping[str, Any]) -> bool:
    return any(r.startswith(TWIN) for r in item["reasons"])


def check(config: Mapping[str, Any], kinds: Iterable[str] = ("FLAT", "DARK"),
          db_path: Optional[Path] = None, sync: bool = True) -> List[Dict[str, Any]]:
    """Masters calibration can never pick: [{kind, path, name, reasons, bytes, modified, header}],
    flats first, then by name."""
    from astro_utils.fits_helpers import list_master_files, master_index_row
    from skystack_db import SkyStackDatabase

    out: List[Dict[str, Any]] = []
    with SkyStackDatabase(Path(db_path or _db_path())) as db:
        for kind in kinds:
            kind = kind.upper()
            folder = master_dir(config, kind)
            if folder is None or not folder.exists():
                continue
            if sync:
                db.sync_master_calibrations(folder, kind)
            indexed = {str(r["path"]): r for r in db.master_calibrations_frame(kind, folder).to_dict("records")}
            for p in list_master_files(folder):
                row = indexed.get(str(p))
                if row is None:   # left out of the index: read why
                    try:
                        row = master_index_row(p, kind)
                    except RuntimeError as e:
                        row, why = {}, [f"unreadable header ({e})"]
                    else:
                        why = reasons(kind, row)
                else:
                    why = reasons(kind, row)
                if not why:
                    continue
                st = p.stat()
                out.append({"kind": kind, "path": str(p), "name": p.name, "reasons": why, "bytes": st.st_size,
                            "modified": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
                            "header": {k: _plain(row.get(k)) for k in
                                       ("filter", "gain", "offset", "exptime", "temp", "rot", "date")}})
    return out


def _plain(v):
    if v is None:
        return None
    try:
        if v != v:   # NaN / NaT
            return None
    except (TypeError, ValueError):
        pass
    if hasattr(v, "isoformat"):
        return v.isoformat()[:10]
    return v.item() if hasattr(v, "item") else v


def log_path(config: Mapping[str, Any]) -> Path:
    from skystack import jobs, layout

    root = layout.data_root(config)
    return Path(root) / LOG if root else jobs.DEFAULT_JOBS_DIR / "removed_masters.json"


def removals(config: Mapping[str, Any]) -> List[Dict[str, Any]]:
    try:
        return json.loads(log_path(config).read_text(encoding="utf-8")).get("removed", [])
    except (OSError, ValueError):
        return []


def remove(config: Mapping[str, Any], paths: Iterable[str], by: Optional[str] = None,
           permanent: bool = False, db_path: Optional[Path] = None) -> Dict[str, Any]:
    """Remove these masters (each checked again: one that can be picked now is kept), with
    their .sources.json sidecars; their index rows go at the next sync. Returns
    {removed: [names], kept: [names], failed: [names], bytes, how}."""
    from skystack.calibration_sources import sidecar_path

    wanted = {str(Path(p)) for p in paths}
    kinds = {k for k in KINDS if any(Path(p).parent == master_dir(config, k) for p in wanted)}
    found = {x["path"]: x for x in check(config, kinds, db_path)}
    if not permanent:
        try:
            from send2trash import send2trash
        except ImportError:
            raise RuntimeError("send2trash is not installed; install it, or remove permanently")
    how = "permanently" if permanent else "recycle bin"
    result = {"removed": [], "kept": [], "failed": [], "bytes": 0, "how": how}
    entries = []
    for p in sorted(wanted):
        item = found.get(p)
        if item is None:
            result["kept"].append(Path(p).name)   # usable after all (or gone already)
            continue
        try:
            for f in (Path(p), sidecar_path(Path(p))):
                if f.exists():
                    f.unlink() if permanent else send2trash(str(f))
        except OSError as e:
            logger.warning("Couldn't remove %s: %s", p, e)
            result["failed"].append(Path(p).name)
            continue
        result["removed"].append(item["name"])
        result["bytes"] += item["bytes"]
        entries.append({**item, "removed": datetime.now().isoformat(timespec="seconds"),
                        "by": by or "owner", "how": how})
    if entries:
        lp = log_path(config)
        lp.parent.mkdir(parents=True, exist_ok=True)
        data = {"removed": removals(config) + entries}
        tmp = lp.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
        tmp.replace(lp)
        logger.info("Removed %d master(s) calibration could never use (%.1f GB, %s); logged in %s",
                    len(entries), result["bytes"] / 1e9, how, lp)
    return result
