"""Subframe weighting for stacking.

Presets either use one of ImageIntegration's own weights (PSF signal weight,
or none), or a formula over the metrics SkyStack measured (skystack.db
frame_metrics) -- the same formula as WBPP's (BPP-SubframeAnalyzer.js
computeWeightForLight):

    score = pedestal + FWHM*a + eccentricity*b + SNR*c + stars*s
                     + PSF_signal*ps + PSF_SNR*psfsnr
    a = 1 - (FWHM - min)/(max - min)       b likewise for eccentricity (lower is better)
    c, s = (x - min)/(max - min)           (higher is better)
    ps, psfsnr = x / max

with min/max over the frames of one stacking group (filter/exposure); the
weights are scores / max score. A preset can change a term's scaling with
"scaling": {term: "low" | "high" | "ratio"} -- "DSC weighting" scales every
term min-max:

    33*PSFSignal' + 18*(1 - Ecc') + 18*(1 - FWHM') + 21*SNR' + 10
    (x' = (x - min)/(max - min) within the group) They reach ImageIntegration as a weights
CSV (its CSVWeightsFile weight mode), one "<file>, <weight>" line per frame.
"""
from __future__ import annotations

import copy
import statistics
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

# coefficients per term; "mode": "formula" | "psf_signal" | "none"
PRESETS: Dict[str, Dict[str, Any]] = {
    "psf_signal": {"label": "PixInsight PSF signal weight", "mode": "psf_signal"},
    "none": {"label": "Equal weights (no weighting)", "mode": "none"},
    "nebula": {
        "label": "Nebula: favour signal and noise",
        "mode": "formula",
        "weights": {"fwhm": 10, "eccentricity": 10, "snr": 10, "stars": 0, "psf_signal": 35, "psf_snr": 25},
        "pedestal": 10,
    },
    "galaxy": {
        "label": "Galaxy: favour sharpness (FWHM), then roundness",
        "mode": "formula",
        "weights": {"fwhm": 45, "eccentricity": 20, "snr": 0, "stars": 5, "psf_signal": 0, "psf_snr": 20},
        "pedestal": 10,
    },
    "dsc": {
        "label": "DSC weighting: PSF signal, roundness, sharpness and SNR",
        "mode": "formula",
        "weights": {"psf_signal": 33, "eccentricity": 18, "fwhm": 18, "snr": 21},
        "scaling": {"psf_signal": "high"},   # (x - min)/(max - min), not x/max
        "pedestal": 10,
    },
    "custom": {
        "label": "Custom (stacking.weighting_presets.custom in config.yaml)",
        "mode": "formula",
        "weights": {"fwhm": 20, "eccentricity": 10, "snr": 10, "stars": 10, "psf_signal": 20, "psf_snr": 20},
        "pedestal": 10,
    },
}
DEFAULT_PRESET = "psf_signal"
_TERMS = {   # term -> (metric column, how it's scaled)
    "fwhm": ("fwhm", "low"), "eccentricity": ("eccentricity", "low"), "snr": ("snr", "high"),
    "stars": ("stars", "high"), "psf_signal": ("psf_signal_weight", "ratio"), "psf_snr": ("psf_snr", "ratio"),
}


def presets(config: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Built-in presets merged with stacking.weighting_presets from the config."""
    out = copy.deepcopy(PRESETS)
    for name, override in (((config.get("stacking", {}) or {}).get("weighting_presets")) or {}).items():
        base = out.setdefault(name, {"label": name, "mode": "formula", "weights": {}, "pedestal": 0})
        for k, v in (override or {}).items():
            base[k] = {**base.get(k, {}), **v} if k == "weights" else v
    return out


def preset(config: Mapping[str, Any], name: Optional[str]) -> Dict[str, Any]:
    all_presets = presets(config)
    name = name or ((config.get("stacking", {}) or {}).get("weighting") or DEFAULT_PRESET)
    if name not in all_presets:
        raise ValueError(f"Unknown weighting {name!r}. Available: {sorted(all_presets)}")
    return {"name": name, **all_presets[name]}


def formula_weights(metrics: List[Optional[Mapping[str, Any]]], spec: Mapping[str, Any]) -> List[float]:
    """Weights in (0, 1] for one stacking group, in the order given. Frames without
    metrics get the group's median weight (or 1 if nobody has metrics)."""
    coeffs, pedestal = spec.get("weights") or {}, float(spec.get("pedestal") or 0)
    scaling = spec.get("scaling") or {}

    def values(col):
        return [float(m[col]) for m in metrics if m and m.get(col) is not None]

    ranges = {}
    for term, (col, kind) in _TERMS.items():
        v = values(col)
        if v and coeffs.get(term):
            ranges[term] = (min(v), max(v))

    scores: List[Optional[float]] = []
    for m in metrics:
        if not m:
            scores.append(None)
            continue
        score = pedestal
        for term, (lo, hi) in ranges.items():
            col, kind = _TERMS[term]
            kind = scaling.get(term, kind)
            x = m.get(col)
            if x is None:
                continue
            x = float(x)
            if kind == "low":
                part = 0.0 if hi == lo else 1 - (x - lo) / (hi - lo)
            elif kind == "high":
                part = 0.0 if hi == lo else (x - lo) / (hi - lo)
            else:
                part = 0.0 if hi == 0 else x / hi
            score += float(coeffs[term]) * part
        scores.append(score)
    known = [s for s in scores if s is not None]
    if not known or max(known) <= 0:
        return [1.0] * len(metrics)
    fill = statistics.median(known)
    top = max(known)
    return [round((s if s is not None else fill) / top, 6) for s in scores]


def write_weights_csv(path: Path, files: Iterable[Path], weights: Iterable[float]) -> Path:
    """ImageIntegration's CSV weights file: "<file>, <weight>" per line (paths
    exactly as they appear in the integration's image list)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(f"{Path(f).absolute().as_posix()}, {w:.6f}" for f, w in zip(files, weights)) + "\n",
                    encoding="utf-8")
    return path
