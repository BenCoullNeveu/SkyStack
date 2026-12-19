"""Masters chosen by hand for particular lights, instead of the automatic match.

Useful when the automatic flat is wrong for part of a night, e.g. the camera
rotation changed after a meridian flip (the camera knocked the pier) so the
evening's flat no longer fits.

Kept per target in CALIBRATED/<target>/calibration_overrides.json:

    {"lights": {"<raw light path, lower case>": {
        "light": "<raw light path>", "name": "<file name>", "date_obs": "...",
        "flat": "<master path>" | "none",   # absent: the automatic match
        "dark": "<master path>" | "none",
        "by": "owner", "at": "...", "applied": "<time>" | null}}}

A light whose entry isn't "applied" yet is recalibrated by the next calibrate
run, even if it's calibrated already; then it's marked applied. Setting a light
back to automatic leaves an entry with no flat/dark until that recalibration,
then the entry goes.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

FILE = "calibration_overrides.json"
NONE = "none"          # calibrate without this master
AUTO = None            # back to the automatic match
KEEP = "keep"          # leave this master's choice as it is


def _key(light) -> str:
    return str(Path(light)).lower()


def path(cal_dir: Path) -> Path:
    return Path(cal_dir) / FILE


def load(cal_dir: Path) -> Dict[str, Dict[str, Any]]:
    """{light key: entry}."""
    try:
        return json.loads(path(cal_dir).read_text(encoding="utf-8")).get("lights") or {}
    except (OSError, ValueError):
        return {}


def _save(cal_dir: Path, lights: Mapping[str, Any]) -> None:
    p = path(cal_dir)
    if not lights:
        p.unlink(missing_ok=True)
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"lights": dict(lights)}, indent=2), encoding="utf-8")
    tmp.replace(p)


def set_masters(cal_dir: Path, lights: Iterable[Mapping[str, Any]], flat: Optional[str] = KEEP,
                dark: Optional[str] = KEEP, by: Optional[str] = None) -> int:
    """Choose the masters for these lights ({"light", "date_obs"} each). flat/dark:
    a master path, NONE, AUTO (back to the automatic match) or KEEP. Returns how
    many lights changed; they're recalibrated by the next calibrate run."""
    data = load(cal_dir)
    changed = 0
    for light in lights:
        k = _key(light["light"])
        old = data.get(k) or {}
        new = {kk: v for kk, v in old.items() if kk in ("flat", "dark")}
        for kind, choice in (("flat", flat), ("dark", dark)):
            if choice == KEEP:
                continue
            if choice is AUTO:
                new.pop(kind, None)
            else:
                new[kind] = str(choice)
        if {kk: old.get(kk) for kk in ("flat", "dark")} == {kk: new.get(kk) for kk in ("flat", "dark")}:
            continue
        if not old and not new:
            continue
        data[k] = {"light": str(light["light"]), "name": Path(light["light"]).name,
                   "date_obs": light.get("date_obs"), **new, "by": by or "owner",
                   "at": datetime.now().isoformat(timespec="seconds"), "applied": None}
        changed += 1
    _save(cal_dir, data)
    return changed


def request_recalibration(cal_dir: Path, lights: Iterable, by: Optional[str] = None,
                          reason: Optional[str] = None) -> int:
    """Have the next calibrate run redo these lights (e.g. their header changed), keeping any
    masters chosen by hand. Lights that aren't calibrated yet are simply calibrated."""
    data = load(cal_dir)
    now = datetime.now().isoformat(timespec="seconds")
    for light in lights:
        entry = light if isinstance(light, Mapping) else {"light": str(light)}
        k = _key(entry["light"])
        old = data.get(k) or {}
        data[k] = {"light": str(entry["light"]), "name": Path(entry["light"]).name,
                   "date_obs": entry.get("date_obs") or old.get("date_obs"),
                   **{kk: old[kk] for kk in ("flat", "dark") if kk in old},
                   "by": by or "owner", "at": now, "reason": reason, "applied": None}
    _save(cal_dir, data)
    return len(data)


def for_light(overrides: Mapping[str, Any], light, date_obs=None) -> Optional[Dict[str, Any]]:
    """The entry for a raw light: by path, or by file name and DATE-OBS if the light moved."""
    entry = overrides.get(_key(light))
    if entry is not None:
        return entry
    if date_obs:
        name = Path(light).name.lower()
        return next((e for e in overrides.values() if str(e.get("name", "")).lower() == name
                     and str(e.get("date_obs") or "")[:19] == str(date_obs)[:19]), None)
    return None


def pending(overrides: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """Entries the next calibrate run still has to apply."""
    return [e for e in overrides.values() if not e.get("applied")]


def apply(entry: Optional[Mapping[str, Any]], flat, dark, missing: List[str]
          ) -> Tuple[Optional[Path], Optional[Path], List[str], List[str]]:
    """(flat, dark, missing, gone): the automatic choice with the hand-picked masters
    put in. gone: hand-picked masters whose file no longer exists (the light is skipped)."""
    missing, gone = list(missing), []
    if not entry:
        return flat, dark, missing, gone
    chosen = {"flat": flat, "dark": dark}
    for kind in ("flat", "dark"):
        if kind not in entry:
            continue
        value = entry[kind]
        if kind in missing:
            missing.remove(kind)
        if value == NONE:
            chosen[kind] = None
        elif Path(value).exists():
            chosen[kind] = Path(value)
        else:
            chosen[kind] = None
            missing.append(kind)
            gone.append(value)
    return chosen["flat"], chosen["dark"], missing, gone


def mark_applied(cal_dir: Path, lights: Iterable) -> None:
    """These lights were recalibrated with their entries; entries back to automatic go."""
    data = load(cal_dir)
    now = datetime.now().isoformat(timespec="seconds")
    for light in lights:
        k = _key(light)
        e = data.get(k)
        if e is None:
            k = next((kk for kk, v in data.items() if _key(v.get("light", "")) == k), None)
            e = data.get(k) if k else None
        if e is None:
            continue
        if "flat" in e or "dark" in e:
            e["applied"] = now
        else:
            data.pop(k)
    _save(cal_dir, data)


def describe(value: Optional[str]) -> str:
    if value is None:
        return "automatic"
    return "none" if value == NONE else Path(value).name
