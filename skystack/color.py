"""Colour image from a target's masters, via PixInsight's AutoIntegrate script.

Ported from skyshare-auto-pipeline (orchestrator/color.py, install_autointegrate.py):
AutoIntegrate starts from the integrated masters ("Integrated lights" +
AutoContinue), combines the channels, stretches, fixes background and
colour, reduces noise and writes a JPEG. Narrowband stars come out magenta,
so "fix star colors" + "remove magenta" are on. BlurXTerminator /
NoiseXTerminator are used when wanted, with a retry without them if that
fails (no RC-Astro licence...).

Install once with `python run_routine.py install-autointegrate`: it downloads
the pinned release into third_party/ (not in git), copies ImageSolver/,
AnnotateImage/ and AdP/ next to it from the PixInsight install (AutoIntegrate
includes them by relative path, and exits silently with code 0 without them),
and patches it to run without its dialog from a small setup file
{"params", "files", "autocontinue", "output_dir"}.

Several combinations per run (COMBINATIONS): narrowband palettes (SHO, Enhanced
SHO, HOS, HSO, OHS, HOO, Foraxx), broadband (RGB, LRGB) and narrowband added into
broadband (HaRGB, HaLRGB, HaOIII-RGB, HaOIII-LRGB).

Narrowband into broadband is done by SkyStack, not AutoIntegrate (whose
user-defined RGB+narrowband mappings lose images on the way and linear-fit the
narrowband onto the broadband first): on the linear, prepared channels, with the
continuum-subtracted narrowband from skystack/continuum.py (made first if
missing), PixelMath writes plain channels (pixscripts/color_combine_script.js)

    R' = R + bH*(H - med(H))                 Ha into red
    G' = G + bO*wG*(O - med(O))              OIII into green (part) ...
    B' = B + bO*(O - med(O))                 ... and blue: it's teal
    L' = L + bL*(H - med(H))                 Ha detail into the luminance layer

which AutoIntegrate then takes through its standard RGB / LRGB workflow (its
LRGB combination applies the luminance layer).

Foraxx is AutoIntegrate's "Dynamic SHO" (with SII) or "Dynamic HOO" (without):
Paulo Foraxx's dynamic mapping, applied by AutoIntegrate to the stretched channels.

Before AutoIntegrate, copies of the inputs are prepared (pixscripts/color_prep_script.js):
autocropped to the area every channel covers, like WBPP's autocrop, and
gradient-corrected with PixInsight's GradientCorrection process (by default;
GraXpert while that process is still installed). This is
only for the colour images: the masters and the post-processed masters are
never cropped or corrected.

Output: REGISTERED/<target>/processed/color/<target>_<combination>.jpg (and the
XISF AutoIntegrate made, when there is one). Never touches the masters.
"""
from __future__ import annotations

import io
import json
import re
import logging
import shutil
import subprocess
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from skystack import pipeline as P

logger = logging.getLogger(__name__)

VERSION = "v1.87.4"   # the release skyshare-auto-pipeline validated and patched
URL = f"https://api.github.com/repos/jarmoruuth/AutoIntegrate/zipball/{VERSION}"
THIRD_PARTY = P.SKYSTACK_DIR / "third_party" / "scripts"
SCRIPT = THIRD_PARTY / "AutoIntegrate" / "AutoIntegrate.js"
COLOR_DIR = "color"
PIXSCRIPTS = P.SKYSTACK_DIR / "pixscripts"
# choice -> the method color_prep_script.js runs. GraXpert is leaving PixInsight: where its
# process is gone, the script uses GradientCorrection instead.
GRADIENT_METHODS = {"gradient_correction": "gradient_correction", "graxpert_ai": "ai",
                    "graxpert_sample_free": "sample_free", "none": "none"}
GRADIENT_LABELS = {"gradient_correction": "GradientCorrection (PixInsight)",
                   "graxpert_ai": "GraXpert AI background extraction",
                   "graxpert_sample_free": "GraXpert sample-free extraction", "none": "None"}
DEFAULT_GRADIENT = "gradient_correction"
ENHANCED_SHO = {"green": 0.8, "contrast": 0.03, "saturation": 0.25,
                # AutoIntegrate's hue shift towards orange/gold, on top of the lower green weight
                "params": {"Enh narrowband more orange": True}}
GRAXPERT_APP_GUESSES = ("~/AppData/Local/Programs/GraXpert/GraXpert.exe", "C:/Program Files/GraXpert/GraXpert.exe")

CHANNEL = {"H": "H", "HA": "H", "O": "O", "OIII": "O", "O3": "O", "S": "S", "SII": "S", "S2": "S",
           "R": "R", "G": "G", "B": "B", "L": "L", "LUM": "L"}
# What can be made. kind: narrowband (a palette: R, G, B from S/H/O), rgb (broadband),
# rgb_nb (narrowband added into broadband channels: `add` = {RGB channel: NB channel}).
COMBINATIONS: Dict[str, Dict[str, Any]] = {
    "SHO": {"needs": "SHO", "kind": "narrowband", "map": ("S", "H", "O")},
    # SHO with H at 80% in green (color_image.enhanced_sho.green) for the golden Hubble look,
    # then a little contrast and a saturation boost masked to the bright parts (color_finish_script.js)
    "Enhanced SHO": {"needs": "SHO", "kind": "narrowband", "map": ("S", "H", "O"), "enhanced": True},
    "HOS": {"needs": "SHO", "kind": "narrowband", "map": ("H", "O", "S")},
    "HSO": {"needs": "SHO", "kind": "narrowband", "map": ("H", "S", "O")},
    "OHS": {"needs": "SHO", "kind": "narrowband", "map": ("O", "H", "S")},
    "HOO": {"needs": "HO", "kind": "narrowband", "map": ("H", "O", "O")},
    # Paulo Foraxx's dynamic palette: SHO when there is SII, HOO otherwise (stretched data)
    "Foraxx": {"needs": "HO", "optional": "S", "kind": "narrowband", "foraxx": True},
    "RGB": {"needs": "RGB", "kind": "rgb"},
    "LRGB": {"needs": "LRGB", "kind": "rgb"},
    "HaRGB": {"needs": "RGBH", "kind": "rgb_nb", "add": {"R": "H"}},
    "HaLRGB": {"needs": "LRGBH", "kind": "rgb_nb", "add": {"R": "H"}},
    "HaOIII-RGB": {"needs": "RGBHO", "kind": "rgb_nb", "add": {"R": "H", "G": "O", "B": "O"}},
    "HaOIII-LRGB": {"needs": "LRGBHO", "kind": "rgb_nb", "add": {"R": "H", "G": "O", "B": "O"}},
}
# AutoIntegrate's palettes for Foraxx (narrowBandPalettes in AutoIntegrateGlobal.js)
FORAXX = {
    "Dynamic SHO": ("(O^~O)*S + ~(O^~O)*H", "((O*H)^~(O*H))*H + ~((O*H)^~(O*H))*O", "O"),
    "Dynamic HOO": ("H", "((O*H)^~(O*H))*H + ~((O*H)^~(O*H))*O", "O"),
}
COMBINE_DEFAULTS = {"nb_boost": {"H": 1.0, "O": 1.0}, "oiii_green": 0.5, "luminance_boost": {"H": 1.0}}


# ---------------------------------------------------------------------------
# Install
# ---------------------------------------------------------------------------

_OLD_LOAD = "      var pagearray = this.util.readJsonFile(setup_path, false);\n"
_NEW_LOAD = '''      // SkyStack/SkyShare: setup file without the dialog {"params","files","autocontinue","output_dir"}
      this.skyshare_autocontinue = false;
      var skj = JSON.parse(File.readTextFile(setup_path));
      if (skj && skj.files && !skj.version) {
            for (let x in this.par) {
                  let pr = this.par[x];
                  if (skj.params && skj.params.hasOwnProperty(pr.name)) {
                        this.global.setParameterValue(pr, skj.params[pr.name]);
                  }
            }
            if (skj.output_dir) {
                  this.global.outputRootDir = skj.output_dir;
            }
            this.skyshare_autocontinue = !!skj.autocontinue;
            var pagearray = skj.files;
      } else {
            var pagearray = this.util.readJsonFile(setup_path, false);
      }
'''
_OLD_RUN = "            this.dialog.run_Button.onClick();"
_NEW_RUN = '''            if (this.skyshare_autocontinue) {
                  this.dialog.autoContinueButton.onClick();
            } else {
                  this.dialog.run_Button.onClick();
            }'''


def patch_autointegrate(source: str) -> str:
    for old in (_OLD_LOAD, _OLD_RUN):
        if source.count(old) != 1:
            raise RuntimeError(f"AutoIntegrate {VERSION}: patch point not found ({old.strip()[:40]}...)")
    return source.replace(_OLD_LOAD, _NEW_LOAD).replace(_OLD_RUN, _NEW_RUN)


def pixinsight_exe(config: Mapping[str, Any]) -> Path:
    from astro_utils.pixinsight_cli import PIXINSIGHT_PATH
    return Path(config.get("pixinsight_cli_path") or PIXINSIGHT_PATH)


def install(config: Mapping[str, Any], target: Path = THIRD_PARTY) -> Path:
    """Download, patch and set up AutoIntegrate under third_party/. Returns the script path."""
    pi_scripts = pixinsight_exe(config).parent.parent / "src" / "scripts"
    if not (pi_scripts / "ImageSolver").exists():
        raise RuntimeError(f"PixInsight's scripts folder not found: {pi_scripts}")
    logger.info("Downloading AutoIntegrate %s ...", VERSION)
    with urllib.request.urlopen(URL, timeout=120) as r:
        data = r.read()
    shutil.rmtree(target, ignore_errors=True)
    (target / "AutoIntegrate").mkdir(parents=True)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = Path(*Path(info.filename).parts[1:])          # drop the zip's root folder
            out = target / "AutoIntegrate" / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(zf.read(info))
    main_js = target / "AutoIntegrate" / "AutoIntegrate.js"
    main_js.write_text(patch_autointegrate(main_js.read_text(encoding="utf-8")), encoding="utf-8")
    for name in ("ImageSolver", "AnnotateImage", "AdP"):
        shutil.copytree(pi_scripts / name, target / name)
    logger.info("AutoIntegrate installed: %s", main_js)
    return main_js


# ---------------------------------------------------------------------------
# What to combine
# ---------------------------------------------------------------------------

def combination(name: str, available=None) -> Dict[str, Any]:
    """The combination's definition and the channels it uses: its required ones, plus
    its optional ones (Foraxx's SII) that `available` has."""
    if name not in COMBINATIONS:
        raise ValueError(f"Unknown combination {name!r} (choose from {', '.join(COMBINATIONS)})")
    c = COMBINATIONS[name]
    chans = set(c["needs"]) | (set(c.get("optional", "")) & set(available or ()))
    return {"name": name, "channels": sorted(chans), **c}


def available_combinations(channels) -> List[str]:
    chans = set(channels)
    return [n for n, c in COMBINATIONS.items() if set(c["needs"]) <= chans]


def default_combinations(channels) -> List[str]:
    """The fullest images the channels allow:
    narrowband + broadband: (L)RGB and the narrowband added into it ((Ha)(OIII)(L)RGB);
    narrowband only: Enhanced SHO, else HOO; broadband only: (L)RGB."""
    have = available_combinations(channels)
    bb = next((n for n in ("LRGB", "RGB") if n in have), None)
    mixed = next((n for n in ("HaOIII-LRGB", "HaLRGB", "HaOIII-RGB", "HaRGB") if n in have), None)
    if bb:
        return [n for n in (bb, mixed) if n]
    nb = next((n for n in ("Enhanced SHO", "HOO") if n in have), None)
    return [nb] if nb else []


def resolve_combinations(config: Mapping[str, Any], channels, combos: Optional[Iterable[str]] = None) -> List[str]:
    """`combos`, else color_image.combinations ("auto" = default_combinations)."""
    if not combos:
        combos = (config.get("color_image", {}) or {}).get("combinations") or "auto"
    if isinstance(combos, str):
        combos = default_combinations(channels) if combos == "auto" else [combos]
    names = list(dict.fromkeys(combos))
    for n in names:
        combination(n)   # unknown name -> ValueError
    return names


def pick_scheme(channels) -> Optional[Dict[str, Any]]:
    """The first default combination for these channels, or None."""
    names = default_combinations(channels)
    return combination(names[0], channels) if names else None


def combine_settings(cfg: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    cfg = cfg or {}
    up = lambda d: {str(k).upper(): float(v) for k, v in (d or {}).items()}   # noqa: E731
    return {"nb_boost": {**COMBINE_DEFAULTS["nb_boost"], **up(cfg.get("nb_boost"))},
            "oiii_green": float(cfg.get("oiii_green", COMBINE_DEFAULTS["oiii_green"])),
            "luminance_boost": {**COMBINE_DEFAULTS["luminance_boost"], **up(cfg.get("luminance_boost"))}}


def mapping_expressions(combo: Mapping[str, Any], cfg: Optional[Mapping[str, Any]] = None) -> Dict[str, str]:
    """PixelMath, per output channel, for a narrowband-into-broadband combination (on the
    linear, continuum-subtracted narrowband): each broadband channel plus its
    narrowband's signal above the median; OIII goes into blue and, weighted by
    oiii_green, into green; with an L channel, the luminance layer gets the Ha too."""
    opts = combine_settings(cfg)
    out = {}
    for ch in "RGB":
        nb = combo.get("add", {}).get(ch)
        if not nb:
            out[ch] = ch
            continue
        weight = opts["nb_boost"].get(nb, 1.0) * (opts["oiii_green"] if (nb == "O" and ch == "G") else 1.0)
        out[ch] = f"{ch} + {weight:g}*({nb} - med({nb}))" if weight else ch
    if "L" in combo["channels"]:
        terms = [f"{b:g}*({nb} - med({nb}))" for nb, b in opts["luminance_boost"].items()
                 if b and nb in set(combo.get("add", {}).values())]
        out["L"] = " + ".join(["L", *terms])
    return out


def _with_ids(expression: str, ids: Mapping[str, str]) -> str:
    """Channel letters (R, G, B, L, H, O, S) -> the view ids the combine script opens them as."""
    return re.sub(r"\b([RGBLHOS])\b", lambda m: ids.get(m.group(1), m.group(1)), expression)


def combine_channels(config: Mapping[str, Any], paths: "P.TargetPaths", combo: Mapping[str, Any],
                     inputs: Mapping[str, Path], cfg: Mapping[str, Any]) -> Tuple[Dict[str, Path], Dict[str, str]]:
    """Narrowband into broadband on the linear channels (pixscripts/color_combine_script.js).
    Returns ({R, G, B[, L]: combined file}, {channel: expression})."""
    from astro_utils.pixinsight_cli import CONFIG_DIR

    exprs = mapping_expressions(combo, cfg)
    out_dir = paths.color_work_dir / "_combined" / combo["name"]
    shutil.rmtree(out_dir, ignore_errors=True)
    out_dir.mkdir(parents=True)
    ids = {ch: f"SKY_C_{ch}" for ch in inputs}
    outputs = [{"channel": ch, "expression": _with_ids(e, ids), "base": ids[ch],
                "path": (out_dir / f"Master_{ch}.xisf").as_posix()} for ch, e in exprs.items()]
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    (CONFIG_DIR / "color_combine_params.json").write_text(json.dumps(
        {"inputs": {ids[ch]: Path(p).as_posix() for ch, p in inputs.items()}, "outputs": outputs}, indent=2),
        encoding="utf-8")
    for ch, e in exprs.items():
        logger.info("%s: %s' = %s", combo["name"], ch, e)
    run_pixscript(config, PIXSCRIPTS / "color_combine_script.js", "color_combine_complete.tmp", 1800,
                  "narrowband combination")
    made = {ch: out_dir / f"Master_{ch}.xisf" for ch in exprs}
    missing = [ch for ch, f in made.items() if not f.exists()]
    if missing:
        raise RuntimeError(f"The combination wrote no {', '.join(missing)} channel")
    return made, exprs


def color_masters(paths: "P.TargetPaths") -> Dict[str, Path]:
    """{channel: master} -- the plain (not drizzled) master per filter; with
    several exposures for one filter, the one with the most integration time."""
    from skystack.target_summary import master_integrations

    best: Dict[str, Dict[str, Any]] = {}
    for m in master_integrations(paths):
        if "drizzle" in m["master"].stem.lower():
            continue
        ch = CHANNEL.get(str(m["filter"]).upper())
        if ch is None:
            continue
        if ch not in best or (m["hours"] or 0) > (best[ch]["hours"] or 0):
            best[ch] = m
    return {ch: m["master"] for ch, m in best.items()}


def build_setup(inputs: Mapping[str, Path], combo: Mapping[str, Any], out_dir: Path,
                rc_astro: bool = False, split_stars: bool = False,
                extra: Optional[Mapping[str, Mapping[str, Any]]] = None,
                continuum_subtracted: bool = False,
                boost: Optional[Mapping[str, float]] = None,
                enhanced: Optional[Mapping[str, float]] = None) -> Dict[str, Any]:
    """AutoIntegrate setup for one combination. `extra` = {"all"|"narrowband"|"rgb"|"rgb_nb":
    {AutoIntegrate parameter name: value}} (names as in AutoIntegrateGlobal.js, e.g.
    "Enh narrowband remove green"), applied last; rgb extras apply to rgb_nb too.

    rgb_nb with continuum-subtracted narrowband (PCS): a user-defined mapping
    (mapping_expressions). Without: AutoIntegrate's own "Ha RGB mapping" (Ha only)
    or "Narrowband RGB mapping", which subtract the continuum themselves."""
    params: Dict[str, Any] = {"Integrated lights": True, "Save final image as JPG": True}
    kind = combo["kind"]
    if kind == "narrowband" and combo.get("foraxx"):
        name = "Dynamic SHO" if "S" in combo["channels"] else "Dynamic HOO"
        r, g, b = FORAXX[name]
        params.update({"Narrowband mapping": name, "Narrowband R mapping": r, "Narrowband G mapping": g,
                       "Narrowband B mapping": b, "Enh remove magenta color": True,
                       "Enh narrowband fix star colors": True})
    elif kind == "narrowband":
        r, g, b = combo["map"]
        name = combo["name"]
        if combo.get("enhanced"):
            opts = {**ENHANCED_SHO, **(enhanced or {})}
            name, g = "User defined", f"{float(opts['green']):g}*{g}"
            params.update(opts.get("params") or {})
        params.update({"Narrowband mapping": name, "Narrowband R mapping": r,
                       "Narrowband G mapping": g, "Narrowband B mapping": b,
                       "Enh remove magenta color": True, "Enh narrowband fix star colors": True})
    elif kind == "rgb_nb":
        raise ValueError(f"{combo['name']}: narrowband into broadband is combined by combine_channels first; "
                         "pass AutoIntegrate the combined channels as an rgb combination")
    if rc_astro:
        params.update({"Use BlurXTerminator": True, "Use NoiseXTerminator": True})
    if split_stars:
        params.update({"Use StarXTerminator": True, "Enh remove stars": True, "Enh combine starless and stars": True})
    for group in (("all", "rgb", "rgb_nb") if kind == "rgb_nb" else ("all", kind)):
        params.update((extra or {}).get(group) or {})
    return {"params": params, "files": [[str(p) for p in inputs.values()], None, None, None, None],
            "autocontinue": True, "output_dir": str(out_dir)}


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------

def _result(out_dir: Path) -> Optional[Path]:
    """The enhanced result (star colours fixed) if there is one, else the base image.
    AutoIntegrate names an LRGB result AutoLRGB, an RGB or narrowband one AutoRGB."""
    for name in ("AutoLRGB_enh.jpg", "AutoLRGB.jpg", "AutoRGB_enh.jpg", "AutoRGB.jpg"):
        p = out_dir / "AutoProcessed" / name
        if p.exists():
            return p
    return None


def _run_pixinsight(config: Mapping[str, Any], setup: Path, log_path: Path, timeout_s: float) -> int:
    """AutoIntegrate in its own PixInsight process, with SkyStack's GPU choice and
    CUDA cache, output to a log file (an undrained pipe can block PixInsight)."""
    import os

    from astro_utils.pixinsight_cli import decide_gpu

    use_gpu, why = decide_gpu(config.get("pixinsight_gpu", "auto"), int(config.get("pixinsight_gpu_min_free_mb", 2048)))
    logger.info("AutoIntegrate GPU %s: %s", "on" if use_gpu else "off", why)
    env = {**os.environ}
    if use_gpu:
        env.setdefault("CUDA_CACHE_MAXSIZE", str(int(config.get("pixinsight_cuda_cache_mb", 4096)) * 1024 ** 2))
    else:
        env["CUDA_VISIBLE_DEVICES"] = "-1"
    cmd = [str(pixinsight_exe(config)), "-n", "--automation-mode",
           f"-r={SCRIPT},runsetup={setup},do_not_read_settings,do_not_write_settings", "--force-exit"]
    with open(log_path, "w", encoding="utf-8", errors="replace") as out:
        proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env)
        try:
            return proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise TimeoutError(f"AutoIntegrate didn't finish within {timeout_s:.0f}s (log: {log_path})")


def run_pixscript(config: Mapping[str, Any], script: Path, done_name: str, timeout_s: float, what: str) -> None:
    """A pixscripts/ script in SkyStack's PixInsight instance (GPU choice, log file, crash detection)."""
    from astro_utils.pixinsight_cli import _run_reporting_script, CONFIG_DIR
    from skystack.backends import select_backend

    backend = select_backend(config)
    backend.start()
    try:
        _run_reporting_script(script, CONFIG_DIR / done_name, getattr(backend, "_instance", None), timeout_s, what)
    finally:
        backend.stop()


def prepare_settings(config: Mapping[str, Any], autocrop: Optional[bool] = None,
                     gradient: Optional[str] = None) -> Dict[str, Any]:
    prep = dict((config.get("color_image", {}) or {}).get("prepare", {}) or {})
    gradient = (gradient or prep.get("gradient") or DEFAULT_GRADIENT).lower()
    if gradient not in GRADIENT_METHODS:
        raise ValueError(f"Unknown gradient removal {gradient!r} (choose from {', '.join(GRADIENT_METHODS)})")
    app = prep.get("graxpert_app") or next((str(Path(g).expanduser()) for g in GRAXPERT_APP_GUESSES
                                            if Path(g).expanduser().exists()), "")
    return {"autocrop": bool(prep.get("autocrop", True) if autocrop is None else autocrop),
            "crop_tolerance": float(prep.get("crop_tolerance", 0.002)), "crop_margin": int(prep.get("crop_margin", 4)),
            "gradient": gradient, "graxpert_app": app, "graxpert_correction": prep.get("graxpert_correction", "Subtraction"),
            "graxpert_smoothing": float(prep.get("graxpert_smoothing", 0.0)),
            "gradient_correction": dict(prep.get("gradient_correction") or {}),
            "timeout_s": float(prep.get("timeout_s", 3600))}


def _has_more_images(path: Path) -> bool:
    """An XISF with more than one image, e.g. a master with its rejection maps."""
    if Path(path).suffix.lower() != ".xisf":
        return False
    try:
        from xisf import XISF
        return len(XISF(str(path)).get_images_metadata()) > 1
    except Exception:
        return False


def prepare_inputs(config: Mapping[str, Any], paths: "P.TargetPaths", sources: Iterable[Path],
                   opts: Mapping[str, Any]) -> Tuple[Dict[Path, Path], Dict[str, Any]]:
    """Cropped, gradient-corrected copies of `sources` (one crop for all of them).
    Returns ({source: prepared copy}, info). On failure the sources are used as they are."""
    from astro_utils.pixinsight_cli import CONFIG_DIR

    sources = sorted(set(sources))
    # a master holding its rejection maps still gets a plain copy (its first image only):
    # AutoIntegrate opens every image of a file
    if not sources or (not opts["autocrop"] and opts["gradient"] == "none"
                       and not any(_has_more_images(s) for s in sources)):
        return {s: s for s in sources}, {"autocrop": False, "gradient": "none"}
    out_dir = paths.color_work_dir / "_prepared"
    shutil.rmtree(out_dir, ignore_errors=True)
    out_dir.mkdir(parents=True)
    items = [{"input": s.as_posix(), "output": (out_dir / f"{i:02d}_{s.stem}.xisf").as_posix()}
             for i, s in enumerate(sources)]
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    (CONFIG_DIR / "color_prep_params.json").write_text(json.dumps({
        "items": items,
        "crop": {"enabled": opts["autocrop"], "tolerance": opts["crop_tolerance"], "margin": opts["crop_margin"]},
        "gradient": {"method": GRADIENT_METHODS[opts["gradient"]], "correction": opts["graxpert_correction"],
                     "smoothing": opts["graxpert_smoothing"], "app_path": opts["graxpert_app"],
                     "gc_params": opts.get("gradient_correction") or {}},
    }, indent=2), encoding="utf-8")
    result_path = CONFIG_DIR / "color_prep_result.json"
    result_path.unlink(missing_ok=True)
    logger.info("Preparing %d image(s) for the colour step: %s%s", len(sources),
                "autocrop" if opts["autocrop"] else "no crop",
                f", {GRADIENT_LABELS[opts['gradient']]}" if opts["gradient"] != "none" else "")
    try:
        run_pixscript(config, PIXSCRIPTS / "color_prep_script.js", "color_prep_complete.tmp",
                      opts["timeout_s"], "colour preparation")
        result = json.loads(result_path.read_text(encoding="utf-8"))
    except Exception as e:   # the colour images can still be made from the unprepared inputs
        logger.warning("Colour preparation failed (%s); using the inputs uncropped and uncorrected", e)
        return {s: s for s in sources}, {"autocrop": False, "gradient": "none", "error": str(e)}
    done = {Path(r["input"]): Path(r["output"]) for r in result["items"] if Path(r["output"]).exists()}
    failed = [r for r in result["items"] if str(r.get("gradient", "")).startswith("error")]
    for r in failed:
        logger.warning("Gradient removal failed for %s: %s", Path(r["input"]).name, r["gradient"])
    if any(str(r.get("gradient", "")).startswith("ok (GradientCorrection") for r in result["items"]):
        logger.warning("The GraXpert process isn't installed in PixInsight any more: used GradientCorrection "
                       "instead. Set color_image.prepare.gradient to gradient_correction in config.yaml.")
    if result.get("crop"):
        x0, y0, x1, y1 = result["crop"]
        logger.info("Autocrop: %d x %d -> %d x %d", *result["size"], x1 - x0, y1 - y0)
    info = {"autocrop": result.get("crop"), "size": result.get("size"),
            "gradient": opts["gradient"] if not failed else f"{opts['gradient']} (failed on {len(failed)})"}
    return {s: done.get(Path(s.as_posix()), s) for s in sources}, info


def finish_image(config: Mapping[str, Any], src_xisf: Path, out_xisf: Path, out_jpg: Path,
                 opts: Mapping[str, Any]) -> None:
    """Contrast + bright-area saturation (pixscripts/color_finish_script.js) on a stretched colour image."""
    from astro_utils.pixinsight_cli import CONFIG_DIR

    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    (CONFIG_DIR / "color_finish_params.json").write_text(json.dumps({
        "input": src_xisf.as_posix(), "output_xisf": out_xisf.as_posix(), "output_jpg": out_jpg.as_posix(),
        "contrast": float(opts.get("contrast", 0)), "saturation": float(opts.get("saturation", 0)),
        "mask_k": float(opts.get("mask_k", 3.0)), "mask_ramp": float(opts.get("mask_ramp", 0.2)),
    }), encoding="utf-8")
    run_pixscript(config, PIXSCRIPTS / "color_finish_script.js", "color_finish_complete.tmp", 1800, "colour finish")


def _fresh_continuum(paths: "P.TargetPaths", masters: Mapping[str, Path]) -> Dict[str, Path]:
    """{channel: continuum-subtracted master (stars kept)} at least as new as its master."""
    from skystack.continuum import continuum_masters

    out = {}
    for ch, found in continuum_masters(paths).items():
        if ch in masters and found["stars"].stat().st_mtime >= masters[ch].stat().st_mtime:
            out[ch] = found["stars"]
    return out


def _safe(name: str) -> str:
    return "".join(c if c.isalnum() or c in "-_ " else "_" for c in name).strip()


def _make_one(config, paths, target, combo, inputs, contsub: bool, rc_astro, split_stars, cfg,
              keep_xisf: bool = False) -> Dict[str, Any]:
    """One combination: link the inputs, run AutoIntegrate (retrying without RC-Astro), keep the result.
    Only the JPEG is kept unless keep_xisf."""
    work = paths.color_work_dir / combo["name"]
    shutil.rmtree(work, ignore_errors=True)
    in_dir, out_dir = work / "in", work / "out"
    in_dir.mkdir(parents=True)
    linked: Dict[str, Path] = {}
    for ch in combo["channels"]:
        dst = in_dir / f"Master_{ch}.xisf"       # named by channel, as AutoIntegrate expects
        try:
            dst.hardlink_to(inputs[ch])
        except OSError:
            shutil.copy2(inputs[ch], dst)
        linked[ch] = dst

    attempts = [True, False] if rc_astro else [False]
    result, started = None, time.monotonic()
    for with_rc in attempts:
        log_path = work / f"pixinsight_output{'_rc_astro' if with_rc else ''}.log"   # one per attempt
        shutil.rmtree(out_dir, ignore_errors=True)
        (out_dir / "AutoProcessed").mkdir(parents=True)   # AutoIntegrate needs it to exist
        setup = work / "setup.json"
        setup.write_text(json.dumps(build_setup(linked, combo, out_dir, with_rc, split_stars and with_rc,
                                                cfg.get("params"), contsub, cfg.get("nb_boost"),
                                                cfg.get("enhanced_sho"))),
                         encoding="utf-8")
        logger.info("Colour image %s from %s (AutoIntegrate %s, RC-Astro %s%s)", combo["name"],
                    ", ".join(f"{ch}={inputs[ch].name}" for ch in combo["channels"]), VERSION,
                    "on" if with_rc else "off", ", continuum-subtracted narrowband" if contsub else "")
        _run_pixinsight(config, setup, log_path, float(cfg.get("timeout_s", 1800)))
        result = _result(out_dir)
        if result is not None:
            break
        ai_log = out_dir / "AutoProcessed" / "AutoContinue.log"
        tail = ai_log.read_text(encoding="utf-8", errors="replace")[-800:] if ai_log.exists() else "(no log)"
        console = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
        errors = [line.strip() for line in console.splitlines()
                  if any(w in line for w in ("*** Error", "Error:", "error:", "Exception", "failed"))][-6:]
        logger.warning("No %s image (RC-Astro %s). End of AutoIntegrate's log:\n%s\nPixInsight console%s:\n%s",
                       combo["name"], with_rc, tail, " errors" if errors else " (end)",
                       "\n".join(errors) if errors else console[-1200:])
    if result is None:
        raise RuntimeError(f"AutoIntegrate produced no {combo['name']} image; see {work}")

    dest = paths.processed_dir / COLOR_DIR
    dest.mkdir(parents=True, exist_ok=True)
    stem = f"{_safe(target)}_{combo['name'].replace(' ', '_')}"
    jpg, kept_xisf, finished = dest / f"{stem}.jpg", None, False
    dest_xisf = dest / f"{stem}.xisf"
    dest_xisf.unlink(missing_ok=True)   # an older run's: it wouldn't match the new JPEG
    if combo.get("enhanced") and result.with_suffix(".xisf").exists():
        try:
            finish_image(config, result.with_suffix(".xisf"), dest_xisf if keep_xisf else work / "finished.xisf",
                         jpg, {**ENHANCED_SHO, **(cfg.get("enhanced_sho") or {})})
            kept_xisf, finished = (dest_xisf if keep_xisf else None), True
        except Exception as e:   # keep AutoIntegrate's image rather than nothing
            logger.warning("%s finish (contrast/saturation) failed: %s; keeping AutoIntegrate's image",
                           combo["name"], e)
    if not finished:
        shutil.copy2(result, jpg)
        if keep_xisf and result.with_suffix(".xisf").exists():
            kept_xisf = dest_xisf
            shutil.copy2(result.with_suffix(".xisf"), kept_xisf)
    if not cfg.get("keep_work", False):
        shutil.rmtree(work, ignore_errors=True)
    logger.info("Colour image: %s", jpg)
    return {"combination": combo["name"], "status": "ok", "jpg": str(jpg),
            "xisf": str(kept_xisf) if kept_xisf else None,
            "inputs": {ch: str(inputs[ch]) for ch in combo["channels"]}, "continuum_subtracted": contsub,
            "rc_astro": with_rc, "finished": finished, "seconds": round(time.monotonic() - started)}


def stage_color(config: Mapping[str, Any], target: str, combos: Optional[Iterable[str]] = None,
                rc_astro: Optional[bool] = None, split_stars: Optional[bool] = None,
                use_continuum: Optional[bool] = None, star_removal: Optional[str] = None,
                autocrop: Optional[bool] = None, gradient: Optional[str] = None,
                keep_xisf: Optional[bool] = None) -> Dict[str, Any]:
    """Make the target's colour image(s) with AutoIntegrate, one per combination: a JPEG
    each, plus the XISF only with keep_xisf (default color_image.keep_xisf, off).
    Combinations that add narrowband into broadband (HaRGB, ...) use the
    continuum-subtracted masters, making them first when they're missing or
    older than the masters. Raises if no image could be made."""
    cfg = dict(config.get("color_image", {}) or {})
    rc_astro = bool(cfg.get("use_rc_astro", True) if rc_astro is None else rc_astro)
    split_stars = bool(cfg.get("split_stars", False) if split_stars is None else split_stars)
    use_continuum = bool(cfg.get("use_continuum", True) if use_continuum is None else use_continuum)
    keep_xisf = bool(cfg.get("keep_xisf", False) if keep_xisf is None else keep_xisf)
    paths = P.TargetPaths.from_config(config, target)
    if not SCRIPT.exists():
        raise RuntimeError("AutoIntegrate isn't installed: python run_routine.py install-autointegrate")
    masters = color_masters(paths)
    names = resolve_combinations(config, masters, combos)
    if not names:
        raise RuntimeError(f"No colour combination for filters {sorted(masters) or 'none'} "
                           "(needs R+G+B, or H+O / S+H+O)")
    chosen = [combination(n, masters) for n in names]

    contsub: Dict[str, Path] = {}
    if use_continuum:
        wanted = {nb for c in chosen if c["kind"] == "rgb_nb" and set(c["needs"]) <= set(masters)
                  for nb in c["add"].values()}
        contsub = _fresh_continuum(paths, masters)
        missing = wanted - set(contsub)
        if missing:
            from skystack.continuum import stage_continuum
            logger.info("Continuum-subtracting %s first", ", ".join(sorted(missing)))
            try:
                stage_continuum(config, target, star_removal=star_removal, channels=missing)
            except Exception as e:   # AutoIntegrate's own continuum handling is the fallback
                logger.warning("Continuum subtraction failed (%s); AutoIntegrate will subtract the "
                               "continuum itself", e)
            contsub = _fresh_continuum(paths, masters)

    plans = []
    for combo in chosen:
        if not set(combo["needs"]) <= set(masters):
            plans.append((combo, None, False))
            continue
        added = set(combo.get("add", {}).values())
        use_cs = bool(added) and added <= set(contsub)
        plans.append((combo, {ch: (contsub[ch] if use_cs and ch in added else masters[ch])
                              for ch in combo["channels"]}, use_cs))
    prepared, prep_info = prepare_inputs(config, paths, [p for _, ins, _ in plans if ins for p in ins.values()],
                                         prepare_settings(config, autocrop, gradient))

    results = []
    for combo, inputs, use_cs in plans:
        if inputs is None:
            logger.warning("Skipping %s: needs %s, this target has %s", combo["name"],
                           "+".join(combo["channels"]), "+".join(sorted(masters)) or "none")
            results.append({"combination": combo["name"], "status": "skipped",
                            "error": f"needs {'+'.join(combo['channels'])}"})
            continue
        try:
            ready = {ch: prepared.get(p, p) for ch, p in inputs.items()}
            exprs = None
            if combo["kind"] == "rgb_nb":
                if not use_cs:
                    logger.warning("%s: no continuum-subtracted narrowband; adding the plain narrowband (stars "
                                   "get its continuum too)", combo["name"])
                ready, exprs = combine_channels(config, paths, combo, ready, cfg)
                combo_ai = {"name": combo["name"], "kind": "rgb", "channels": sorted(ready)}
            else:
                combo_ai = combo
            made = _make_one(config, paths, target, combo_ai, ready, use_cs, rc_astro, split_stars, cfg,
                             keep_xisf=keep_xisf)
            made["inputs"] = {ch: str(p) for ch, p in inputs.items()}   # report the originals
            if exprs:
                made["expressions"] = exprs
            results.append(made)
        except Exception as e:   # one failed combination doesn't stop the others
            logger.error("%s failed: %s", combo["name"], e)
            results.append({"combination": combo["name"], "status": "error", "error": str(e)})
    if not cfg.get("keep_work", False):
        shutil.rmtree(paths.color_work_dir, ignore_errors=True)
    info = {"results": results, "autointegrate": VERSION, "prepare": prep_info, "keep_xisf": keep_xisf}
    P._record(paths, "color", info)
    if not any(r["status"] == "ok" for r in results):
        raise RuntimeError("No colour image was made: "
                           + "; ".join(f"{r['combination']}: {r.get('error')}" for r in results))
    return info


def color_images(paths: "P.TargetPaths"):
    d = paths.processed_dir / COLOR_DIR
    return sorted(d.glob("*.jpg"), key=lambda p: p.stat().st_mtime, reverse=True) if d.exists() else []


# which colour image becomes the client thumbnail ("auto"): the fullest combination first
PREVIEW_ORDER = ("Enhanced SHO", "SHO", "Foraxx", "HOS", "HSO", "OHS", "HOO", "HaOIII-LRGB", "HaLRGB", "LRGB",
                 "HaOIII-RGB", "HaRGB", "RGB")


def preview_image(paths: "P.TargetPaths", target: str, choice: Optional[str] = "auto",
                  images: Optional[List[Path]] = None) -> Optional[Path]:
    """The colour JPEG to show as the thumbnail: choice is "auto", "none", or a JPEG
    file name / combination name. "auto" goes by PREVIEW_ORDER, then the newest.
    images: the JPEGs to choose from (default: all of the target's)."""
    images = color_images(paths) if images is None else images          # newest first
    if not images or not choice or choice == "none":
        return None

    def combo_of(jpg: Path) -> str:
        prefix = f"{_safe(target)}_"
        stem = jpg.stem[len(prefix):] if jpg.stem.startswith(prefix) else jpg.stem
        return stem.replace("_", " ")

    if choice != "auto":
        match = [j for j in images if choice in (j.name, j.stem, combo_of(j))]
        if match:
            return match[0]
        logger.warning("Preview image %r not found; choosing one automatically", choice)
    rank = {name: i for i, name in enumerate(PREVIEW_ORDER)}
    return min(images, key=lambda j: rank.get(combo_of(j), len(rank)))   # min is stable: newest wins ties


def remove_images(paths: "P.TargetPaths", names: Iterable[str]) -> List[str]:
    """Delete these colour images (JPEG file names) and their XISFs from processed/color/;
    returns the names removed. Only files in that folder: anything else is ignored."""
    d = (paths.processed_dir / COLOR_DIR).resolve()
    removed = []
    for name in names:
        jpg = (d / Path(str(name)).name).resolve()
        if jpg.parent != d or jpg.suffix.lower() != ".jpg" or not jpg.exists():
            continue
        jpg.unlink()
        jpg.with_suffix(".xisf").unlink(missing_ok=True)
        removed.append(jpg.name)
        logger.info("Removed colour image %s", jpg.name)
    return removed


def color_files(paths: "P.TargetPaths") -> List[Path]:
    """The colour images to hand over: each JPEG and, where there is one, its XISF."""
    out = []
    for jpg in color_images(paths):
        out += [jpg] + [x for x in (jpg.with_suffix(".xisf"),) if x.exists()]
    return sorted(out)
