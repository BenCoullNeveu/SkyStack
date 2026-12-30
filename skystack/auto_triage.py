"""Automatic triage: the triage page's suggested cuts ("Suggest all"), applied without a review.

Client targets triage this way by default (auto_triage.client_targets): the run goes on
through stacking, post-processing, continuum subtraction and the colour image(s), and
stops before the client export, so the result can be checked (and raw files added)
before anything goes to the client.

The cuts, per filter/exposure group, as the page suggests them (robust sigma = 1.4826 x
MAD of the group's measured frames):

    eccentricity above 0.65
    star count below median - 1.5 sigma
    FWHM above median + 2 sigma

In "Full automatique" (skystack/full_auto.py) only, two more cuts, against the frame's own
night within the group (nights with and without the Moon don't compare):

    background (median) above the night's median + 4 sigma, and at least 30 % above it
    PSF SNR below the night's median - 4 sigma, and at least 30 % below it

(snr_sigma does the same on the SNR estimate; off by default, it barely moves with clouds.)

Frames without metrics are kept. The decisions are saved like a reviewer's
(TRIAGE/decisions/<session>_auto.json), so the manual triage (the backup, for clouds and
the like the cuts miss) can start from them. Rejected frames always go to REJECTED/
(never deleted, whatever remote_triage.delete_rejected says), so that review can bring
them back.

When a manual triage replaces an auto one (and stacks), the auto triage's results are
removed: the masters it stacked (set aside in MASTERS/superseded/ by the new stack), and
the post-processed masters, continuum-subtracted masters and colour images made from
them (drop_auto_results).
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

logger = logging.getLogger(__name__)

REVIEWER = "auto (suggested cuts)"
DEFAULT_RULES = {"eccentricity": 0.65, "stars_sigma": 1.5, "fwhm_sigma": 2.0,
                 "median_sigma": 4.0, "psf_snr_sigma": 4.0, "snr_sigma": None, "min_deviation": 0.3}
NIGHT_CUTS = (("median", "low", "median_sigma"), ("psf_snr", "high", "psf_snr_sigma"),
              ("snr", "high", "snr_sigma"))      # Full automatique only, per night
MIN_GROUP_FOR_SIGMA = 3      # a robust sigma from fewer frames means nothing
WARN_REJECTED_FRACTION = 0.4


def settings(config: Mapping[str, Any]) -> Dict[str, Any]:
    cfg = dict(config.get("auto_triage", {}) or {})
    return {"client_targets": bool(cfg.get("client_targets", True)),
            "color": bool(cfg.get("color", True)),
            "rules": {**DEFAULT_RULES, **(cfg.get("rules") or {})}}


def is_default_for(config: Mapping[str, Any], target: str) -> bool:
    """Whether this target's runs triage automatically by default (client targets)."""
    from skystack.pipeline import is_client_target

    return settings(config)["client_targets"] and is_client_target(config, target)


def group_of(filt, exptime) -> str:
    """The triage page's filter/exposure group name ("Ha · 300s"), so its metric cuts carry over."""
    try:
        n = float(exptime)
        exp = f"{n:g}s" if n == n else ""
    except (TypeError, ValueError):
        exp = ""
    return " · ".join(x for x in (filt or "no filter", exp) if x)


def _robust(values: List[float], better: str, k: float) -> Optional[float]:
    """The page's robustSuggest: (upper) median -/+ k x 1.4826 x MAD."""
    v = sorted(values)
    if not v:
        return None
    med = v[len(v) // 2]
    dev = sorted(abs(x - med) for x in v)
    sigma = 1.4826 * dev[len(dev) // 2]
    return med + k * sigma if better == "low" else med - k * sigma


def _value(row: Mapping[str, Any], key: str) -> Optional[float]:
    v = (row.get("metrics") or {}).get(key)
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def suggest_cuts(rows: Iterable[Mapping[str, Any]], rules: Optional[Mapping[str, Any]] = None
                 ) -> Dict[str, Dict[str, float]]:
    """{group: {metric: threshold}} for frames {filter, exptime, metrics}."""
    rules = {**DEFAULT_RULES, **(rules or {})}
    groups: Dict[str, List[Mapping[str, Any]]] = {}
    for r in rows:
        groups.setdefault(group_of(r.get("filter"), r.get("exptime")), []).append(r)
    out = {}
    for g, members in groups.items():
        cuts = {}
        if rules.get("eccentricity") is not None and any(_value(r, "eccentricity") is not None for r in members):
            cuts["eccentricity"] = float(rules["eccentricity"])
        for key, better, k in (("stars", "high", rules.get("stars_sigma")), ("fwhm", "low", rules.get("fwhm_sigma"))):
            vals = [v for v in (_value(r, key) for r in members) if v is not None]
            if k is None or len(vals) < MIN_GROUP_FOR_SIGMA:
                continue
            s = _robust(vals, better, float(k))
            if s is not None:
                cuts[key] = round(s, 4)
        if cuts:
            out[g] = cuts
    return out


def suggest_night_cuts(rows: Iterable[Mapping[str, Any]], rules: Optional[Mapping[str, Any]] = None
                       ) -> Dict[str, Dict[str, Dict[str, float]]]:
    """{group: {night: {metric: threshold}}}: the NIGHT_CUTS, a robust sigma within each night
    of a group. A threshold is never closer to the median than min_deviation (0.3 = 30 %):
    on a steady night sigma is under 1 % and would reject good frames."""
    rules = {**DEFAULT_RULES, **(rules or {})}
    floor = float(rules.get("min_deviation") or 0)
    nights: Dict[tuple, List[Mapping[str, Any]]] = {}
    for r in rows:
        nights.setdefault((group_of(r.get("filter"), r.get("exptime")), str(r.get("night"))), []).append(r)
    out: Dict[str, Dict[str, Dict[str, float]]] = {}
    for (g, night), members in nights.items():
        for key, better, rule in NIGHT_CUTS:
            vals = [v for v in (_value(r, key) for r in members) if v is not None]
            if rules.get(rule) is None or len(vals) < MIN_GROUP_FOR_SIGMA:
                continue
            med = _robust(vals, better, 0)
            s = _robust(vals, better, float(rules[rule]))
            s = max(s, med * (1 + floor)) if better == "low" else min(s, med * (1 - floor))
            out.setdefault(g, {}).setdefault(night, {})[key] = float(f"{s:.6g}")   # backgrounds are ~0.0005
    return out


def failures(row: Mapping[str, Any], cuts: Mapping[str, Mapping[str, float]],
             night_cuts: Optional[Mapping[str, Mapping[str, Mapping[str, float]]]] = None) -> List[str]:
    from skystack.frame_metrics import METRICS

    out = []
    group = group_of(row.get("filter"), row.get("exptime"))
    limits = {**(cuts.get(group) or {}), **(((night_cuts or {}).get(group) or {}).get(str(row.get("night"))) or {})}
    for key, limit in limits.items():
        v = _value(row, key)
        if v is None:
            continue
        low = METRICS[key].better == "low"
        if (v > limit) if low else (v < limit):
            out.append(f"{METRICS[key].label} {v:.3g} {'>' if low else '<'} {limit:.3g}")
    return out


def night_medians(rows: Iterable[Mapping[str, Any]], rejected: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """Per group and night: frames, rejected, and the median background, PSF SNR and stars. A
    night bad from start to end trips no relative cut: these are for whoever checks it."""
    nights: Dict[tuple, List[Mapping[str, Any]]] = {}
    for r in rows:
        nights.setdefault((group_of(r.get("filter"), r.get("exptime")), str(r.get("night"))), []).append(r)
    out = []
    for (g, night), members in sorted(nights.items()):
        entry = {"group": g, "night": night, "frames": len(members),
                 "rejected": sum(r["key"] in rejected for r in members)}
        for key in ("median", "psf_snr", "stars"):
            entry[key] = _robust([v for v in (_value(r, key) for r in members) if v is not None], "low", 0)
        out.append(entry)
    return out


def decide(rows: List[Mapping[str, Any]], rules: Optional[Mapping[str, Any]] = None,
           night_cuts: bool = False) -> Dict[str, Any]:
    """{cuts, night_cuts, rejected: {key: [reasons]}, groups: {group: {total, rejected}}, nights}
    for frames {key, filter, exptime, night, metrics}. night_cuts: the background and SNR cuts
    too (Full automatique)."""
    cuts = suggest_cuts(rows, rules)
    per_night = suggest_night_cuts(rows, rules) if night_cuts else {}
    rejected, groups = {}, {}
    for r in rows:
        g = groups.setdefault(group_of(r.get("filter"), r.get("exptime")), {"total": 0, "rejected": 0, "measured": 0})
        g["total"] += 1
        g["measured"] += bool(r.get("metrics"))
        why = failures(r, cuts, per_night)
        if why:
            rejected[r["key"]] = why
            g["rejected"] += 1
    for name, g in groups.items():
        if g["total"] and g["rejected"] / g["total"] > WARN_REJECTED_FRACTION:
            logger.warning("Auto triage: %s: %d of %d frames rejected -- check it in the manual triage",
                           name, g["rejected"], g["total"])
    return {"cuts": cuts, "night_cuts": per_night, "rejected": rejected, "groups": groups,
            "nights": night_medians(rows, rejected)}


# ---------------------------------------------------------------------------
# A manual triage replacing an auto one
# ---------------------------------------------------------------------------

def downstream_files(paths) -> List[Path]:
    """What was made from the current masters: post-processed masters, continuum-subtracted
    masters, colour images (JPEG and XISF)."""
    from skystack import color
    from skystack import continuum as CS
    from skystack.pipeline import processed_masters

    return sorted({*processed_masters(paths), *CS.continuum_files(paths), *color.color_files(paths)})


def _remove(files: Iterable[Path], permanent: bool) -> int:
    n = 0
    for p in files:
        p = Path(p)
        if not p.exists():
            continue
        try:
            if permanent:
                p.unlink()
            else:
                from send2trash import send2trash
                send2trash(str(p))
        except ImportError:
            p.unlink()
        except OSError as e:
            logger.warning("Couldn't remove %s: %s", p.name, e)
            continue
        n += 1
    return n


def drop_auto_results(config: Mapping[str, Any], paths, superseded_ids: Iterable[str] = (),
                      downstream: Iterable[Path] = ()) -> Dict[str, Any]:
    """Remove an auto triage's results once a manual triage has stacked in their place: the
    masters it made (the superseded sets the new stack made, superseded_ids) and the files
    made from them (downstream, listed before the new stack's post-processing and colour
    images). To the Recycle Bin unless stacking.remove_superseded_permanently."""
    from skystack import datasets
    from skystack.pipeline import load_state, save_state

    permanent = bool((config.get("stacking", {}) or {}).get("remove_superseded_permanently", False))
    out = {"masters": 0, "downstream": 0}
    ids = [i for i in superseded_ids]
    if ids:
        try:
            done = datasets.remove(paths, ids=ids, by="manual triage replaced the auto triage", permanent=permanent)
            out["masters"] = done["removed"]
        except Exception as e:   # never fail the run over its clean-up
            logger.warning("Couldn't remove the auto triage's masters: %s", e)
    out["downstream"] = _remove(downstream, permanent)
    state = load_state(paths)
    auto = state.pop("auto_results", None)
    if auto:
        state["auto_results_replaced"] = {**auto, "removed": out}
    save_state(paths, state)
    logger.info("Manual triage replaced the auto triage: removed its %d master file(s) and %d file(s) made from "
                "them", out["masters"], out["downstream"])
    return out
