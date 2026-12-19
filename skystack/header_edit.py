"""Change a FITS keyword on raw lights, with a permanent record of the true values.

E.g. after the camera got knocked mid-night: set the rotation of the lights taken
after it to the rotation of the flats that match them, so the automatic match
picks those flats. The raw files are changed in place, and the lights are queued
for recalibration (calibration_overrides.request_recalibration).

Every change -- and every undo -- is appended to LIGHT/<target>/fits_header_changes.jsonl,
beside the raw lights (so it moves with them). That file is only ever appended to:
nothing in SkyStack rewrites or deletes it. Its first entry for a light and keyword
holds the value the camera wrote ("true"), which undo puts back. Each change also
adds a HISTORY card with the old and new value to the header itself.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from skystack import calibration_overrides as ovr

LOG = "fits_header_changes.jsonl"
_MISSING = "(not in header)"     # recorded as the old value when the keyword wasn't there


def log_path(light_root: Path) -> Path:
    return Path(light_root) / LOG


def load(light_root: Path) -> List[Dict[str, Any]]:
    """Every change and undo on record, oldest first."""
    out = []
    try:
        lines = log_path(light_root).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue   # a damaged line never hides the others
    return out


def _append(light_root: Path, entries: List[Dict[str, Any]]) -> None:
    p = log_path(light_root)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e, default=str) + "\n")
        f.flush()


def parse_value(text: str):
    """'120.5' -> 120.5, '100' -> 100, anything else stays text."""
    text = str(text).strip()
    for cast in (int, float):
        try:
            return cast(text)
        except ValueError:
            continue
    return text


def _entry(light) -> Dict[str, Any]:
    return light if isinstance(light, dict) else {"light": str(light)}


def _same_light(e: Dict[str, Any], light: Dict[str, Any]) -> bool:
    """By path, or by file name and DATE-OBS if the lights were moved since."""
    if str(Path(e["light"])).lower() == str(Path(light["light"])).lower():
        return True
    return (Path(e["light"]).name.lower() == Path(light["light"]).name.lower() and bool(light.get("date_obs"))
            and str(e.get("date_obs") or "")[:19] == str(light["date_obs"])[:19])


def history(light_root: Path, light) -> List[Dict[str, Any]]:
    light = _entry(light)
    return [e for e in load(light_root) if _same_light(e, light)]


def true_values(light_root: Path, light) -> Dict[str, Any]:
    """{keyword: value the camera wrote} for the keywords changed on this light."""
    out: Dict[str, Any] = {}
    for e in history(light_root, light):
        out.setdefault(e["key"], e["old"])
    return out


def changed_keys(light_root: Path, light) -> Dict[str, Tuple[Any, Any]]:
    """{keyword: (true value, current value)} for keywords currently not at their true value."""
    state: Dict[str, Tuple[Any, Any]] = {}
    for e in history(light_root, light):
        true = state[e["key"]][0] if e["key"] in state else e["old"]
        state[e["key"]] = (true, e["new"])
    return {k: v for k, v in state.items() if v[0] != v[1]}


def _set_card(path: Path, key: str, value, note: str):
    from astropy.io import fits

    with fits.open(path, mode="update") as hdul:
        hdr = hdul[0].header
        old = hdr.get(key, _MISSING)
        if value == _MISSING:
            hdr.remove(key, ignore_missing=True)
        else:
            hdr[key] = value
        hdr.add_history(note.format(old=old)[:72])
    return old


def set_keyword(light_root: Path, cal_dir: Path, lights: Iterable, key: str, value,
                by: Optional[str] = None) -> Dict[str, Any]:
    """Set key = value in each light ({"light", "date_obs"} or a path). Returns
    {"changed", "unchanged", "failed": [(light, error)]}."""
    from astropy.io import fits

    key = str(key).strip().upper()
    if not key or len(key) > 8:
        raise ValueError(f"Not a FITS keyword: {key!r} (1-8 characters)")
    now = datetime.now().isoformat(timespec="seconds")
    changed, unchanged, failed = [], 0, []
    for light in map(_entry, lights):
        path = Path(light["light"])
        try:
            if fits.getheader(path).get(key, _MISSING) == value:
                unchanged += 1
                continue
            old = _set_card(path, key, value, f"SkyStack {now[:10]} {key}: {{old}} -> {value}")
        except Exception as e:   # noqa: BLE001 -- report and carry on with the others
            failed.append((str(path), str(e)))
            continue
        # written per light, straight after the file changed: the record never lags the headers
        _append(light_root, [{"at": now, "by": by or "owner", "action": "set", "light": str(path),
                              "name": path.name, "date_obs": light.get("date_obs"), "key": key,
                              "old": old, "new": value}])
        changed.append(light)
    if changed:
        ovr.request_recalibration(cal_dir, changed, by=by, reason=f"{key} changed in the header")
    return {"changed": len(changed), "unchanged": unchanged, "failed": failed}


def undo(light_root: Path, cal_dir: Path, lights: Iterable, by: Optional[str] = None) -> Dict[str, Any]:
    """Put the true (camera-written) value back for every keyword changed on these lights."""
    now = datetime.now().isoformat(timespec="seconds")
    restored, failed, touched = 0, [], []
    for light in map(_entry, lights):
        path = Path(light["light"])
        did = False
        for key, (true, current) in changed_keys(light_root, light).items():
            try:
                old = _set_card(path, key, true, f"SkyStack {now[:10]} {key}: {{old}} -> {true} (restored)")
            except Exception as e:   # noqa: BLE001
                failed.append((str(path), str(e)))
                continue
            _append(light_root, [{"at": now, "by": by or "owner", "action": "undo", "light": str(path),
                                  "name": path.name, "date_obs": light.get("date_obs"), "key": key,
                                  "old": old, "new": true}])
            restored += 1
            did = True
        if did:
            touched.append(light)
    if touched:
        ovr.request_recalibration(cal_dir, touched, by=by, reason="header change undone")
    return {"restored": restored, "failed": failed}
