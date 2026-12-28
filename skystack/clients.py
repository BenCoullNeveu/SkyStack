"""Which client each client target is for, so the dashboard can group them like projects.

A client target (under Client Data/, or named "<target> for <client>") belongs to:

    the client the owner set for it        <data_root>/clients.json
    else the <client> of "<target> for <client>"
    else nobody yet (listed on its own until the owner sets one)

Client names match whatever their case or spacing ("jesse  fowl" joins "Jesse Fowl");
a group shows the spelling most of its targets use. Setting or renaming clients is
the owner's (the dashboard only offers it to them). SkyShare's own targets (Data/)
have no client.
"""
from __future__ import annotations

import json
import logging
import re
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

logger = logging.getLogger(__name__)

STORE = "clients.json"
_FOR = re.compile(r"\S\s+for\s+(.+)$", re.IGNORECASE)


def store_path(config: Mapping[str, Any]) -> Optional[Path]:
    from skystack import layout

    root = layout.data_root(config)
    return Path(root) / STORE if root else None


def _load(config: Mapping[str, Any]) -> Dict[str, Any]:
    p = store_path(config)
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p and p.exists() else {}
    except (OSError, ValueError):
        return {}


def _save(config: Mapping[str, Any], data: Mapping[str, Any]) -> None:
    p = store_path(config)
    if p is None:
        raise RuntimeError("Client groups need data_root in config.yaml")
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(p)


def clean(name: Optional[str]) -> str:
    """'  jesse   Fowl ' -> 'jesse Fowl' (spacing only; case is matched, not changed)."""
    return " ".join(str(name or "").split())


def _key(name: str) -> str:
    return clean(name).casefold()


def named_client(target: str) -> Optional[str]:
    """The <client> of "<target> for <client>"."""
    m = _FOR.search(str(target or "").strip())
    return (clean(m.group(1)) or None) if m else None


def assigned(config: Mapping[str, Any]) -> Dict[str, str]:
    """{target: client} as set by the owner ("" = set to no client)."""
    return dict(_load(config).get("targets") or {})


def client_of(config: Mapping[str, Any], target: str, assignments: Optional[Mapping[str, str]] = None,
              client_target: Optional[bool] = None) -> Optional[str]:
    """The client a target is for, or None (SkyShare's own, or not set yet)."""
    from skystack import layout

    if client_target is None:
        client_target = layout.is_client(config, target)
    if not client_target:
        return None
    assignments = assigned(config) if assignments is None else assignments
    if target in assignments:
        return clean(assignments[target]) or None
    return named_client(target)


def set_client(config: Mapping[str, Any], target: str, client: Optional[str], by: Optional[str] = None) -> None:
    """Set (or with None/"" clear) the client a target is for."""
    data = _load(config)
    targets = data.setdefault("targets", {})
    client = clean(client)
    if not client and named_client(target) is None:
        targets.pop(target, None)   # nothing to override
    else:
        targets[target] = client
    data.setdefault("history", []).append({"target": target, "client": client or None, "by": by or "owner",
                                           "when": datetime.now().isoformat(timespec="seconds")})
    data["history"] = data["history"][-500:]
    _save(config, data)
    logger.info("%s: client %s by %s", target, repr(client) if client else "cleared", by or "owner")


def set_clients(config: Mapping[str, Any], changes: Mapping[str, Optional[str]], by: Optional[str] = None) -> int:
    """Several at once ({target: client or None}). Returns how many changed."""
    n = 0
    for target, client in changes.items():
        if clean(client) != clean(client_of(config, target, client_target=True)):
            set_client(config, target, client, by)
            n += 1
    return n


def rename_client(config: Mapping[str, Any], old: str, new: str, targets: Iterable[str],
                  by: Optional[str] = None) -> int:
    """Every one of these targets that is old's becomes new's. Returns how many."""
    new = clean(new)
    if not new:
        raise ValueError("The client needs a name")
    moved = [t for t in targets if _key(client_of(config, t, client_target=True) or "") == _key(old)]
    for t in moved:
        set_client(config, t, new, by)
    return len(moved)


def forget_target(config: Mapping[str, Any], old: str, new: str) -> None:
    """After a target is renamed: its client stays its client."""
    data = _load(config)
    targets = data.setdefault("targets", {})
    was = client_of(config, old, targets, client_target=True)
    if old not in targets and new not in targets and was is None:
        return   # nothing stored either way
    targets.pop(old, None)
    if was and _key(named_client(new) or "") != _key(was):
        targets[new] = was   # the new name doesn't say whose it is: keep it
    else:
        targets.pop(new, None)
    _save(config, data)


def drop(config: Mapping[str, Any], target: str) -> None:
    """Forget a target that no longer exists (e.g. an undone split removed it)."""
    data = _load(config)
    if target in (data.get("targets") or {}):
        data["targets"].pop(target)
        _save(config, data)


def groups(config: Mapping[str, Any], names: Iterable[str], client_targets: Optional[Iterable[str]] = None
           ) -> Dict[str, List[str]]:
    """{client: their targets, in the order of names}, clients in the order their first
    target comes. A client's name is spelled as most of their targets have it."""
    from skystack import layout

    names = list(names)
    client_set = set(client_targets) if client_targets is not None else {n for n in names
                                                                          if layout.is_client(config, n)}
    assignments = assigned(config)
    by_key: Dict[str, List[str]] = {}
    spellings: Dict[str, Counter] = {}
    for n in names:
        c = client_of(config, n, assignments, client_target=n in client_set)
        if not c:
            continue
        by_key.setdefault(_key(c), []).append(n)
        spellings.setdefault(_key(c), Counter())[c] += 1
    return {spellings[k].most_common(1)[0][0]: members for k, members in by_key.items()}


def known(config: Mapping[str, Any], names: Iterable[str]) -> List[str]:
    """Every client name in use, sorted (for picking one)."""
    return sorted(groups(config, names), key=str.casefold)
