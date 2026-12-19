#!/usr/bin/env python3
from pathlib import Path
import pandas as pd
from collections import defaultdict
from datetime import datetime
from time import sleep, time
from astro_utils.config_loader import load_config
from astro_utils.fits_helpers import parse_date_from_header, read_image_header_info, read_header_info, parse_date_from_path, parse_date_from_master_path, detect_format, observing_night

from astro_utils.pixinsight_cli import launch_pixinsight, close_pixinsight, calibrate_with_pixinsight
from astro_utils.file_ops import ensure_dir, get_target_name
from astro_utils.plotting import plot_summary
import logging
import json

# --- Logging ---
logger = logging.getLogger(__name__)

# --- Load config ---
config = load_config(Path(__file__).parent / "config.yaml")

TARGET_NAME = config.get("target_name", None)
# per target: <data_root>/Data/<target>/LIGHT -> .../CALIBRATED (or LIGHT/<target> -> CALIBRATED/<target>)
from skystack import layout as _layout


def light_dir_of(target_name: str) -> Path:
    return _layout.light_dir(config, target_name)


def calibrated_dir_of(target_name: str) -> Path:
    return _layout.calibrated_dir(config, target_name)


CALIBRATED_OUTPUT_DIR = Path(config["calibrated_output_dir"]) if _layout.legacy(config) else None
FLATS_DIR = Path(config.get("flat_master_output", "D:/Astrophotography/SkyShare Data/MASTERS/FLAT"))
DARKS_DIR = Path(config.get("dark_master_output", "D:/Astrophotography/SkyShare Data/MASTERS/DARK"))

MAX_FLAT_DAYS_DIFF = config.get("calibration_search_days_flat", 4)
MAX_DARK_MONTHS_DIFF = config.get("calibration_search_months_dark", -1) # -1 to skip darks
ROT_TOLERANCE = config.get("flat_rotation_tolerance", 0.5)
OVERWRITE_EXISTING = config.get("overwrite_existing", False)
ONLY_PLOT = config.get("only_plot", False)
# Where master flat/dark metadata comes from: "db" (skystack.db, synced with the
# master folders at the start of each run) or "parquet" (legacy master_index.parquet).
MASTER_INDEX = str(config.get("master_index", "db")).lower()
DB_PATH = Path(__file__).parent / "skystack.db"

# FITS keywords
HEADER_FILTER_KEY = config.get("header_filter_key")
HEADER_ROTATION_KEY = config.get("header_rotation_key")
HEADER_GAIN_KEY = config.get("header_gain_key") 
HEADER_OFFSET_KEY = config.get("header_offset_key")
HEADER_EXPTIME_KEY = config.get("header_exptime_key")
HEADER_TEMPERATURE_KEY = config.get("header_temperature_key")

# Instance
PIXINSIGHT_INSTANCE = config.get("pixinsight_instance")
EXIT_INSTANCE = config.get("exit_instance")


def find_best_master(master_dir: Path, target_meta:dict, date_obs, max_days=None, max_months=None, 
                     ignore_expt=False, ignore_rot=False, ignore_temp=False, ignore_filter=False,
                     master_fmt="xisf", print_progress=False):
    """
    Selects the best master calibration frame (flat/dark) based on metadata and timing.
    """
    best_file = None
    master_fmt = master_fmt.lower().strip(".")
    nfiles = len(list(master_dir.glob(f"*.{master_fmt}")))
    i = 0
    for master_file in master_dir.glob(f"*.{master_fmt}"):
        if print_progress:
            print(f"Comparing file {i} / {nfiles}" + " " * 4, end='\r')
            i += 1
        try:
            if master_fmt != "fits" and master_fmt != "xisf":
                logger.error(f"Unsupported master format: {master_fmt}. Must be 'fits' or 'xisf'.")
                continue
            fits_dict = read_image_header_info(master_file, fmt=master_fmt)
            m_date = parse_date_from_master_path(master_file)
        except Exception as e:
            logger.error(f"Error reading master header {master_file}: {e}")
            continue
        
        # Metadata extraction   
        filt = fits_dict.get(HEADER_FILTER_KEY)
        expt = fits_dict.get(HEADER_EXPTIME_KEY)
        rot = fits_dict.get(HEADER_ROTATION_KEY)
        gain = fits_dict.get(HEADER_GAIN_KEY)
        offset = fits_dict.get(HEADER_OFFSET_KEY)
        temp = fits_dict.get(HEADER_TEMPERATURE_KEY)
        
        # target metadata
        tfilt = target_meta.get(HEADER_FILTER_KEY)
        texpt = target_meta.get(HEADER_EXPTIME_KEY)
        trot = target_meta.get(HEADER_ROTATION_KEY)
        tgain = target_meta.get(HEADER_GAIN_KEY)
        toffset = target_meta.get(HEADER_OFFSET_KEY)
        ttemp = target_meta.get(HEADER_TEMPERATURE_KEY)
        
        # Metadata checks
        # logger.debug(f"Checking master {master_file} with metadata: {fits_dict} vs target {target_meta}")
        reasons = []
        if not ignore_expt and expt != texpt:
            reasons.append(f"expt {expt} ({type(expt)}) != {texpt} ({type(texpt)})")
            # continue
        if not ignore_filter and filt is not None and tfilt is not None and filt != tfilt:
            reasons.append(f"filter {filt} ({type(filt)}) != {tfilt} ({type(tfilt)})")
            # continue
        if gain != tgain or offset != toffset:
            reasons.append(f"gain/offset {gain}/{offset} ({type(gain)}/{type(offset)}) != {tgain}/{toffset} ({type(tgain)}/{type(toffset)})")
            # continue
        if not ignore_temp and temp is not None and ttemp is not None and temp != ttemp:
            reasons.append(f"temp {temp} ({type(temp)}) != {ttemp} ({type(ttemp)})")
            # continue
        if not ignore_rot and rot is not None and trot is not None and abs(rot - trot) > ROT_TOLERANCE:
            reasons.append(f"rot {rot} ({type(rot)}) != {trot} ({type(trot)})")
            # continue
        
        if reasons:
            # logger.debug(f"Skipping master {master_file} due to metadata mismatch: " + "; ".join(reasons))
            continue

        # Timing checks
        # logger.debug(f"Checking master {master_file} with date {m_date} against target date {date_obs}")
        # logger.debug(f"Time diff: {abs((m_date - date_obs).days)} days. Max= {max_days} days. Max months= {max_months} months.")
        if max_days is not None and abs((m_date - date_obs).days) <= max_days:
            best_file = master_file
        if max_months is not None:
            month_diff = abs((m_date.year - date_obs.year) * 12 + (m_date.month - date_obs.month))
            if month_diff <= max_months:
                best_file = master_file

    return best_file

def find_best_masterv2(
    master_dir: Path,
    target_meta: dict,
    date_obs,
    max_days=None,
    max_months=None,
    ignore_expt: bool = False,
    ignore_rot: bool = False,
    ignore_temp: bool = False,
    ignore_filter: bool = False,
    master_fmt: str = "xisf",
    print_progress: bool = False,
    masters: pd.DataFrame = None,
):
    """
    Vectorized (pandas) master selection with the SAME signature and return type as find_best_master().

    Differences vs v1:
      - Uses a Parquet/pandas index instead of reading headers per-file.
      - Returns Path or None, same as v1.

    Requirements:
      - A master index parquet file must exist in master_dir:
          master_dir / "master_index.parquet"
        with at least columns:
          ["path","fmt","date","filter","gain","offset","exptime","temp","rot"]
      - 'date' must be datetime64-like, others typed or coercible.

    Notes:
      - This function intentionally *does not* scan the directory for progress printing;
        print_progress is accepted for compatibility but does nothing.
    """
    # ---- Load index ----
    if masters is None:
        idx_path = master_dir / "master_index.parquet"
        if not idx_path.exists():
            logger.error(f"Master index not found: {idx_path}")
            return None

        try:
            masters = pd.read_parquet(idx_path)
        except Exception as e:
            logger.error(f"Failed to read master index parquet {idx_path}: {e}")
            return None
    
    logger.debug(f"# files originally: {masters.shape[0]}")

    # ---- Normalize format selection ----
    master_fmt = (master_fmt or "xisf").lower().strip(".")
    if master_fmt not in ("fits", "xisf"):
        logger.error(f"Unsupported master format: {master_fmt}. Must be 'fits' or 'xisf'.")
        return None

    if "fmt" in masters.columns:
        masters = masters[masters["fmt"].astype("string").str.lower() == master_fmt]
        if masters.empty:
            return None
        
    logger.debug(f"# XISF files: {masters.shape[0]}")

    # ---- Pull target values (using your configured header keys) ----
    def _as_int(v):
        if v is None:
            return None
        try:
            return int(float(v))
        except Exception:
            return None

    def _as_float(v):
        if v is None:
            return None
        try:
            return float(v)
        except Exception:
            return None

    tfilt = target_meta.get(HEADER_FILTER_KEY)
    tgain = _as_int(target_meta.get(HEADER_GAIN_KEY))
    toffset = _as_int(target_meta.get(HEADER_OFFSET_KEY))
    texpt = _as_float(target_meta.get(HEADER_EXPTIME_KEY))
    ttemp = _as_float(target_meta.get(HEADER_TEMPERATURE_KEY))
    trot = _as_float(target_meta.get(HEADER_ROTATION_KEY))

    if tfilt is not None:
        tfilt = str(tfilt).upper().strip()

    # Required keys: gain/offset (matches v1 logic)
    if tgain is None or toffset is None:
        return None

    # ---- Coerce master columns to safe comparable types ----
    # (Avoids string-vs-int mismatches that broke v1 with XISF.)
    df = masters.copy()

    # Ensure date is datetime
    if "date" not in df.columns:
        return None
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df = df[df["date"].notna()]
    if df.empty:
        return None
    
    logger.debug(f"# files with valid dates: {df.shape[0]}")
    
    # Coerce numerics
    for col in ("gain", "offset"):
        if col not in df.columns:
            return None
        df[col] = pd.to_numeric(df[col], errors="coerce")

    for col in ("exptime", "temp", "rot"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    if "filter" in df.columns:
        df["filter"] = df["filter"].astype("string").str.upper()

    # ---- Metadata filters (same semantics as v1) ----
    # gain/offset exact match
    df = df[(df["gain"] == tgain) & (df["offset"] == toffset)]
    if df.empty:
        logger.debug("Gain or Offset don't match.")
        return None
    logger.debug(f"# files with correct gain + offset: {df.shape[0]}")

    # filter match only if both are not None and ignore_filter is False
    if (not ignore_filter) and (tfilt is not None) and ("filter" in df.columns):
        # v1 only checks mismatch if both filt and tfilt are not None
        df = df[df["filter"].notna() & (df["filter"] == tfilt)]
        if df.empty:
            logger.debug("Filter doesn't match")
            return None
        logger.debug(f"# files with correct filter: {df.shape[0]}")

    # exposure match only if ignore_expt is False (v1 compares even if None, but your v1
    # effectively expects expt/texpt present; we mirror behavior by only filtering if texpt not None)
    if (not ignore_expt) and (texpt is not None) and ("exptime" in df.columns):
        df = df[df["exptime"].notna() & (df["exptime"] == texpt)]
        if df.empty:
            return None
        logger.debug(f"# files with correct : {df.shape[0]}")


    # temp match only if both non-None and ignore_temp is False (same as v1)
    if (not ignore_temp) and (ttemp is not None) and ("temp" in df.columns):
        # v1 only rejects if temp is not None and ttemp is not None and temp != ttemp
        df = df[df["temp"].isna() | (df["temp"] == ttemp)]
        if df.empty:
            return None
        logger.debug(f"# files with correct temperature: {df.shape[0]}")

    # rot match only if both non-None and ignore_rot is False (same as v1)
    if (not ignore_rot) and (trot is not None) and ("rot" in df.columns):
        # v1 only rejects if rot and trot both not None and abs(rot-trot)>tol
        df = df[df["rot"].isna() | ((df["rot"] - trot).abs() <= ROT_TOLERANCE)]
        if df.empty:
            logger.debug("Rotation doesn't match.")
            return None
        logger.debug(f"# files with correct rotation: {df.shape[0]}")
        
    logger.debug(f"Files left: {df}")

    # ---- Timing window & selection (match v1’s “last in loop wins” behavior) ----
    # v1 sets best_file whenever a candidate falls within window, and because it iterates
    # in filesystem order, the *last* matching candidate wins (not “closest”).
    #
    # To replicate that deterministically, we:
    #   - compute the within-window boolean
    #   - keep only rows within window
    #   - pick the row with the *largest* sort key representing “last in glob order”
    #
    # Since we no longer iterate files, we need a stable proxy for glob order.
    # We'll use path (string) ascending as the “order”; then “last” = max(path).
    # If you prefer most-recent date instead, change sort below.
    #
    # If neither max_days nor max_months is provided, v1 would never set best_file;
    # we keep that behavior (return None).
    if max_days is None and max_months is None:
        return None

    date_obs_ts = pd.Timestamp(date_obs)

    if max_days is not None:
        df_date_index = df["date"].dt.date
        ref_date = date_obs_ts.date()
        date_diff = (df_date_index - ref_date).abs()
        within = date_diff <= pd.Timedelta(days=int(max_days))
        df = df[within]
        logger.debug(f"# files within accepted window: {df.shape[0]}")
        if df.empty:
            return None
        # emulate “last match wins”: pick max(path)
        # df = df.sort_values("path", ascending=True)
        # return Path(df.iloc[-1]["path"])
        # ALTERNATIVE: pick the one that is closest in time (minimize days diff)
        best = df.loc[(df["date"] - date_obs_ts).abs().idxmin()]
        return Path(best["path"])

    # max_months is not None
    df_month_index = df["date"].dt.year * 12 + df["date"].dt.month
    ref_month_index = date_obs_ts.year * 12 + date_obs_ts.month

    month_diff = (df_month_index - ref_month_index).abs()
    within = month_diff <= int(max_months)
    df = df[within]
    if df.empty:
        return None
    logger.debug(f"# files within accepted window: {df.shape[0]}")
    # df = df.sort_values("path", ascending=True)
    # return Path(df.iloc[-1]["path"])
    # ALTERNATIVE: pick the one that is closest in time (minimize months diff)
    best = df.loc[month_diff.idxmin()]
    return Path(best["path"])

def load_master_index(master_dir: Path, frame_type: str) -> pd.DataFrame:
    """The master table find_best_masterv2 matches against, loaded once per run.
    With master_index "db", skystack.db is synced with master_dir first (only
    new/changed masters have their headers read). Returns None if unavailable."""
    if MASTER_INDEX == "parquet":
        idx_path = master_dir / "master_index.parquet"
        try:
            return pd.read_parquet(idx_path)
        except Exception as e:
            logger.error(f"Failed to read master index parquet {idx_path}: {e}")
            return None

    from skystack_db import SkyStackDatabase
    with SkyStackDatabase(DB_PATH) as db:
        db.sync_master_calibrations(master_dir, frame_type)
        return db.master_calibrations_frame(frame_type, master_dir)


def calibrate_lights(
    light_dir: Path,
    flats_dir: Path,
    max_flat_days_diff: int,
    darks_dir: Path,
    max_dark_months_diff: int,
    output_dir: Path,
    instance: int,
    overwrite_existing: bool,
    exit_instance: bool,
    target_out_dir: Path = None,
    allow_no_dark: bool = False,
    flats_use_darks: str = None,
    ):
    """
    Calibrates light frames using the best-matching master flats and darks.

    allow_no_dark: a light with a master flat but no matching master dark is calibrated
    with the flat only (instead of skipped), and recorded in calibration_no_dark.json: the
    dashboard flags every stack with such frames. Each later run recalibrates them once a
    matching master dark exists (with or without allow_no_dark).

    flats_use_darks: the target's auto | required | off (skystack/flat_darks.py; None: the
    global flats_use_darks). A master flat of the other kind is swapped for its variant,
    made once from the same raw flats.
    
    Stores a log file with the format:
    {
        "Targets name": "Target1",
        "DD-MM-YYYY": {
            "Filter1": {
                "Expt1": {
                    "flat_master": "path/to/masterFlat.xisf",
                    "dark_master": "path/to/masterDark.xisf",
                    "num calibrated": 5,
                    "failed lights": ["path/to/failed1.fits", ...]
                },
                ...
            },
            ...
        },
    }
    """
    calibration_groups = defaultdict(list)
    failed_lights: list = []
    skipped: list = []   # lights not calibrated at all: no readable header or no matching master
    flat_index = load_master_index(flats_dir, "FLAT")
    dark_index = load_master_index(darks_dir, "DARK") if max_dark_months_diff >= 0 else None
    if flat_index is None or (max_dark_months_diff >= 0 and dark_index is None):
        raise RuntimeError("No master calibration index is available (see the log above), so nothing "
                           "can be calibrated.")

    # Build output path
    fits = sorted(light_dir.rglob("*.fits"))
    if len(fits) == 0:
        logger.warning(f"No FITS files found in {light_dir}. Skipping calibration.")
        return {"out_dirs": [], "failed": [], "skipped": []}
    target = get_target_name(fits[0])
    out_path = Path(target_out_dir) if target_out_dir else output_dir / target
    ensure_dir(out_path)

    # Calibrated files are named <raw name>__<night>_c. Raw names repeat across
    # sessions (N.I.N.A. restarts its counter), so a name only identifies a frame
    # together with its night -- and an existing file is only "this frame,
    # already calibrated" if it has the same DATE-OBS.
    existing = {p.name: p for p in out_path.rglob("*_c.*") if p.suffix.lower() in (".fits", ".xisf")}
    index = _load_frame_index(target)                       # frame key -> {"raw_path", "calibrated_path", ...}
    by_raw = {str(Path(r["raw_path"]).resolve()).lower(): Path(r["calibrated_path"]) for r in index.values()}
    planned = {}                                            # "<raw name>__<token>" -> raw path, this run
    new_index_rows = []
    from skystack import calibration_overrides as ovr
    overrides = ovr.load(out_path)                          # masters chosen by hand (dashboard)
    redo = {}                                               # raw -> its calibrated file, redone for a new choice
    redone = []                                             # frame keys actually recalibrated that way
    hint_cache = {}                                         # why lights got no master, per settings + night
    no_dark = load_no_dark(out_path)                        # frame key -> entry: calibrated without a dark
    no_dark_before = json.dumps(no_dark, sort_keys=True, default=str)
    without_dark = {}                                       # raw -> entry: calibrated without a dark this run

    nframes = len(fits)
    for i, fits_file in enumerate(fits, 1):
        print(f"\nProcessing light frame {i} / {nframes}")

        try:
            fits_dict = read_image_header_info(fits_file, fmt="auto")
            night = observing_night(fits_dict)
            calendar_date = parse_date_from_header(hdr=fits_dict)
            if night is None:
                raise ValueError("no DATE-LOC/DATE-OBS")
            logger.debug(f"Processing light frame: {fits_file} (night of {night})")
        except Exception as e:
            logger.error(f"Error reading light header {fits_file}: {e}")
            skipped.append({"light": str(fits_file), "need": "readable header", "detail": str(e)})
            continue
        date_obs_str = fits_dict.get("DATE-OBS")

        done = _already_calibrated(fits_file, date_obs_str, by_raw, existing, [night, calendar_date])
        override = ovr.for_light(overrides, fits_file, date_obs_str)
        # calibrated without a dark earlier: recalibrate it once there's a matching master dark
        dark_now = (done is not None and not overwrite_existing and _frame_key(done) in no_dark
                    and max_dark_months_diff >= 0
                    and select_masters(fits_dict, night, flat_index, dark_index, flats_dir, darks_dir,
                                       max_flat_days_diff, max_dark_months_diff)[1] is not None)
        if done is not None and override is not None and not override.get("applied"):
            logger.info(f"{fits_file.name}: masters chosen by hand changed, recalibrating it")
            redo[fits_file] = done
        elif dark_now:
            logger.info(f"{fits_file.name}: calibrated without a dark before; a matching master dark exists "
                        "now, recalibrating it")
            redo[fits_file] = done
        elif done is not None and not overwrite_existing:
            logger.debug(f"Skipping already calibrated file: {fits_file} -> {done.name}")
            if str(fits_file.resolve()).lower() not in by_raw:
                new_index_rows.append(_index_row(fits_file, done, date_obs_str))
            continue

        if done is not None:   # recalibrating: write over the existing file, whatever its naming
            token = done.stem[len(fits_file.stem) + 2:-len("_c")]
        else:
            token = _unique_token(fits_file, night, date_obs_str, existing, planned)
        planned[f"{fits_file.stem}__{token}"] = fits_file
        if token != f"{night:%d%m%Y}":
            logger.warning(f"{fits_file.name}: another frame of the night of {night} has the same name; "
                           f"calibrating it as {fits_file.stem}__{token}_c")

        filt = fits_dict.get(HEADER_FILTER_KEY)
        expt = fits_dict.get(HEADER_EXPTIME_KEY)
        flat_master, dark_master, missing = select_masters(
            fits_dict, night, flat_index, dark_index, flats_dir, darks_dir, max_flat_days_diff, max_dark_months_diff)
        flat_master, dark_master, missing, gone = ovr.apply(override, flat_master, dark_master, missing)
        if missing:
            entry = {"light": str(fits_file), "need": " and ".join(missing), "night": str(night),
                     "filter": filt, "exptime": expt, "gain": fits_dict.get(HEADER_GAIN_KEY),
                     "offset": fits_dict.get(HEADER_OFFSET_KEY),
                     "temp": fits_dict.get(HEADER_TEMPERATURE_KEY),
                     "rotation": fits_dict.get(HEADER_ROTATION_KEY)}
            hints = [_closest_masters(flat_index if need == "flat" else dark_index, need, entry,
                                      max_flat_days_diff, max_dark_months_diff, hint_cache) for need in missing]
            entry["closest"] = "; ".join([*(f"the master chosen by hand is gone ({Path(g).name})" for g in gone),
                                          *hints[len(gone):]] if gone else hints)
            if allow_no_dark and missing == ["dark"]:
                logger.warning(f"{fits_file.name}: no matching master dark; calibrating it with the flat only "
                               f"({entry['closest']})")
                without_dark[fits_file] = entry
            else:
                logger.debug(f"Skipping calibration for {fits_file}: no matching master {' or '.join(missing)}")
                skipped.append(entry)
                continue

        # one PixInsight batch per masters + night (+ name token, which sets the output postfix)
        calibration_groups[(flat_master, dark_master, out_path, expt, filt, night, token)].append(fits_file)

    if new_index_rows:
        _record_frame_index(target, new_index_rows)

    # Create a log file in the output directory for each target: out_path/calibration_log.json
    calib_path = out_path / "calibration_log.json"
    if calibration_groups and not calib_path.exists():
        with open(calib_path, 'w') as f:
            json.dump({"Target name": out_path.name}, f, indent=2)

    force_new_inst = True
    if instance is not None and instance < 0:
        force_new_inst = False

    # launch pixinsight
    process = None
    if force_new_inst and len(calibration_groups) > 0:
        process = launch_pixinsight(instance=instance)

    from skystack import flat_darks
    flat_mode = flats_use_darks or flat_darks.global_mode(config)
    flat_for_target, flat_dark_index = {}, None   # library master flat -> the one this target uses

    # Process each group
    for (flat_master, dark_master, out_path, expt, filt, night, token), light_files in calibration_groups.items():
        if flat_master is not None:
            if flat_master not in flat_for_target:
                if flat_dark_index is None and flat_mode != "off":
                    flat_dark_index = flat_darks.dark_index(config)
                try:
                    flat_for_target[flat_master] = flat_darks.for_target(
                        config, flat_master, flat_mode, instance=instance, index=flat_dark_index)
                except (flat_darks.FlatVariantError, RuntimeError) as e:
                    logger.error(f"{Path(flat_master).name}: {e}")
                    flat_for_target[flat_master] = e
            chosen = flat_for_target[flat_master]
            if isinstance(chosen, Exception):
                for f in light_files:
                    skipped.append({"light": str(f), "need": "flat", "night": str(night), "filter": filt,
                                    "exptime": expt, "closest": f"{Path(flat_master).name}: {chosen}"})
                continue
            flat_master = chosen

        # update calibration log (keyed by night)
        calib_log_path = out_path / "calibration_log.json"
        with open(calib_log_path, 'r+') as f:
            log_data = json.load(f)

        light_date = night.strftime("%d-%m-%Y")
        masters_used = {"flat_master": str(flat_master) if flat_master is not None else None,
                        "dark_master": str(dark_master) if dark_master is not None else None}
        # str keys: as JSON stores them (a float key never matched on a re-run, and was written twice)
        log_expt = log_data.setdefault(light_date, {}).setdefault(str(filt), {}).setdefault(
            str(expt), {**masters_used, "num calibrated": 0, "failed lights": []})
        if {k: log_expt.get(k) for k in masters_used} != masters_used:
            # part of this night/filter/exposure used other masters (chosen by hand)
            others = log_expt.setdefault("other masters", [])
            log_expt = next((o for o in others if {k: o.get(k) for k in masters_used} == masters_used), None)
            if log_expt is None:
                log_expt = {**masters_used, "num calibrated": 0, "failed lights": []}
                others.append(log_expt)

        # running calibration on light group
        logger.info(f"Calibrating {len(light_files)} {expt}s {filt} lights (night of {night}) with "
                    f"flat={flat_master}, dark={dark_master or 'skipped'}")
        batch_start = time() - 2
        try:
            calibrate_with_pixinsight(light_files,
                                      flat_master,
                                      dark_master,
                                      out_path,
                                      night,
                                      instance=instance,
                                      token=token)
        except RuntimeError as e:   # the script reported an error: the outputs check below records it
            logger.error(str(e))

        produced = []
        for fits_file in light_files:
            outputs = [out_path / f"{fits_file.stem}__{token}_c{ext}" for ext in (".xisf", ".fits")]
            done = next((o for o in outputs if o.exists()), None)
            if done is not None and fits_file in redo and done.stat().st_mtime < batch_start:
                done = None   # the old file is still there: this recalibration made nothing
            if done is None:
                logger.error(f"Calibration failed for {fits_file} (expected {outputs[0].name})")
                log_expt["failed lights"].append(str(fits_file))
                failed_lights.append(fits_file)
                continue
            log_expt["num calibrated"] += 1
            produced.append(_index_row(fits_file, done, None))
            key = produced[-1]["frame_key"]
            if dark_master is None and fits_file in without_dark:
                no_dark[key] = {**without_dark[fits_file], "calibrated": str(done),
                                "when": datetime.now().isoformat(timespec="seconds")}
            elif dark_master is not None:
                no_dark.pop(key, None)   # has its dark now
            if fits_file in redo:
                redone.append(_frame_key(done))
        if len(produced) < len(light_files):
            from astro_utils.pixinsight_cli import pixinsight_log_tail
            logger.error("PixInsight console for this batch (end):\n%s", pixinsight_log_tail())
        if produced:
            _record_frame_index(target, produced)
            if overrides:
                ovr.mark_applied(out_path, [r["raw_path"] for r in produced])

        # save updated calibration log
        with open(calib_log_path, 'r+') as f:
            f.seek(0)
            json.dump(log_data, f, indent=4)
            f.truncate()

    # exit pixinsight instance
    if exit_instance and process is not None:
        close_pixinsight(process)
    if json.dumps(no_dark, sort_keys=True, default=str) != no_dark_before:
        save_no_dark(out_path, no_dark)

    # Paths to directories with new/updated calibration logs, and the lights that failed
    out_dirs = sorted({out for (_, _, out, _, _, _, _) in calibration_groups if out.exists()})
    return {"out_dirs": out_dirs, "failed": failed_lights, "skipped": skipped, "recalibrated": redone,
            "no_dark": sum(1 for f in without_dark if f not in failed_lights)}


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _normalized_index(index, cache: dict) -> pd.DataFrame:
    """The master table as find_best_masterv2 sees it (XISF only, typed columns), made once per run."""
    key = ("_index", id(index))
    if key not in cache:
        df = index.copy()
        if "fmt" in df.columns:
            df = df[df["fmt"].astype("string").str.lower() == "xisf"]
        df["date"] = pd.to_datetime(df["date"], errors="coerce")
        df = df[df["date"].notna()]
        for col in ("gain", "offset", "exptime", "temp", "rot"):
            df[col] = pd.to_numeric(df[col], errors="coerce") if col in df.columns else float("nan")
        df["filter"] = df["filter"].astype("string").str.upper() if "filter" in df.columns else pd.NA
        cache[key] = df
    return cache[key]


def _closest_masters(index, need: str, entry: dict, max_flat_days=None, max_dark_months=None,
                     cache: dict | None = None) -> str:
    """Why a light got no master flat/dark: the nearest master in the library and each way it
    differs, by the rules find_best_masterv2 matches with, e.g. 'nearest: masterDark_300s_-10C_100gain__
    27112026.xisf (27-11-2026): offset 100 vs 8, temperature -10°C vs 0°C (no master dark has 0°C),
    8 months from the night (limit 7)'. Only lights without a match get here, and lights with the
    same settings and night share one answer (cache), so calibration isn't slowed down."""
    cache = {} if cache is None else cache
    key = (need, str(entry.get("night")), *(str(entry.get(k)) for k in ("filter", "exptime", "gain", "offset",
                                                                          "temp", "rotation")),
           max_flat_days, max_dark_months, id(index))
    if key not in cache:
        cache[key] = _diagnose_missing(index, need, entry, max_flat_days, max_dark_months, cache)
    return cache[key]


def _diagnose_missing(index, need, entry, max_flat_days, max_dark_months, cache) -> str:
    if index is None or len(index) == 0:
        return f"no master {need}s in the library"
    gain, offset = _num(entry.get("gain")), _num(entry.get("offset"))
    if gain is None or offset is None:
        return f"the light's header has no {HEADER_GAIN_KEY if gain is None else HEADER_OFFSET_KEY}"
    gain, offset = int(gain), int(offset)
    df = _normalized_index(index, cache)
    if df.empty:
        return f"no XISF master {need}s in the library"
    night = pd.Timestamp(str(entry["night"]))
    none = f"no master {need} has"
    # (passes, said when no master passes, how a master differs)
    checks = [(df["gain"] == gain, f"{none} gain {gain}", lambda r: f"gain {r['gain']:g} vs {gain}"),
              (df["offset"] == offset, f"{none} offset {offset}", lambda r: f"offset {r['offset']:g} vs {offset}")]
    if need == "flat":
        filt = entry.get("filter")
        if filt is not None:
            filt = str(filt).upper().strip()
            checks.append((df["filter"].notna() & (df["filter"] == filt), f"{none} filter {filt}",
                           lambda r: f"filter {r['filter']} vs {filt}"))
        rot = _num(entry.get("rotation"))
        if rot is not None:
            checks.append((df["rot"].isna() | ((df["rot"] - rot).abs() <= ROT_TOLERANCE),
                           f"{none} a rotation within ±{ROT_TOLERANCE:g}° of {rot:.1f}°",
                           lambda r: f"rotation {r['rot']:.1f}° vs {rot:.1f}° (tolerance ±{ROT_TOLERANCE:g}°)"))
        if max_flat_days is not None:
            days = (df["date"].dt.normalize() - night.normalize()).abs().dt.days
            checks.append((days <= int(max_flat_days), f"no master {need} is within {int(max_flat_days)} days of the night",
                           lambda r: f"{abs((r['date'].normalize() - night.normalize()).days)} days from the night "
                                     f"(limit {int(max_flat_days)})"))
    else:
        expt = _num(entry.get("exptime"))
        if expt is not None:
            checks.append((df["exptime"].notna() & (df["exptime"] == expt), f"{none} exposure {expt:g}s",
                           lambda r: f"exposure {r['exptime']:g}s vs {expt:g}s"))
        temp = _num(entry.get("temp"))
        if temp is not None:
            checks.append((df["temp"].isna() | (df["temp"] == temp), f"{none} temperature {temp:g}°C",
                           lambda r: f"temperature {r['temp']:g}°C vs {temp:g}°C"))
        if max_dark_months is not None:
            months = ((df["date"].dt.year * 12 + df["date"].dt.month) - (night.year * 12 + night.month)).abs()
            checks.append((months <= int(max_dark_months), f"no master {need} is within {int(max_dark_months)} months of the night",
                           lambda r: f"{abs((r['date'].year - night.year) * 12 + r['date'].month - night.month)} months "
                                     f"from the night (limit {int(max_dark_months)})"))
    fails = sum((~ok).astype(int) for ok, _, _ in checks)
    distance = (df["date"] - night).abs()
    order = pd.DataFrame({"fails": fails, "distance": distance}).sort_values(["fails", "distance"])
    best = df.loc[order.index[0]]
    if order.iloc[0]["fails"] == 0:   # e.g. the light's own settings were unreadable to the matcher
        return f"{Path(best['path']).name} looks like a match; check the light's header"
    why = []
    for ok, nothing, differs in checks:
        if not ok.loc[order.index[0]]:
            why.append(differs(best) + (f" ({nothing})" if not ok.any() else ""))
    return f"nearest: {Path(best['path']).name} ({best['date']:%d-%m-%Y}): " + ", ".join(why)


SKIPPED_FILE = "calibration_skipped.json"


def skipped_groups(skipped: list) -> list:
    """Skipped lights grouped by reason and settings, largest group first."""
    groups = defaultdict(list)
    for s in skipped:
        key = (s.get("need"), s.get("night"), s.get("filter"), s.get("exptime"), s.get("gain"),
               s.get("offset"), s.get("closest") or s.get("detail"))
        groups[key].append(s["light"])
    rows = [{"need": k[0], "night": k[1], "filter": k[2], "exptime": k[3], "gain": k[4], "offset": k[5],
             "closest": k[6], "lights": len(v), "example": Path(v[0]).name} for k, v in groups.items()]
    return sorted(rows, key=lambda r: -r["lights"])


def describe_group(g: dict) -> str:
    if g["need"] == "readable header":
        return f"{g['lights']} light(s) with an unreadable header (e.g. {g['example']}): {g['closest']}"
    return (f"{g['lights']} {g['filter']} {g['exptime']}s light(s), night of {g['night']}: no master {g['need']} "
            f"at gain {g['gain']} / offset {g['offset']} -- {g['closest']}")


def _record_skipped(out_dir: Path, light_dirs: list, skipped: list, sessions) -> None:
    """calibration_skipped.json beside calibration_log.json: the lights the latest
    runs couldn't calibrate. Entries for lights this run looked at are replaced."""
    path = out_dir / SKIPPED_FILE
    try:
        old = json.loads(path.read_text(encoding="utf-8")).get("skipped", [])
    except (OSError, ValueError):
        old = []
    seen = {str(p).lower() for d in light_dirs for p in Path(d).rglob("*.fits")}
    keep = [s for s in old if str(s.get("light", "")).lower() not in seen]
    data = {"checked": datetime.now().isoformat(timespec="seconds"), "sessions": sessions,
            "skipped": keep + skipped}
    if not data["skipped"]:
        path.unlink(missing_ok=True)
        return
    ensure_dir(out_dir)
    path.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")


NO_DARK_FILE = "calibration_no_dark.json"


def load_no_dark(out_dir: Path) -> dict:
    """{frame key: entry}: the target's calibrated lights that had no master dark
    (calibrated with the flat only, allow_no_dark)."""
    try:
        return dict(json.loads((Path(out_dir) / NO_DARK_FILE).read_text(encoding="utf-8")).get("frames") or {})
    except (OSError, ValueError, AttributeError):
        return {}


def save_no_dark(out_dir: Path, frames: dict) -> None:
    path = Path(out_dir) / NO_DARK_FILE
    if not frames:
        path.unlink(missing_ok=True)
        return
    ensure_dir(Path(out_dir))
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"updated": datetime.now().isoformat(timespec="seconds"), "frames": frames},
                              indent=2, default=str), encoding="utf-8")
    tmp.replace(path)


def load_skipped(out_dir: Path) -> dict:
    try:
        return json.loads((Path(out_dir) / SKIPPED_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"skipped": []}


def select_masters(fits_dict: dict, night, flat_index, dark_index, flats_dir: Path, darks_dir: Path,
                   max_flat_days_diff, max_dark_months_diff):
    """(flat, dark, missing) for one light: the masters calibration uses, and
    which required ones ("flat"/"dark") have no match. Darks aren't required
    when max_dark_months_diff < 0, flats when max_flat_days_diff is None."""
    gain, offset = fits_dict.get(HEADER_GAIN_KEY), fits_dict.get(HEADER_OFFSET_KEY)
    flat_meta = {
        HEADER_FILTER_KEY: fits_dict.get(HEADER_FILTER_KEY),
        HEADER_GAIN_KEY: gain,
        HEADER_OFFSET_KEY: offset,
        HEADER_ROTATION_KEY: fits_dict.get(HEADER_ROTATION_KEY),
    }
    flat = find_best_masterv2(flats_dir, flat_meta, night, max_days=max_flat_days_diff,
                              ignore_expt=True, ignore_temp=True, masters=flat_index)
    dark = None
    if max_dark_months_diff >= 0:
        dark_meta = {
            HEADER_GAIN_KEY: gain,
            HEADER_OFFSET_KEY: offset,
            HEADER_EXPTIME_KEY: fits_dict.get(HEADER_EXPTIME_KEY),
            HEADER_TEMPERATURE_KEY: fits_dict.get(HEADER_TEMPERATURE_KEY),
        }
        dark = find_best_masterv2(darks_dir, dark_meta, night, max_months=max_dark_months_diff,
                                  ignore_rot=True, ignore_filter=True, masters=dark_index)
    missing = []
    if flat is None and max_flat_days_diff is not None:
        missing.append("flat")
    if dark is None and max_dark_months_diff >= 0:
        missing.append("dark")
    return flat, dark, missing


def check_masters_for_target(target_name: str) -> dict:
    """Before recalibrating a target from scratch: would every light get its
    master flat/dark, and do those files still exist?

    Syncs skystack.db's master table with the master folders first (so a
    deleted master can't be picked), then runs the same selection as
    calibrate_lights for each light. Returns
      {"lights", "masters": {path: n lights}, "missing": [{"light", "need", "filter", ...}],
       "gone": [chosen masters not on disk], "previous_gone": [masters the last calibration
       used that no longer exist], "ok": bool}
    """
    target_dir = light_dir_of(target_name)
    if not target_dir.exists():
        raise FileNotFoundError(f"Target directory {target_dir} does not exist.")
    flat_index = load_master_index(FLATS_DIR, "FLAT")
    dark_index = load_master_index(DARKS_DIR, "DARK") if MAX_DARK_MONTHS_DIFF >= 0 else None
    if flat_index is None or (MAX_DARK_MONTHS_DIFF >= 0 and dark_index is None):
        return {"lights": 0, "masters": {}, "missing": [], "gone": [], "previous_gone": [], "ok": False,
                "error": "No master calibration index is available."}

    from skystack import calibration_overrides as ovr
    overrides = ovr.load(calibrated_dir_of(target_name))
    report = {"lights": 0, "masters": defaultdict(int), "missing": [], "gone": [], "previous_gone": []}
    hint_cache = {}
    for light in sorted(target_dir.rglob("*.fits")):
        report["lights"] += 1
        try:
            hdr = read_image_header_info(light, fmt="auto")
            night = observing_night(hdr)
            if night is None:
                raise ValueError("no DATE-LOC/DATE-OBS")
        except Exception as e:
            report["missing"].append({"light": str(light), "need": "readable header", "detail": str(e)})
            continue
        flat, dark, missing = select_masters(hdr, night, flat_index, dark_index, FLATS_DIR, DARKS_DIR,
                                             MAX_FLAT_DAYS_DIFF, MAX_DARK_MONTHS_DIFF)
        flat, dark, missing, _ = ovr.apply(ovr.for_light(overrides, light, hdr.get("DATE-OBS")), flat, dark, missing)
        for need in missing:
            entry = {
                "light": str(light), "need": need, "night": str(night),
                "filter": hdr.get(HEADER_FILTER_KEY), "exptime": hdr.get(HEADER_EXPTIME_KEY),
                "gain": hdr.get(HEADER_GAIN_KEY), "offset": hdr.get(HEADER_OFFSET_KEY),
                "temp": hdr.get(HEADER_TEMPERATURE_KEY), "rotation": hdr.get(HEADER_ROTATION_KEY),
            }
            entry["closest"] = _closest_masters(flat_index if need == "flat" else dark_index, need, entry,
                                                MAX_FLAT_DAYS_DIFF, MAX_DARK_MONTHS_DIFF, hint_cache)
            report["missing"].append(entry)
        for m in (flat, dark):
            if m is not None:
                report["masters"][str(m)] += 1

    report["masters"] = dict(report["masters"])
    report["gone"] = sorted(m for m in report["masters"] if not Path(m).exists())
    log_path = calibrated_dir_of(target_name) / "calibration_log.json"
    if log_path.exists():
        used = set()
        for by_filter in json.loads(log_path.read_text()).values():
            if isinstance(by_filter, dict):
                for by_expt in by_filter.values():
                    for entry in (by_expt.values() if isinstance(by_expt, dict) else []):
                        if isinstance(entry, dict):
                            used |= {entry.get(k) for k in ("flat_master", "dark_master") if entry.get(k)}
        report["previous_gone"] = sorted(m for m in used if not Path(m).exists())
    report["ok"] = report["lights"] > 0 and not report["missing"] and not report["gone"]
    return report


# ---- choosing masters by hand (dashboard) -----------------------------------------

def light_table(target_name: str, session: str | None = None) -> list:
    """One row per raw light (of a session folder, or all): when it was taken, its
    filter/exposure/rotation/gain/offset, and the masters calibration picks for it
    automatically. For choosing masters by hand (skystack.calibration_overrides)."""
    from astro_utils.fits_helpers import _parse_header_datetime

    light_dir = light_dir_of(target_name) / session if session else light_dir_of(target_name)
    if not light_dir.exists():
        return []
    flat_index = load_master_index(FLATS_DIR, "FLAT")
    dark_index = load_master_index(DARKS_DIR, "DARK") if MAX_DARK_MONTHS_DIFF >= 0 else None
    from astro_utils.fits_helpers import image_header_info

    rows = []
    for light in sorted(light_dir.rglob("*.fits")):
        try:
            full = read_header_info(light, fmt="auto")
            hdr = image_header_info(full)
        except Exception as e:
            logger.warning(f"Can't read the header of {light.name}: {e}")
            continue
        night = observing_night(hdr)
        taken = _parse_header_datetime(hdr.get("DATE-LOC")) or _parse_header_datetime(hdr.get("DATE-OBS"))
        flat = dark = None
        if night is not None and flat_index is not None:
            flat, dark, _ = select_masters(hdr, night, flat_index, dark_index, FLATS_DIR, DARKS_DIR,
                                           MAX_FLAT_DAYS_DIFF, MAX_DARK_MONTHS_DIFF)
        rows.append({
            "light": str(light), "name": light.name, "date_obs": hdr.get("DATE-OBS"),
            "taken": taken.isoformat(sep=" ", timespec="seconds") if taken else None,
            "night": str(night) if night else None, "filter": hdr.get(HEADER_FILTER_KEY),
            "exptime": hdr.get(HEADER_EXPTIME_KEY), "rotation": hdr.get(HEADER_ROTATION_KEY),
            "gain": hdr.get(HEADER_GAIN_KEY), "offset": hdr.get(HEADER_OFFSET_KEY),
            "temp": hdr.get(HEADER_TEMPERATURE_KEY),
            "altitude": _number(full.get("CENTALT") or full.get("OBJCTALT")),
            "pier": str(full.get("PIERSIDE") or "").strip().title() or None,
            "auto_flat": str(flat) if flat else None, "auto_dark": str(dark) if dark else None,
        })
    return rows


def _number(v):
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def meridian_flips(rows: list) -> dict:
    """Per night (rows of light_table): where the target crossed the meridian. Returns
    {night: {"peak": light at the highest altitude (None if that's the first/last frame:
    no crossing in these frames), "peak_alt", "peak_time", "flip": first light on the new
    pier side (None if PIERSIDE never changes), "flip_time", "sides": (before, after)}}."""
    out = {}
    by_night: dict = defaultdict(list)
    for r in rows:
        if r.get("taken"):
            by_night[r.get("night")].append(r)
    for night, rs in by_night.items():
        rs = sorted(rs, key=lambda r: r["taken"])
        info = {"peak": None, "peak_alt": None, "peak_time": None, "flip": None, "flip_time": None, "sides": None}
        alts = [(i, r["altitude"]) for i, r in enumerate(rs) if r.get("altitude") is not None]
        if alts:
            i, alt = max(alts, key=lambda a: a[1])
            if alts[0][0] < i < alts[-1][0]:      # a maximum inside the night, not just its start/end
                info.update(peak=rs[i]["light"], peak_alt=alt, peak_time=rs[i]["taken"])
        sides = [(i, r["pier"]) for i, r in enumerate(rs) if r.get("pier")]
        for (_, a), (j, b) in zip(sides, sides[1:]):
            if a != b:
                info.update(flip=rs[j]["light"], flip_time=rs[j]["taken"], sides=(a, b))
                break
        out[night] = info
    return out


def master_candidates(kind: str, lights: list, window_days: int = 60, limit: int = 40) -> list:
    """Masters that could calibrate these lights (rows of light_table), nearest night first:
    flats of their filter, darks of their exposure. Each {"path", "name", "date", "days",
    "filter", "exptime", "gain", "offset", "rot", "temp", "settings_match"}; settings_match
    is False when gain/offset differ from the lights'."""
    index = load_master_index(FLATS_DIR if kind == "flat" else DARKS_DIR, kind.upper())
    if index is None or index.empty or not lights:
        return []
    df = index.copy()
    if "fmt" in df.columns:
        df = df[df["fmt"].astype("string").str.lower() == "xisf"]
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    for col in ("gain", "offset", "exptime", "rot", "temp"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    if kind == "flat":
        filters = {str(l["filter"]).upper() for l in lights if l.get("filter")}
        if filters:
            df = df[df["filter"].astype("string").str.upper().isin(filters)]
    else:
        expts = {float(l["exptime"]) for l in lights if l.get("exptime") is not None}
        if expts:
            df = df[df["exptime"].isin(expts)]
    nights = [pd.Timestamp(l["night"]) for l in lights if l.get("night")]
    centre = min(nights) + (max(nights) - min(nights)) / 2 if nights else pd.Timestamp.now()
    df = df.assign(days=(df["date"] - centre).dt.days)
    df = df[df["days"].abs() <= window_days] if kind == "flat" else df
    settings = {(l.get("gain"), l.get("offset")) for l in lights}
    out = []
    for r in df.assign(a=df["days"].abs()).sort_values(["a", "path"]).head(limit).itertuples():
        g = None if pd.isna(r.gain) else int(r.gain)
        o = None if pd.isna(r.offset) else int(r.offset)
        out.append({"path": str(r.path), "name": Path(r.path).name,
                    "date": r.date.strftime("%Y-%m-%d") if pd.notna(r.date) else "?",
                    "days": None if pd.isna(r.days) else int(r.days), "filter": r.filter,
                    "exptime": None if pd.isna(r.exptime) else float(r.exptime), "gain": g, "offset": o,
                    "rot": None if pd.isna(r.rot) else float(r.rot),
                    "temp": None if pd.isna(r.temp) else float(r.temp),
                    "settings_match": (g, o) in settings})
    return out


# ---- which raw frame a calibrated file is (see skystack_db.frame_index) --------------

def _frame_key(calibrated: Path) -> str:
    from skystack.pipeline import frame_key
    return frame_key(calibrated)


def _index_row(raw: Path, calibrated: Path, date_obs) -> dict:
    return {"frame_key": _frame_key(calibrated), "raw_path": str(raw), "calibrated_path": str(calibrated),
            "date_obs": date_obs}


def _load_frame_index(target: str) -> dict:
    try:
        from skystack_db import SkyStackDatabase
        with SkyStackDatabase(DB_PATH) as db:
            return db.frame_index(target)
    except Exception as e:
        logger.warning(f"Frame index unavailable ({e}); matching calibrated files by name only")
        return {}


def _record_frame_index(target: str, rows: list) -> None:
    try:
        from skystack_db import SkyStackDatabase
        with SkyStackDatabase(DB_PATH) as db:
            db.record_frames(target, rows)
    except Exception as e:
        logger.warning(f"Couldn't record {len(rows)} frames in the frame index: {e}")


def _same_exposure(calibrated: Path, date_obs) -> "bool | None":
    """Whether a calibrated file was made from the exposure with this DATE-OBS
    (ImageCalibration keeps the light's keywords); None if it can't be told."""
    if not date_obs:
        return None
    try:
        theirs = read_header_info(calibrated).get("DATE-OBS")
    except Exception as e:
        logger.warning(f"Can't read the header of {calibrated.name}: {e}")
        return None
    if not theirs:
        return None
    return str(theirs).strip()[:19] == str(date_obs).strip()[:19]


def _already_calibrated(raw: Path, date_obs, by_raw: dict, existing: dict, dates) -> "Path | None":
    """The calibrated file for this raw frame, if there is one: recorded in the
    frame index, or found by name (night-dated, or the older calendar-dated
    naming) with a matching DATE-OBS."""
    recorded = by_raw.get(str(raw.resolve()).lower())
    if recorded is not None and recorded.exists():
        return recorded
    for d in dates:
        if d is None:
            continue
        for ext in (".xisf", ".fits"):
            found = existing.get(f"{raw.stem}__{d:%d%m%Y}_c{ext}")
            # an unreadable header under this frame's night-dated name is trusted (older runs);
            # under the calendar-dated name it may well be another night's frame, so it isn't
            if found is not None and (_same_exposure(found, date_obs)
                                      or (_same_exposure(found, date_obs) is None and d == dates[0])):
                return found
    return None


def _unique_token(raw: Path, night, date_obs, existing: dict, planned: dict) -> str:
    """'DDMMYYYY' for the night -- or 'DDMMYYYY-2', -3, ... if a *different*
    frame already has (or is about to get) that name, so nothing is overwritten."""
    base = f"{night:%d%m%Y}"
    for n in range(1, 100):
        token = base if n == 1 else f"{base}-{n}"
        name = f"{raw.stem}__{token}"
        other = planned.get(name)
        if other is not None and other != raw:
            continue
        clash = [existing.get(f"{name}_c{ext}") for ext in (".xisf", ".fits")]
        if any(c is not None and _same_exposure(c, date_obs) is not True for c in clash):
            continue   # taken by another (or an unidentifiable) frame: never overwrite it
        return token
    raise RuntimeError(f"Couldn't find a free output name for {raw}")


def run_calibration_for_target(target_name: str, sessions: list | None = None,
                               overwrite: bool | None = None, allow_no_dark: bool = False,
                               flats_use_darks: str | None = None) -> Path:
    """Run calibration for a single target using this module's config-loaded
    settings (flats/darks dirs, tolerances, PixInsight instance, etc).

    Factored out of main() so a specific target can be calibrated on demand
    (e.g. from skystack_ui.py) without going through config.yaml's single
    TARGET_NAME. `sessions` limits it to those session folders under
    LIGHT/<target>/ (e.g. ["2024-12-05"]); all sessions when omitted.
    Returns the target's output directory.
    """
    target_dir = light_dir_of(target_name)
    if not target_dir.exists():
        raise FileNotFoundError(f"Target directory {target_dir} does not exist.")

    light_dirs = [target_dir / s for s in sessions] if sessions else [target_dir]
    failed, skipped = [], []
    for light_dir in light_dirs:
        if not light_dir.exists():
            raise FileNotFoundError(f"Session directory {light_dir} does not exist.")
        result = calibrate_lights(light_dir,
                         FLATS_DIR,
                         MAX_FLAT_DAYS_DIFF,
                         DARKS_DIR,
                         MAX_DARK_MONTHS_DIFF,
                         CALIBRATED_OUTPUT_DIR,
                         PIXINSIGHT_INSTANCE,
                         OVERWRITE_EXISTING if overwrite is None else overwrite,
                         EXIT_INSTANCE,
                         target_out_dir=calibrated_dir_of(target_name),
                         allow_no_dark=allow_no_dark,
                         flats_use_darks=flats_use_darks,
                         )
        failed += result["failed"]
        skipped += result.get("skipped", [])
        if result.get("recalibrated"):
            from skystack.pipeline import forget_frames
            forget_frames(config, target_name, result["recalibrated"],
                          reason="recalibrated (masters chosen by hand, or a master dark it lacked)")

    target_out_dir = calibrated_dir_of(target_name)
    _record_skipped(target_out_dir, light_dirs, skipped, sessions)
    calib_log_path = target_out_dir / "calibration_log.json"
    if calib_log_path.exists():
        plot_summary(calib_log_path)
        logger.info(f"Summary plot saved for {target_out_dir}")

    if skipped:
        logger.warning("%d light frame(s) were NOT calibrated:", len(skipped))
        for g in skipped_groups(skipped):
            logger.warning("  %s", describe_group(g))
    if failed or skipped:
        raise CalibrationIncomplete(failed, target_out_dir, skipped)
    return target_out_dir


class CalibrationIncomplete(RuntimeError):
    """Some lights weren't calibrated: PixInsight produced no file (failed), or they
    were never sent to it -- no matching master or unreadable header (skipped)."""

    def __init__(self, failed: list, out_dir: Path, skipped: list = ()):
        self.failed, self.out_dir, self.skipped = list(failed), out_dir, list(skipped)
        parts = []
        if self.skipped:
            groups = skipped_groups(self.skipped)
            parts.append(f"{len(self.skipped)} light frame(s) skipped -- " + describe_group(groups[0])
                         + (f" (and {len(groups) - 1} more group(s), see the log above)" if len(groups) > 1 else ""))
        if self.failed:
            parts.append(f"{len(self.failed)} light frame(s) got no output from PixInsight, "
                         f"e.g. {Path(self.failed[0]).name} (see the log above for its console output)")
        super().__init__(". ".join(parts) + f". Anything else calibrated is in {out_dir}.")


def main():
    logger.info("Starting calibration process...")
    if TARGET_NAME is None:
        logger.error("TARGET_NAME must be specified in config.yaml. Exiting.")
        return

    try:
        run_calibration_for_target(TARGET_NAME)
    except FileNotFoundError as e:
        logger.error(str(e))
        return

    logger.info("Calibration process finished.")


if __name__ == "__main__":
    main()