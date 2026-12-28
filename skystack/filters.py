"""Filter order for tables and previews: broadband first (L, R, G, B), then narrowband
(H, S, O), then anything else by name."""
from __future__ import annotations

from typing import Iterable, List, Optional, Tuple

BROADBAND = ("L", "R", "G", "B")
NARROWBAND = ("H", "S", "O")

ALIASES = {
    "l": "L", "lum": "L", "luminance": "L", "clear": "L",
    "r": "R", "red": "R", "g": "G", "green": "G", "b": "B", "blue": "B",
    "h": "H", "ha": "H", "halpha": "H", "h-alpha": "H", "hα": "H",
    "s": "S", "sii": "S", "s2": "S", "s-ii": "S",
    "o": "O", "oiii": "O", "o3": "O", "o-iii": "O",
}


def canonical(name: Optional[str]) -> Optional[str]:
    """'Ha' -> 'H', 'OIII' -> 'O', 'Lum' -> 'L'; None for anything else."""
    return ALIASES.get(str(name or "").strip().lower().replace(" ", ""))


def is_narrowband(name: Optional[str]) -> bool:
    return canonical(name) in NARROWBAND


def sort_key(name: Optional[str]) -> Tuple[int, int, str]:
    c = canonical(name)
    if c in BROADBAND:
        return (0, BROADBAND.index(c), str(name))
    if c in NARROWBAND:
        return (1, NARROWBAND.index(c), str(name))
    return (2, 0, str(name or ""))


def sort_filters(names: Iterable[Optional[str]]) -> List[Optional[str]]:
    return sorted(names, key=sort_key)


def band(name: Optional[str]) -> str:
    """'Broadband', 'Narrowband' or 'Other'."""
    return ("Broadband", "Narrowband", "Other")[sort_key(name)[0]]
