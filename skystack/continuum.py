"""Continuum subtraction of the narrowband masters, with NightPhotons'
PhotometricContinuumSubtraction (PCS, shipped with PixInsight).

PCS measures the same stars in the narrowband master and its broadband
continuum, fits per-channel weights (several broadband channels become one
weighted continuum image) and a scale k, and writes NB - k*(BB - med(BB)).
Defaults: Ha against R; OIII against G and B together (PCS weights them);
SII off (add `S: [R]` under continuum.broadband to turn it on).

Two outputs per channel, both linear, under REGISTERED/<target>/processed/continuum/:
  <master>_contsub.xisf            stars kept (subtraction on the starry images)
  <master>_contsub_starless.xisf   stars removed first (StarXTerminator or StarNet2),
                                   with k and the weights from the starry fit
The colour step uses the _contsub masters for the combinations that mix
narrowband into broadband (HaRGB, ...).

PCS only has a dialog, so the driver run in PixInsight is PCS's own source
(read from the PixInsight install, its final `main();` removed) followed by
a few lines that open the masters, set its ToolParameters and call
continuumSubtract() for each channel.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

from skystack import pipeline as P

logger = logging.getLogger(__name__)

CONTINUUM_DIR = "continuum"
DEFAULT_BROADBAND = {"H": ["R"], "O": ["G", "B"]}
STAR_REMOVAL = {"none": 0, "starxterminator": 1, "starnet2": 2}
STAR_REMOVAL_LABELS = {"starxterminator": "StarXTerminator", "starnet2": "StarNet2",
                       "none": "None (starry output only)"}
SCRIPT_NAME = "continuum_script.js"
DONE_NAME = "continuum_complete.tmp"
RESULT_NAME = "continuum_result.json"
PARAMS_NAME = "continuum_params.json"

_MAIN_CALL = re.compile(r"^main\(\);\s*$", re.MULTILINE)
_FIT_LINE = "    let scale     = optResult.scale;\n"

_DRIVER = r'''
// ---------------------------------------------------------------------------
// SkyStack driver: run PCS on each job in continuum_params.json, no dialog
// ---------------------------------------------------------------------------
var SKY_DIR = "C:/Temp/PixStack/";
var SKY_LAST = null;

function skyWrite(path, text) {
    let f = new File(); f.createForWriting(path); f.outTextLn(text); f.close();
}
function skyOpen(path, id) {
    let w = ImageWindow.open(path);
    if (w.length < 1 || w[0].isNull) throw new Error("Could not open " + path);
    // a master can hold its rejection maps as further images: only the first is wanted
    for (let i = 1; i < w.length; ++i) w[i].forceClose();
    w[0].mainView.id = id;
    return w[0];
}
function skySave(id, path, keywords) {
    let v = View.viewById(id);
    if (v == null || v.isNull) return false;
    v.window.keywords = keywords;
    if (!v.window.saveAs(path, false, false, false, false)) throw new Error("Could not save " + path);
    return true;
}
function skyClose(ids) {
    for (let i = 0; i < ids.length; ++i) {
        let v = View.viewById(ids[i]);
        if (v != null && !v.isNull) v.window.forceClose();
    }
}
function skyMain() {
    let params = JSON.parse(File.readTextFile(SKY_DIR + "continuum_params.json"));
    ToolParameters.starlessEnabled   = params.starless;
    ToolParameters.starRemovalMethod = params.star_removal_method;
    ToolParameters.maxStars          = params.max_stars;
    ToolParameters.maxPeak           = params.max_peak;
    ToolParameters.generatePlot      = false;
    ToolParameters.keepComposite     = false;
    let results = [];
    for (let j = 0; j < params.jobs.length; ++j) {
        let job = params.jobs[j];
        let nbId = "SKY_NB_" + job.channel, starId = nbId + "_sub";
        let ids = [nbId, starId, starId + "_starless"];
        let res = { channel: job.channel, broadband: job.bb_channels, status: "error" };
        try {
            console.noteln("SkyStack continuum: " + job.channel + " - " + job.bb_channels.join("+"));
            let nb = skyOpen(job.nb, nbId);
            ToolParameters.nbStarView = nb.mainView;
            ToolParameters.bbChannels = [];
            for (let i = 0; i < job.bb.length; ++i) {
                let id = "SKY_BB_" + job.channel + "_" + job.bb_channels[i];
                ids.push(id);
                ToolParameters.bbChannels.push({ starView: skyOpen(job.bb[i], id).mainView });
            }
            SKY_LAST = null;
            continuumSubtract();
            let kw = nb.keywords;
            if (skySave(starId, job.out_stars, kw)) {
                res.status = "ok";
                res.stars = job.out_stars;
                if (params.starless && skySave(starId + "_starless", job.out_starless, kw))
                    res.starless = job.out_starless;
                else if (params.starless)
                    res.warning = "no starless output (star removal failed or is not installed)";
            } else {
                res.error = "PCS produced no image (too few stars? see the PixInsight log)";
            }
            if (SKY_LAST != null) {
                res.weights = SKY_LAST.weights; res.scale = SKY_LAST.scale; res.n_stars = SKY_LAST.n;
            }
        } catch (e) {
            res.error = "" + e;
        }
        results.push(res);
        skyClose(ids);
    }
    skyWrite(SKY_DIR + "continuum_result.json", JSON.stringify(results));
}
try {
    skyMain();
    skyWrite(SKY_DIR + "continuum_complete.tmp", "done");
} catch (e) {
    skyWrite(SKY_DIR + "continuum_complete.tmp", "error: " + e);
}
'''


def pcs_source_path(config: Mapping[str, Any]) -> Path:
    from skystack.color import pixinsight_exe
    return pixinsight_exe(config).parent.parent / "src" / "scripts" / "NightPhotons" / "PhotometricContinuumSubtraction.js"


def build_script(pcs_source: str) -> str:
    """PCS's functions without its dialog, plus the SkyStack driver."""
    if len(_MAIN_CALL.findall(pcs_source)) != 1:
        raise RuntimeError("PhotometricContinuumSubtraction.js: its main() call wasn't found (new version?)")
    source = _MAIN_CALL.sub("// main(); -- removed by SkyStack", pcs_source)
    if source.count(_FIT_LINE) == 1:   # also report the fitted weights and k
        source = source.replace(_FIT_LINE, _FIT_LINE +
                                "    SKY_LAST = { weights: weights, scale: scale, n: validNB.length };\n")
    return source + _DRIVER


def settings(config: Mapping[str, Any], star_removal: Optional[str] = None) -> Dict[str, Any]:
    cfg = dict(config.get("continuum", {}) or {})
    removal = (star_removal or cfg.get("star_removal") or "starxterminator").lower()
    if removal not in STAR_REMOVAL:
        raise ValueError(f"Unknown star removal {removal!r} (choose from {', '.join(STAR_REMOVAL)})")
    broadband = {str(k).upper(): [str(c).upper() for c in (v or [])]
                 for k, v in (cfg.get("broadband") or DEFAULT_BROADBAND).items()}
    return {"star_removal": removal, "broadband": broadband,
            "max_stars": int(cfg.get("max_stars", 400)), "max_peak": float(cfg.get("max_peak", 0.8)),
            "timeout_s": float(cfg.get("timeout_s", 3600))}


def plan(masters: Mapping[str, Path], broadband: Mapping[str, List[str]],
         channels: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
    """[{channel, nb, bb_channels, bb}] for the narrowband masters that have at
    least one of their broadband channels. O with only G (or only B) still runs."""
    wanted = {c.upper() for c in channels} if channels else None
    jobs = []
    for nb, bbs in broadband.items():
        if nb not in masters or (wanted is not None and nb not in wanted):
            continue
        have = [b for b in bbs if b in masters]
        if have:
            jobs.append({"channel": nb, "nb": masters[nb], "bb_channels": have, "bb": [masters[b] for b in have]})
    return jobs


def available(paths: "P.TargetPaths", config: Mapping[str, Any]) -> List[Dict[str, Any]]:
    from skystack.color import color_masters
    return plan(color_masters(paths), settings(config)["broadband"])


def output_paths(paths: "P.TargetPaths", master: Path) -> Dict[str, Path]:
    d = paths.processed_dir / CONTINUUM_DIR
    return {"stars": d / f"{master.stem}_contsub.xisf", "starless": d / f"{master.stem}_contsub_starless.xisf"}


def continuum_masters(paths: "P.TargetPaths") -> Dict[str, Dict[str, Path]]:
    """{channel: {"stars": path, "starless"?: path}} for the current masters' subtracted versions."""
    from skystack.color import color_masters

    out: Dict[str, Dict[str, Path]] = {}
    for ch, master in color_masters(paths).items():
        found = {k: p for k, p in output_paths(paths, master).items() if p.exists()}
        if "stars" in found:
            out[ch] = found
    return out


def continuum_files(paths: "P.TargetPaths") -> List[Path]:
    """The continuum-subtracted masters, starless ones first."""
    d = paths.processed_dir / CONTINUUM_DIR
    files = d.glob("*.xisf") if d.exists() else []
    return sorted(files, key=lambda p: (not p.stem.endswith("_starless"), p.name))


def continuum_previews(paths: "P.TargetPaths") -> Dict[Path, Optional[Path]]:
    """{continuum-subtracted master: its preview JPEG, or None if not made (or out of date)}."""
    from skystack.target_summary import preview_path

    out = {}
    for f in continuum_files(paths):
        jpg = preview_path(f)
        out[f] = jpg if jpg.exists() and jpg.stat().st_mtime >= f.stat().st_mtime else None
    return out


def make_previews(paths: "P.TargetPaths", force: bool = False) -> List[Path]:
    from skystack.target_summary import make_previews as _make
    return _make(continuum_files(paths), force=force)


def _run_pcs(config: Mapping[str, Any], script: Path, timeout_s: float) -> None:
    """Run the driver in SkyStack's PixInsight instance (GPU choice, log file, crash detection)."""
    from astro_utils.pixinsight_cli import _run_reporting_script, CONFIG_DIR
    from skystack.backends import select_backend

    backend = select_backend(config)
    backend.start()
    try:
        _run_reporting_script(script, CONFIG_DIR / DONE_NAME, getattr(backend, "_instance", None),
                              timeout_s, "continuum subtraction")
    finally:
        backend.stop()


def stage_continuum(config: Mapping[str, Any], target: str, star_removal: Optional[str] = None,
                    channels: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """Continuum-subtract the target's narrowband masters. Raises if nothing could be done."""
    from astro_utils.pixinsight_cli import CONFIG_DIR
    from skystack.color import color_masters

    opts = settings(config, star_removal)
    paths = P.TargetPaths.from_config(config, target)
    masters = color_masters(paths)
    jobs = plan(masters, opts["broadband"], channels)
    if not jobs:
        raise RuntimeError(f"Nothing to continuum-subtract: masters {sorted(masters) or 'none'}; needs one of "
                           + ", ".join(f"{nb} with {'/'.join(bb)}" for nb, bb in opts["broadband"].items() if bb))
    pcs = pcs_source_path(config)
    if not pcs.exists():
        raise RuntimeError(f"NightPhotons PhotometricContinuumSubtraction not found: {pcs}")

    out_dir = paths.processed_dir / CONTINUUM_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    starless = opts["star_removal"] != "none"
    params = {"starless": starless, "star_removal_method": STAR_REMOVAL[opts["star_removal"]],
              "max_stars": opts["max_stars"], "max_peak": opts["max_peak"], "jobs": []}
    for job in jobs:
        outs = output_paths(paths, job["nb"])
        for p in outs.values():
            p.unlink(missing_ok=True)   # never leave last run's starless next to a new starry one
        params["jobs"].append({"channel": job["channel"], "nb": job["nb"].as_posix(),
                               "bb_channels": job["bb_channels"], "bb": [b.as_posix() for b in job["bb"]],
                               "out_stars": outs["stars"].as_posix(), "out_starless": outs["starless"].as_posix()})
        logger.info("Continuum %s: %s - weighted %s", job["channel"], job["nb"].name,
                    " + ".join(f"{c} ({b.name})" for c, b in zip(job["bb_channels"], job["bb"])))
    (CONFIG_DIR / PARAMS_NAME).write_text(json.dumps(params, indent=2), encoding="utf-8")
    result_path = CONFIG_DIR / RESULT_NAME
    result_path.unlink(missing_ok=True)
    script = CONFIG_DIR / SCRIPT_NAME
    script.write_text(build_script(pcs.read_text(encoding="utf-8")), encoding="utf-8")

    _run_pcs(config, script, opts["timeout_s"])
    if not result_path.exists():
        raise RuntimeError(f"Continuum subtraction finished without writing {result_path}")
    results = json.loads(result_path.read_text(encoding="utf-8"))
    for r in results:
        if r.get("status") == "ok":
            w = ", ".join(f"{c} {x:.3f}" for c, x in zip(r.get("broadband", []), r.get("weights") or []))
            logger.info("Continuum %s: k = %s, weights %s, %s stars%s", r["channel"],
                        f"{r['scale']:.4f}" if r.get("scale") is not None else "?", w or "?",
                        r.get("n_stars", "?"), f" -- {r['warning']}" if r.get("warning") else "")
        else:
            logger.error("Continuum %s failed: %s", r.get("channel"), r.get("error"))
    info = {"star_removal": opts["star_removal"], "results": results,
            "previews": [str(p) for p in make_previews(paths)]}
    P._record(paths, "continuum", info)
    if not any(r.get("status") == "ok" for r in results):
        raise RuntimeError("Continuum subtraction failed for every channel")
    return info
