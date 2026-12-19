#!/usr/bin/env python3
import argparse
from pathlib import Path
from collections import defaultdict
from astro_utils.config_loader import load_config
from astro_utils.fits_helpers import read_image_header_info, parse_date_from_path, get_val, write_header_info, append_to_master_index_parquet, detect_format
from astro_utils.pixinsight_cli import (MIN_INTEGRATION_FRAMES, close_pixinsight, launch_pixinsight,
                                        stack_with_pixinsight)
from skystack import flat_darks
from astro_utils.file_ops import ensure_dir
import logging
import shutil
import os

logger = logging.getLogger(__name__)

# Get config
config = load_config(Path(__file__).parent / "config.yaml")
LOG_LEVEL = str(config.get("log_level", "INFO")).upper()
logger.setLevel(LOG_LEVEL)
HEADER_FILTER_KEY = config.get("header_filter_key")
HEADER_ROTATION_KEY = config.get("header_rotation_key")
HEADER_GAIN_KEY = config.get("header_gain_key")
HEADER_OFFSET_KEY = config.get("header_offset_key")
HEADER_EXPTIME_KEY = config.get("header_exptime_key")
HEADER_TEMPERATURE_KEY = config.get("header_temperature_key") 
HEADER_IMGTYPE_KEY = config.get("header_img_type_key")
# Flats whose median is below this (ADU, 16-bit) have no light in them: the panel was off or
# the scope covered. A master from them divides the lights by bias and read noise.
FLAT_MIN_ADU = float(config.get("flat_min_adu", 2000))
EMPTY_DIR = "EMPTY"   # <folder>/EMPTY/: flats set aside for that (never stacked)

# Darks for flats: a short master dark matching the flats' exposure, gain and offset is
# subtracted from each flat batch before it's integrated (skystack/flat_darks.py).
# flats_use_darks: auto | required | off
FLAT_DARK_MODE = flat_darks.global_mode(config)


def median_adu(path: Path):
    """A frame's median level in 16-bit ADU (a subsample of the centre), or None if unreadable."""
    import numpy as np
    try:
        if Path(path).suffix.lower() == ".xisf":
            from xisf import XISF
            data = XISF.read(str(path))
        else:
            from astropy.io import fits
            with fits.open(path, memmap=False) as h:
                data = h[0].data
        a = np.asarray(data, dtype=np.float64).squeeze()
        if a.ndim == 3:
            a = a[..., 0] if a.shape[-1] <= 4 else a[0]
        h, w = a.shape
        a = a[h // 4:3 * h // 4:4, w // 4:3 * w // 4:4]
        med = float(np.median(a))
        return med * 65535 if a.max() <= 1.5 else med
    except Exception as e:
        logger.warning(f"Couldn't read the level of {Path(path).name}: {e}")
        return None


def no_light(batch) -> list:
    """The levels of a few of the flats (first, middle, last) if all of them are below
    FLAT_MIN_ADU, else []."""
    picks = list(dict.fromkeys([batch[0], batch[len(batch) // 2], batch[-1]]))
    levels = [median_adu(f) for f in picks]
    return levels if all(v is not None and v < FLAT_MIN_ADU for v in levels) else []


def move_to_used(file: Path):
    used_dir = file.parent / "USED"
    used_dir.mkdir(exist_ok=True)
    dest = used_dir / file.name
    try:
        file.rename(dest)
    except OSError:
        shutil.move(str(file), str(dest))  # fallback for cross-device move

def group_by_settings(dir: Path, header_keys=None, input_fmt: str = "fits"):
    groups = defaultdict(list)
    patterns = ["*.fits"] if input_fmt == "fits" else ["*.xisf"] if input_fmt == "xisf" else ["*.fits", "*.xisf"]

    for pat in patterns:
        for f in dir.rglob(pat):
            if "USED" in f.parts or EMPTY_DIR in f.parts or flat_darks.SUBTRACTED_DIR in f.parts:
                continue
            logger.debug(f"Processing {f}")
            try:
                info = read_image_header_info(f, fmt="auto")
                date_obs = parse_date_from_path(f)
                if date_obs is None:
                    continue

                key_dict = {k: info.get(k) for k in header_keys}
                key_dict["date"] = date_obs.strftime("%Y-%m-%d")
                key = tuple(key_dict.items())
                groups[key].append((f, date_obs))

            except OSError:
                logger.error(f"OSError: likely corrupt file: {f}")
            except Exception as e:
                logger.error(f"Error processing {f}: {e}")
    return groups


def safe_fmt(value, fmt=str):
    if value is None:
        return "NA"
    try:
        return fmt(value)
    except Exception:
        return str(value)

def stack(groups: dict, output_dir: Path, master_name_pref:str, master_name_fmt:dict, 
          max_days_diff=0, rot_tolerance=None,
          instance=None, exit_instance=None,
          fmt:str=".xisf",
          update_index:bool=True,
          index_path: Path = None,
          type:str=None):
    """master_name_fmt os a dict where the keys are the unit and the values are tuples of the format strings and units. 
    DO NOT INCLUDE DATE! This will be added automatically following a specific format, i.e. `__%d%m%Y`.
    master_name_pref is a prefix for the master name. E.g., for `flat`, we get `masterFlat`.
    => DEFAULT FORMAT IS .xisf, but can be changed to .fits if needed."""
    
    force_new_inst = True
    if instance is not None and instance < 0:
        force_new_inst = False
        instance = None

    ensure_dir(output_dir)
    ngroups = len(groups)
    
    # launch pixinsight
    pix = None
    if force_new_inst and ngroups > 0:
        pix = launch_pixinsight(instance=instance)
        
    too_few = []   # batches PixInsight can't integrate: reported once the others are made
    empty = []     # flats with no light, set aside in EMPTY/
    waiting = []   # flats with no master dark to subtract (flats_use_darks: required): left where they are
    dark_index = None   # the short master darks, read once
    pref = master_name_pref.lower()
    # flats: fewer than flat_min_frames (5) make a poor master; remove them with
    # `run_routine.py remove-small-flats` or the dashboard's Calibration page
    from skystack import small_flats
    min_frames = small_flats.min_frames(config) if pref == "flat" else MIN_INTEGRATION_FRAMES
    i = 1
    for key, files_dates in groups.items():
        logger.debug(f"Processing group {i}/{ngroups} with {len(files_dates)} files.")
        i += 1
        files_dates.sort(key=lambda x: x[1])
        while files_dates:
            base_date = files_dates[0][1]
            batch = [fd[0] for fd in files_dates if abs((fd[1] - base_date).days) <= max_days_diff]
            window = list(batch)
            if rot_tolerance is not None:
                rot = get_val(HEADER_ROTATION_KEY, key)
                if rot is not None:
                    filtered = []
                    for file in batch:
                        info = read_image_header_info(file, fmt="auto")   # works for .fits or .xisf
                        frot = info.get(HEADER_ROTATION_KEY)
                        if frot is None:
                            continue
                        if abs(frot - rot) <= rot_tolerance:
                            filtered.append(file)
                    batch = filtered

            logger.debug(f"Processing batch for key {key} with {len(batch)} files.")
            # drop the whole date window: a frame the rotation check left out would otherwise
            # come back as the next batch's first frame, forever
            files_dates = [fd for fd in files_dates if fd[0] not in window]
            if len(batch) < min_frames:
                where = sorted({str(Path(f).parent) for f in window}) or ["?"]
                logger.error(f"Not making a master {master_name_pref.lower()} from {len(batch)} frame(s) taken "
                             f"{base_date:%Y-%m-%d} ({dict(key)}): it needs at least "
                             f"{min_frames}. In {', '.join(where)}")
                too_few.append(f"{base_date:%Y-%m-%d} {dict(key)}: {len(batch)} frame(s) in {', '.join(where)}")
                continue
            levels = no_light(batch) if pref == "flat" else []
            if levels:
                for file in batch:
                    to = file.parent / EMPTY_DIR / file.name
                    to.parent.mkdir(exist_ok=True)
                    shutil.move(str(file), str(to))
                where = sorted({str(Path(f).parent) for f in batch})
                logger.error(f"Not making a master flat from {len(batch)} flats taken {base_date:%Y-%m-%d} "
                             f"({dict(key)}): they have no light in them (median "
                             f"{', '.join(f'{v:.0f}' for v in levels)} ADU, under flat_min_adu "
                             f"{FLAT_MIN_ADU:g}; the panel off or the scope covered?). Moved to "
                             f"{EMPTY_DIR}/ in {', '.join(where)}")
                empty.append(f"{base_date:%Y-%m-%d} {dict(key)}: {len(batch)} flats at ~{levels[0]:.0f} ADU, "
                             f"moved to {EMPTY_DIR}/ in {', '.join(where)}")
                continue

            darkflat = None
            if pref == "flat" and FLAT_DARK_MODE != "off":
                info = read_image_header_info(batch[0], fmt="auto")
                if dark_index is None:
                    dark_index = flat_darks.dark_index(config)
                darkflat = flat_darks.find_dark(config, info, base_date, index=dark_index)
                if darkflat is None:
                    what = (f"{len(batch)} flats taken {base_date:%Y-%m-%d} ({dict(key)}): no master dark of "
                            f"their exposure, gain and offset within {config.get('flat_dark_search_days', 30)} "
                            "days")
                    if FLAT_DARK_MODE == "required":
                        logger.error(f"Not stacking {what} yet (flats_use_darks: required)")
                        waiting.append(what)
                        continue
                    logger.warning(f"Stacking {what}, so the master keeps their bias")

            # Format master name using provided template
            master_name = "master" + pref.capitalize()
            for k, v in master_name_fmt.items():
                master_name += f"_{safe_fmt(get_val(k, key), v[0])}{v[1]}"
            fmt = fmt.lower()
            fmt =  fmt if fmt.startswith(".") else "." + fmt
            assert fmt == ".xisf" or fmt == ".fits", "Unsupported format. Use .xisf or .fits"
            master_name += f"__{base_date.strftime('%d%m%Y')}{fmt}"            
            
            out_path = output_dir / master_name
            frames = batch
            if darkflat is not None:
                logger.info(f"Subtracting {darkflat.name} from {len(batch)} flats for {master_name}")
                frames = flat_darks.subtract(batch, darkflat, base_date, instance=instance)
            try:
                stack_with_pixinsight(frames,
                                      out_path,
                                      instance=instance)
            finally:
                if darkflat is not None:
                    flat_darks.cleanup(batch)
            # check if file was created
            if out_path.exists():
                # Add necessary FITS header info
                src_info = read_image_header_info(batch[0], fmt="auto")
                header_dict = {
                    HEADER_FILTER_KEY: src_info.get(HEADER_FILTER_KEY),
                    HEADER_ROTATION_KEY: src_info.get(HEADER_ROTATION_KEY),
                    HEADER_GAIN_KEY: src_info.get(HEADER_GAIN_KEY),
                    HEADER_OFFSET_KEY: src_info.get(HEADER_OFFSET_KEY),
                    HEADER_EXPTIME_KEY: src_info.get(HEADER_EXPTIME_KEY),
                    HEADER_TEMPERATURE_KEY: src_info.get(HEADER_TEMPERATURE_KEY),
                    HEADER_IMGTYPE_KEY: f"Master {pref.capitalize()}",
                }
                if darkflat is not None:
                    header_dict[flat_darks.KEYWORD] = darkflat.name   # what was subtracted from its flats
                logger.debug(f"Updating header for {out_path} with {header_dict}")
                write_header_info(out_path, header_dict, fmt="auto")
                logger.debug(f"Created master {master_name_pref.lower()}: {out_path}")
                
                # Update master index parquet file
                if update_index:
                    assert index_path is not None, "index_path must be provided if update_index is True"
                    assert type is not None and type.lower() in ['flat', 'dark'], "type must be provided if update_index is True. Valid values are 'FLAT' or 'DARK'."
                    append_to_master_index_parquet(index_path, out_path, type.upper())
                
                # Move files to USED, and record them next to the master (client exports of raw flats/darks)
                used = []
                for file in batch:
                    if "USED" not in file.parts:
                        move_to_used(file)
                        file = file.parent / "USED" / file.name
                    used.append(file)
                try:
                    from skystack.calibration_sources import write_sources
                    write_sources(out_path, used, darkflat=darkflat)
                except Exception as e:
                    logger.warning(f"Couldn't record the frames of {out_path.name}: {e}")
            else:
                logger.error(f"Failed to create master {master_name_pref.lower()}: {out_path}")
                break

    # exit pixinsight instance
    if exit_instance and pix is not None:
        close_pixinsight(pix)
    problems = []
    if empty:
        problems.append(f"{len(empty)} flat batch(es) have no light in them, so no master was made "
                        "(take them again): " + "; ".join(empty))
    if waiting:
        problems.append(f"{len(waiting)} flat batch(es) wait for a master dark (take darks at the flats' "
                        "exposure, gain and offset, or set flats_use_darks: auto): " + "; ".join(waiting))
    if too_few:
        problems.append(f"{len(too_few)} {master_name_pref.lower()} batch(es) have fewer than "
                        f"{min_frames} frames, so no master was made for them (take more, or "
                        + ("remove them: Calibration page > Flat batches too small, or run_routine.py "
                           "remove-small-flats" if pref == "flat" else "move them out of the folder")
                        + "): " + "; ".join(too_few))
    if problems:
        raise RuntimeError(" ".join(problems))