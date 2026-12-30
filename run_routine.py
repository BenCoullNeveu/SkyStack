"""SkyStack pipeline runner.

    python run_routine.py                       # transfer + master calibration frames (as before)
    python run_routine.py run    -t "M 31" [-s 2024-12-05 ...] [--triage local|send|build]
        [transfer] -> [masters] -> calibrate -> measure -> reference -> register -> triage
        --triage local  opens the triage tool here; "Finish review" carries on with
                        apply decisions -> stack -> [postprocess] -> [export]
        --triage send   (default) sends the page to reviewers and stops
    python run_routine.py finish -t "M 31" decisions.json [more.json ...]
                                                # apply triage -> stack -> [postprocess] -> [export]

Each stage can also be run on its own:
    transfer | masters | calibrate | measure | reference | register | triage [--local] |
    apply-triage | stack | postprocess | export | add-processed | status

-t defaults to config.yaml's target_name. -s/--session limits the run to
session folders under LIGHT/<target>/ (repeatable); default is every session.
"""
import argparse
import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path

from astro_utils.config_loader import load_config
from skystack import pipeline as P

config = load_config(Path(__file__).parent / "config.yaml")
LOG_LEVEL = str(config.get("log_level")).upper()
logging.basicConfig(level=LOG_LEVEL,
                    format='%(asctime)s - %(levelname)s - %(message)s',
                    datefmt='%Y-%m-%d %H:%M:%S')
logger = logging.getLogger(__name__)

TRIAGE_MODES = ("local", "web", "send", "build", "auto")


NO_DARK_HELP = ("Lights with a master flat but no matching master dark are calibrated with the flat only, "
                "not skipped. Recorded: the dashboard flags every stack with them, and a later calibrate "
                "recalibrates them once a matching master dark exists")

def build_parser():
    parser = argparse.ArgumentParser(description="SkyStack processing pipeline")
    sub = parser.add_subparsers(dest="command")

    def add(name, help_, target=True, sessions=True):
        p = sub.add_parser(name, help=help_)
        if target:
            p.add_argument("-t", "--target", default=config.get("target_name"),
                           help="Target folder name under LIGHT/ (default: config target_name)")
        if sessions:
            p.add_argument("-s", "--session", action="append", dest="sessions", metavar="FOLDER",
                           help="Session folder under LIGHT/<target>/ (repeatable; default: all)")
        return p

    def add_reference_args(p):
        p.add_argument("--reference-frame", metavar="FILE",
                       help="Register against this light (path or file name) instead of the "
                            "plate-solved bounding-box canvas")
        p.add_argument("--canvas", choices=["union", "intersection"],
                       help="Canvas mode (default: registration.canvas in config)")
        p.add_argument("--rebuild-reference", action="store_true",
                       help="Make a new canvas reference even if the existing one covers every frame "
                            "(frames registered against the old one are then re-registered)")
        add_far_frames_arg(p)

    def add_far_frames_arg(p):
        p.add_argument("--far-frames", choices=list(P.FAR_FRAME_CHOICES), default=None,
                       help="When a few frames far from the rest make the union canvas too large: reject "
                            "(leave them out), keep, or ask (default: registration.far_frames; jobs then "
                            "stop and the dashboard asks)")
        p.add_argument("--max-rotation", type=float, default=None, metavar="DEG",
                       help="Frames turned more than this from the others (degrees, modulo 180) are still "
                            "registered and stacked but kept out of the canvas (default: registration.max_rotation, 5)")

    def add_export_args(p):
        p.add_argument("--raw-lights", choices=["none", "kept", "all"],
                       help="Include raw LIGHT frames: none, kept (passed triage) or all "
                            "(default: client_export.include_raw_lights)")
        p.add_argument("--calibrated-lights", choices=["none", "kept", "all"],
                       help="Include calibrated LIGHT frames: none, kept or all "
                            "(default: client_export.include_calibrated_lights)")
        p.add_argument("--only-solved", action=argparse.BooleanOptionalAction, default=None,
                       help="Leave out raw/calibrated frames ASTAP couldn't plate solve (usually badly tracked "
                            "or clouded; default: client_export.only_plate_solved, on)")
        p.add_argument("--with-calibration", action="store_true", default=None,
                       help="Include the master flats/darks used for the included lights "
                            "(with no lights included: for the kept frames)")
        p.add_argument("--no-calibration", action="store_false", dest="with_calibration",
                       help="Leave calibration masters out even if config includes them")
        p.add_argument("--calibration-frames", action=argparse.BooleanOptionalAction, default=None,
                       help="Include the raw flats/darks the calibration masters were stacked from, where they "
                            "still exist (with or without --with-calibration; default: "
                            "client_export.include_calibration_frames)")
        p.add_argument("--processed", action=argparse.BooleanOptionalAction, default=None,
                       help="Include the post-processed (e.g. BlurXTerminator-corrected) masters "
                            "(default: client_export.include_processed)")
        p.add_argument("--preview", metavar="NAME",
                       help="Colour image copied, unzipped, next to the client zip as its thumbnail: auto, "
                            "none, or a combination/JPEG name (default: client_export.preview, auto)")
        p.add_argument("--color-images", action=argparse.BooleanOptionalAction, default=None,
                       help="Include the colour images, JPEG and XISF (default: client_export.include_color; "
                            "share-masters: no)")
        p.add_argument("--rejected", action=argparse.BooleanOptionalAction, default=None,
                       help="With --raw-lights/--calibrated-lights kept: also the frames rejected in triage "
                            "(default: client_export.include_rejected)")
        p.add_argument("--separate-rejected", action=argparse.BooleanOptionalAction, default=None,
                       help="Put rejected frames under rejected/ instead of with the kept ones "
                            "(default: client_export.separate_rejected, off)")
        p.add_argument("--yes-large", action="store_true",
                       help="Don't ask before an export/copy larger than client_export.warn_size_gb (10 GB)")

    def add_stack_args(p):
        p.add_argument("--weighting", metavar="PRESET",
                       help="Subframe weighting: psf_signal, none, nebula, galaxy, dsc, custom, or a preset from "
                            "stacking.weighting_presets (default: stacking.weighting)")
        p.add_argument("--local-normalization", action=argparse.BooleanOptionalAction, default=None,
                       help="Local normalization before integrating (default: stacking.local_normalization)")
        p.add_argument("--drizzle", action=argparse.BooleanOptionalAction, default=None,
                       help="Also make a drizzled master (default: stacking.drizzle.enabled)")
        p.add_argument("--drizzle-scale", type=float, help="Drizzle scale (default: stacking.drizzle.scale, 2)")
        p.add_argument("--drizzle-shrink", type=float, help="Drop shrink (default: stacking.drizzle.drop_shrink, 0.9)")
        p.add_argument("--drizzle-kernel", choices=P.DRIZZLE_KERNELS,
                       help="Drizzle kernel (default: stacking.drizzle.kernel, square)")
        p.add_argument("--rejection", choices=list(P.REJECTION_METHODS),
                       help="Pixel rejection (default: stacking.rejection, auto = by frame count)")
        p.add_argument("--trail-masking", action=argparse.BooleanOptionalAction, default=None,
                       help="Find satellite/aircraft trails in each frame and leave them out of the stack "
                            "(default: stacking.trail_masking.enabled)")
        p.add_argument("--trail-image", action=argparse.BooleanOptionalAction, default=None,
                       help="Also save an image of each frame with a trail, the masked band marked, beside "
                            "the stack log in LOGS/stacks/ (default: stacking.trail_masking.image)")
        p.add_argument("--rejection-param", action="append", default=[], metavar="NAME=VALUE",
                       help="Rejection threshold, e.g. sigmaLow=4 sigmaHigh=3 (ImageIntegration names; "
                            "repeatable; default: stacking.rejection_params, else WBPP's)")

    def add_color_args(p, combos=True):
        from skystack.color import COMBINATIONS
        from skystack.continuum import STAR_REMOVAL
        if combos:
            p.add_argument("--combo", action="append", dest="combos", choices=list(COMBINATIONS), metavar="NAME",
                           help="Colour combination, repeatable: " + ", ".join(COMBINATIONS)
                                + " (default: color_image.combinations)")
        p.add_argument("--star-removal", choices=list(STAR_REMOVAL), default=None,
                       help="Continuum subtraction: how to make the starless versions (default: continuum.star_removal)")
        if combos:
            from skystack.color import GRADIENT_METHODS
            p.add_argument("--autocrop", action=argparse.BooleanOptionalAction, default=None,
                           help="Colour images: crop to the area every channel covers "
                                "(default: color_image.prepare.autocrop)")
            p.add_argument("--gradient", choices=list(GRADIENT_METHODS), default=None,
                           help="Colour images: gradient removal before AutoIntegrate "
                                "(default: color_image.prepare.gradient)")
            p.add_argument("--keep-xisf", action=argparse.BooleanOptionalAction, default=None,
                           help="Colour images: also keep the XISF, not just the JPEG "
                                "(default: color_image.keep_xisf, off)")

    def add_acp_arg(p):
        p.add_argument("--acp", action=argparse.BooleanOptionalAction, default=None,
                       help="Push the masters to Astro Coverage Planner after stacking (default: acp_export.after_stack)")

    def add_after_triage_args(p):
        """What happens once triage decisions are in: stack, then these."""
        add_stack_args(p)
        add_acp_arg(p)
        p.add_argument("--postprocess", action=argparse.BooleanOptionalAction, default=None,
                       help="Post-process the masters after stacking (default: postprocess.after_stack)")
        p.add_argument("--step", action="append", dest="steps", metavar="PRESET",
                       help="Post-processing preset, in order (repeatable; default: postprocess.default_steps)")
        add_color_args(p)
        p.add_argument("--continuum", action=argparse.BooleanOptionalAction, default=None,
                       help="Continuum-subtract the narrowband masters after stacking (default: continuum.after_stack)")
        p.add_argument("--color", action=argparse.BooleanOptionalAction, default=None,
                       help="Make AutoIntegrate colour image(s) after stacking (default: color_image.after_stack)")
        p.add_argument("--export", action=argparse.BooleanOptionalAction, default=None,
                       help="Write the client zip (default: only for client_export.client_targets)")
        add_export_args(p)

    run = add("run", "calibrate -> measure -> reference -> register -> triage (and on, with --triage local)")
    run.add_argument("--skip-transfer", action="store_true")
    run.add_argument("--skip-masters", action="store_true")
    run.add_argument("--skip-calibrate", action="store_true",
                     help="Use the lights calibrated already (new, uncalibrated lights are left out)")
    run.add_argument("--no-dark-ok", action="store_true", help=NO_DARK_HELP)
    run.add_argument("--skip-register", action="store_true",
                     help="Skip reference + registration: triage the registered frames already on disk")
    run.add_argument("--triage-scope", choices=("pending", "all"), default="pending",
                     help="pending: frames not triaged yet; all: every registered frame still on disk")
    run.add_argument("--skip-measure", action="store_true", help="Don't measure frame metrics")
    run.add_argument("--triage", choices=TRIAGE_MODES, default=None,
                     help="local: review in a window on this PC, then carry on; web: review in "
                          "your own browser (dashboard link), then carry on; send: to reviewers; "
                          "build: make the page only; auto: the suggested cuts, no review, then carry on "
                          "without the client export (default: auto for client targets, auto_triage."
                          "client_targets; else remote_triage.mode)")
    run.add_argument("--no-deliver", action="store_true", help="Same as --triage build")
    run.add_argument("--full-auto", action="store_true",
                     help="Queued by the daily transfer when \"Full automatique\" is on in the dashboard: triage "
                          "auto, then on to the client zip and the prepared delivery; stops for a review when "
                          "something looks wrong (skystack/full_auto.py)")
    add_reference_args(run)
    add_after_triage_args(run)

    fin = add("finish", "Apply triage decisions, stack, then [postprocess] and [export]")
    fin.add_argument("decisions", nargs="+", type=Path, help="Decisions JSON file(s) from reviewers")
    fin.add_argument("--manifest", type=Path, help="Triage manifest (default: the last package sent)")
    add_after_triage_args(fin)

    add("transfer", "Copy new files from Dropbox to local storage", target=False, sessions=False)
    add("daily", "Transfer, stack new calibration frames, and calibrate the targets that got new lights "
                 "(what the daily schedule runs)", target=False, sessions=False)
    cz = add("clean-zips", "Remove client zips (and their thumbnails) older than client_export.cleanup."
                           "max_age_days (10), to the Recycle Bin, and export logs past log_max_age_days (180)", target=False, sessions=False)
    cz.add_argument("--days", type=float, help="Older than this many days instead")
    cz.add_argument("--dry-run", action="store_true", help="Only list them")
    cz.add_argument("--permanent", action="store_true", default=None,
                    help="Delete instead of the Recycle Bin (default: client_export.cleanup.permanent)")
    cz.add_argument("--yes", action="store_true", help="Don't ask for confirmation")
    mig = add("migrate-layout", "Move the older folders (LIGHT/, CALIBRATED/, REGISTERED/, FLAT/, ...) to "
              "Calibration/, Data/<target>/, Client Data/<target>/ (dry run unless --apply)",
              target=False, sessions=False)
    mig.add_argument("--apply", action="store_true", help="Move the folders (default: only show what would move)")
    mig.add_argument("--undo", action="store_true", help="Move everything back, from the move log")
    cw = add("clean-work", "Delete the target's WORK/ folder (registered frames, LN/drizzle data) once it's "
             "done; decisions and stack logs stay in LOGS/, kept frames are registered again when stacked",
             sessions=False)
    cw.add_argument("--dry-run", action="store_true", help="Only report what would be deleted")
    cw.add_argument("--force", action="store_true", help="Even with frames waiting for triage or not stacked yet")
    mv = add("move-target", "Make a target a client's (under Client Data/) or SkyShare's own (under Data/)",
             sessions=False)
    side = mv.add_mutually_exclusive_group(required=True)
    side.add_argument("--client", action="store_true", help="Move it under Client Data/")
    side.add_argument("--own", action="store_true", help="Move it under Data/")
    rn = add("rename-target", "Rename the target: its folder, and everything that records its name or paths; "
             "lights N.I.N.A. still sends under the old name go to it", sessions=False)
    rn.add_argument("--to", required=True, dest="new_name", help="The new name")
    add("restore-frames", "Register the kept frames WORK/ cleanup removed again (stacking does this by itself)",
        sessions=False)
    sp = add("split-target", "Move some of the target's frames (e.g. a different framing) to a target of their "
             "own; logged in <data_root>/regroup_log.json, undo with undo-regroup", sessions=False)
    sp.add_argument("--into", required=True, help="The new (or an existing) target's name")
    pick = sp.add_mutually_exclusive_group(required=True)
    pick.add_argument("--framing", type=int, help="Framing number, as list-framings shows them")
    pick.add_argument("--session", action="append", dest="split_sessions", metavar="FOLDER",
                      help="Session folder under LIGHT/ (repeatable)")
    pick.add_argument("--frames-file", type=Path, help="JSON list of the raw light paths to move")
    side = sp.add_mutually_exclusive_group()
    side.add_argument("--client", action="store_true", default=None, help="Make the new target a client's")
    side.add_argument("--own", dest="client", action="store_false", help="Make the new target SkyShare's own")
    sp.add_argument("--note", default="", help="Why, for the log")
    add("list-framings", "The target's frames grouped by framing (pointing and angle)", sessions=False)
    cb = add("combine-targets", "Join every frame of the target to another target; logged, undo with undo-regroup",
             sessions=False)
    cb.add_argument("--into", required=True, help="The target to join the frames to")
    cb.add_argument("--mode", choices=("move", "copy"),
                    help="copy keeps the source as it is (default for a client's target); move (default otherwise)")
    cb.add_argument("--note", default="", help="Why, for the log")
    un = add("undo-regroup", "Undo a split or combine from <data_root>/regroup_log.json", sessions=False)
    un.add_argument("--op", required=True, help="Operation id (see list-regroups)")
    add("list-regroups", "Splits and combines on record (the target's)", sessions=False)
    add("masters", "Build master flats/darks", target=False, sessions=False)
    sf = add("remove-small-flats", "Remove raw flat batches (night, filter, exposure, gain, offset, rotation) with "
             "fewer than flat_min_frames (5) flats: never stacked, they only take space and fail the masters stage",
             target=False, sessions=False)
    sf.add_argument("--dry-run", action="store_true", help="Only list them")
    sf.add_argument("--permanent", action="store_true", help="Delete instead of the Recycle Bin")
    sf.add_argument("--yes", action="store_true", help="Don't ask for confirmation")
    cal = add("calibrate", "Calibrate the target's lights")
    cal.add_argument("--force", action="store_true",
                     help="Recalibrate lights already calibrated (rewrites them under their existing names)")
    cal.add_argument("--no-dark-ok", action="store_true", help=NO_DARK_HELP)
    mea = add("measure", "Measure FWHM, eccentricity, stars, PSF signal weight, ... (SubframeSelector)")
    mea.add_argument("--force", action="store_true", help="Re-measure frames already measured")
    add_reference_args(add("reference", "Plate solve and build the registration reference"))
    reg = add("register", "Register calibrated lights to the reference")
    reg.add_argument("--force", action="store_true",
                     help="Re-register every frame, also ones already registered or triaged "
                          "(kept/rejected copies are replaced in place)")
    tri = add("triage", "Triage the registered frames: send the page to reviewers, or --local to review here")
    tri.add_argument("--local", action="store_true",
                     help="Open the triage tool here; Finish review applies the decisions and carries on")
    tri.add_argument("--web", action="store_true",
                     help="Make the triage tool available in your own browser (link in the dashboard); "
                          "Finish review there queues the rest")
    tri.add_argument("--auto", action="store_true",
                     help="No review: apply the suggested cuts per filter/exposure, then carry on (no client export)")
    tri.add_argument("--no-continue", action="store_true",
                     help="With --local: only apply the decisions, don't stack afterwards")
    tri.add_argument("--no-deliver", action="store_true", help="Build the page but don't send it")
    tri.add_argument("--preload", type=Path, metavar="DECISIONS",
                     help="Start the page from these decisions (an earlier review, a collaborator's)")
    tri.add_argument("--all", action="store_true",
                     help="Every registered frame, including ones already kept/rejected (to redo a triage); "
                          "default: only frames waiting for triage")
    add_after_triage_args(tri)
    app = add("apply-triage", "Move frames according to returned decisions", sessions=False)
    app.add_argument("decisions", nargs="+", type=Path)
    app.add_argument("--manifest", type=Path)
    app.add_argument("--dry-run", action="store_true")
    stk = add("stack", "Integrate the kept frames (weighting, local normalization, drizzle)", sessions=False)
    add_stack_args(stk)
    add_acp_arg(stk)
    post = add("postprocess", "Apply post-processing presets (e.g. BlurXTerminator) to the masters",
               sessions=False)
    post.add_argument("--step", action="append", dest="steps", metavar="PRESET",
                      help="Preset name, in order (repeatable; default: postprocess.default_steps)")
    post.add_argument("--master", action="append", dest="masters", metavar="FILE",
                      help="masterLight file name in master/ (repeatable; default: all)")
    color = add("color", "Colour image(s) (JPEG) from the masters with AutoIntegrate: SHO, HOO, RGB, HaRGB, ...",
                sessions=False)
    add_color_args(color)
    color.add_argument("--continuum", action=argparse.BooleanOptionalAction, default=None,
                       help="Use continuum-subtracted narrowband for HaRGB & co, making it first if needed "
                            "(default: color_image.use_continuum)")
    cont = add("continuum", "Continuum-subtract the narrowband masters (NightPhotons PhotometricContinuumSubtraction)",
               sessions=False)
    add_color_args(cont, combos=False)
    cont.add_argument("--channel", action="append", dest="channels", metavar="CH",
                      help="Only this narrowband channel (H, O or S; repeatable)")
    color.add_argument("--rc-astro", action=argparse.BooleanOptionalAction, default=None,
                       help="Use BlurXTerminator/NoiseXTerminator (default: color_image.use_rc_astro)")
    color.add_argument("--split-stars", action=argparse.BooleanOptionalAction, default=None,
                       help="Process stars separately with StarXTerminator (default: color_image.split_stars)")
    acp = add("acp-export", "Push the masters to the Astro Coverage Planner folder (acp_export.dir): cropped, "
                            "plate solved, header-only in effect (blank pixels)", sessions=False)
    acp.add_argument("--filter", action="append", dest="filters", metavar="F",
                     help="Only this filter (repeatable; default: every filter)")
    acprm = add("acp-remove", "Remove the target's files from the Astro Coverage Planner folder", sessions=False)
    acprm.add_argument("--file", action="append", dest="files", metavar="NAME",
                       help="Only this file (repeatable; default: all of the target's)")
    add("install-autointegrate", "Download and patch AutoIntegrate into third_party/ (for 'color')",
        target=False, sessions=False)
    exp = add("export", "Write the client zip")
    add_export_args(exp)
    exp.add_argument("--dataset", metavar="ID", default=None,
                     help="Export an earlier (superseded) set of masters instead of the current one; "
                          "ids from 'run_routine.py datasets -t <target>'")
    exp.add_argument("--code", help="The SkyShare session's code, for night_summary.json next to the zip "
                                    "(default: the one in the target's name)")
    exp.add_argument("--like", metavar="LOG", default=None,
                     help="Make an earlier export again, with the settings in its export log (ids from "
                          "'run_routine.py export-logs'); its target and options replace the ones given")
    elog = add("export-logs", "List the export logs (what each client zip held), newest first", sessions=False)
    elog.add_argument("--all", action="store_true", help="Every target (default: -t's)")
    add("datasets", "List the target's earlier (superseded) sets of masters, for 'export --dataset'",
        sessions=False)
    rm = add("remove-stacks", "Remove earlier (superseded) stacks: the masters each re-stack set aside in "
                              "master/superseded/ (logged in LOGS/removed_stacks.json)", sessions=False)
    rm.add_argument("--keep", type=int, default=None, metavar="N", help="Keep the newest N (default 0: remove all)")
    rm.add_argument("--dataset", action="append", metavar="ID", help="Only these (ids from 'datasets'); repeatable")
    rm.add_argument("--permanent", action="store_true", help="Delete instead of moving to the Recycle Bin")
    rm.add_argument("--yes", action="store_true", help="Don't ask for confirmation")
    addp = add("add-processed", "Add the post-processed masters to the existing client zip", sessions=False)
    addp.add_argument("--zip", type=Path, help="Client zip to update (default: the target's last export)")
    dts = add("deliver-to-site", "Send the target's client zip and the night's summary to the SkyShare site "
              "(site_delivery.base_url; key in the OPS_KEY_SKYSTACK environment variable)", target=False, sessions=False)
    # no default target, unlike the other commands: this one shows files to a client
    dts.add_argument("target", help='Target folder name, e.g. "M 31 [1a2b3c4d] for First Last"')
    dts.add_argument("--code", help="Session code (default: the one in the target's name)")
    dts.add_argument("--zip", type=Path, help="Client zip to send (default: the target's last export)")
    dts.add_argument("--notes", help="A note for the client, with the summary")
    dts.add_argument("--replace", action="store_true", help="Replace what the client already received")
    dts.add_argument("--prepare", action="store_true",
                     help="Send everything but show nothing to the client: the delivery waits to be validated on the site")
    dts.add_argument("--continue-open", action="store_true",
                     help="Use a delivery left open on the site that this machine has no record of "
                          "(check in the site's admin that it holds no file)")
    dts.add_argument("--dry-run", action="store_true", help="Only show what would be sent (no network)")
    dts.add_argument("--yes", action="store_true", help="Don't ask for confirmation")
    share = add("share-masters", "Copy the XISF masters to personal_share_dir/<target> (e.g. Dropbox TO PROCESS)",
                sessions=False)
    add_export_args(share)
    redo = add("redo", "From scratch: recalibrate every light, re-measure, rebuild the reference, "
                       "re-register and start a new triage (refuses if any light lacks its master)",
               sessions=False)
    redo.add_argument("--triage", choices=TRIAGE_MODES, default=None,
                      help="How to triage afterwards (default: auto for client targets, else remote_triage.mode)")
    redo.add_argument("--yes", action="store_true", help="Don't ask for confirmation")
    add_far_frames_arg(redo)
    add_after_triage_args(redo)
    add("status", "Show what each stage last did for the target", sessions=False)
    return parser


def regroup_command(args, target):
    """split-target, list-framings, combine-targets, undo-regroup, list-regroups (skystack/regroup.py)."""
    from skystack import jobs
    from skystack import regroup as R

    by = os.environ.get(jobs.REQUESTED_BY_ENV, "") or "command line"
    cmd = args.command
    if cmd == "list-framings":
        for g in R.framings(R.frames_of(config, target)):
            where = ("no position in the header" if g["index"] is None else
                     f"PA {g['pa']:.0f} deg, {g['offset']:.2f} deg from framing 1, {g['overlap']:.0%} overlap")
            print(f"Framing {g['index'] or '?'}: {len(g['frames'])} frames ({where}); "
                  f"filters {g['filters']}; sessions {', '.join(g['nights'])}")
    elif cmd == "split-target":
        frames = R.frames_of(config, target)
        if args.framing is not None:
            groups = {g["index"]: g for g in R.framings(frames)}
            if args.framing not in groups:
                raise SystemExit(f"No framing {args.framing} (see list-framings)")
            chosen = groups[args.framing]["frames"]
        elif args.split_sessions:
            chosen = [f for f in frames if f.session in set(args.split_sessions)]
        else:
            listed = json.loads(Path(args.frames_file).read_text(encoding="utf-8"))
            wanted = {os.path.normcase(str(p)) for p in listed}
            chosen = [f for f in frames if os.path.normcase(str(f.raw)) in wanted]
            if len(chosen) != len(wanted):
                logger.warning("%d of the listed frames aren't in %s any more", len(wanted) - len(chosen), target)
        op = R.split(config, target, args.into, chosen, by=by, note=args.note, client=args.client)
        logger.info("Split %d frame(s) off %s into %s (operation %s). Stack both again.",
                    len(op["frames"]), target, args.into, op["id"])
    elif cmd == "combine-targets":
        op = R.combine(config, target, args.into, mode=args.mode, by=by, note=args.note)
        logger.info("%s %d frame(s) of %s to %s (operation %s). Register and stack %s again.",
                    "Copied" if op["mode"] == "copy" else "Moved", len(op["frames"]), target, args.into,
                    op["id"], args.into)
    elif cmd == "undo-regroup":
        op = R.undo(config, args.op, by=by)
        logger.info("Undid %s (%s of %s -> %s): %s", op["id"], op["kind"], op["source"], op["dest"], op["undone"])
    elif cmd == "list-regroups":
        for op in R.operations(config, target):
            state = f"undone {op['undone']['when']}" if op.get("undone") else op.get("state")
            print(f"{op['id']}: {op['kind']} {op['mode']} {len(op['frames'])} frame(s) {op['source']} -> "
                  f"{op['dest']} [{state}] {op.get('note') or ''}")


def require_target(args):
    if not getattr(args, "target", None):
        raise SystemExit("No target given: pass -t/--target or set target_name in config.yaml")
    return args.target


def _after_triage_plan(args, target):
    """(postprocess?, export?) once decisions are applied and frames stacked."""
    do_post = args.postprocess if args.postprocess is not None else P.is_postprocess_after_stack(config)
    do_export = args.export if args.export is not None else P.is_export_after_stack(config, target)
    return do_post, do_export


def _after_stack_color(args, auto=False):
    """(continuum?, colour?) after stacking and post-processing; an auto triage makes the
    colour image(s) by default (auto_triage.color)."""
    def default(section):
        return bool((config.get(section, {}) or {}).get("after_stack", False))
    cont = args.continuum if args.continuum is not None else default("continuum")
    if args.color is not None:
        color = args.color
    else:
        from skystack import auto_triage
        color = default("color_image") or (auto and auto_triage.settings(config)["color"])
    return cont, color


def _acp_after_stack(args) -> bool:
    from skystack import acp_export
    opts = acp_export.settings(config)
    want = getattr(args, "acp", None)
    return bool(opts["dir"]) and (want if want is not None else bool(opts["after_stack"]))


def push_to_acp(args, target):
    """After a stack: every master to the Astro Coverage Planner folder (acp_export.after_stack,
    on by default). Never fails the run."""
    if not _acp_after_stack(args):
        return
    from skystack import acp_export
    try:
        info = acp_export.stage_acp_export(config, target)
        logger.info("ACP: pushed %d master(s) to %s", len(info["written"]), info["dir"])
    except Exception as e:
        logger.error("ACP coverage images failed: %s", e)


def _next_steps_text(args, target, auto=False):
    do_post, do_export = _after_triage_plan(args, target)
    do_export = do_export and not auto
    steps = ["stacking"]
    if do_post:
        steps.append("post-processing (" + ", ".join(args.steps or P.postprocess_default_steps(config)) + ")")
    do_cont, do_color = _after_stack_color(args, auto)
    if do_cont:
        steps.append("continuum subtraction")
    if do_color:
        steps.append("colour image" + (f" ({', '.join(args.combos)})" if args.combos else ""))
    if _acp_after_stack(args):
        steps.append("ACP coverage images")
    if do_export:
        steps.append("client export")
    return " → ".join(steps)


def stack_opts(args):
    overrides = {}
    for item in args.rejection_param or []:
        name, _, value = item.partition("=")
        try:
            overrides[name.strip()] = float(value)
        except ValueError:
            raise SystemExit(f"--rejection-param {item!r}: expected NAME=NUMBER")
    return P.stack_options(config, args.weighting, args.local_normalization, args.drizzle,
                           args.drizzle_scale, args.drizzle_shrink, args.drizzle_kernel,
                           rejection=args.rejection, rejection_overrides=overrides,
                           trail_masking=args.trail_masking, trail_image=args.trail_image)


DECISION_EXIT = 3   # jobs.py shows this as "decision needed", not a failure


def reference_stage(args, target, sessions, reference_frame=None, canvas=None, rebuild=False):
    """stage_reference, handling a too-large canvas: in a terminal, ask; in a job, stop
    with DECISION_EXIT (the dashboard shows the previews and the choice)."""
    try:
        return P.stage_reference(config, target, sessions, reference_frame, canvas, rebuild,
                                 far_frames=getattr(args, "far_frames", None),
                                 max_rotation=getattr(args, "max_rotation", None))
    except P.CanvasDecisionNeeded as e:
        if not sys.stdin.isatty():
            logger.warning("Registration stopped for a decision: %s", e)
            raise SystemExit(DECISION_EXIT)
        print(f"\n{e}\n")
        answer = input(f"Leave out the {len(e.check['frames'])} far frames? [y/N] ").strip().lower()
        return P.stage_reference(config, target, sessions, reference_frame, canvas, rebuild,
                                 far_frames="reject" if answer.startswith("y") else "keep",
                                 max_rotation=getattr(args, "max_rotation", None))


def finish_after_triage(args, target, decisions, manifest=None, sessions=None, auto=False):
    """apply decisions -> stack -> [postprocess] -> [continuum, colour] -> [ACP] -> [export].
    auto (an auto triage): rejected frames are never deleted, and no client export -- that
    waits for a look at the result. A manual triage after an auto one replaces its
    results: the auto stack's masters and what was made from them are removed."""
    from skystack import auto_triage, datasets

    paths = P.TargetPaths.from_config(config, target)
    P.stage_apply_triage(config, target, decisions, manifest, delete=False if auto else None)
    replacing = not auto and bool(P.load_state(paths).get("auto_results"))
    before = {d["id"] for d in datasets.superseded_datasets(paths)} if replacing else set()
    stale = auto_triage.downstream_files(paths) if replacing else []
    P.stage_stack(config, target, options=stack_opts(args))
    if replacing:
        new_ids = [d["id"] for d in datasets.superseded_datasets(paths) if d["id"] not in before]
        auto_triage.drop_auto_results(config, paths, new_ids, stale)
    elif auto:
        state = P.load_state(paths)
        state["auto_results"] = {"session_id": (state.get("triage") or {}).get("session_id"),
                                 "decisions": str(decisions[0]), "stacked": datetime.now().isoformat(timespec="seconds")}
        P.save_state(paths, state)
    do_post, do_export = _after_triage_plan(args, target)
    if auto and do_export:
        logger.info("Auto triage: no client export -- check the result, then export from the dashboard")
        do_export = False
    if do_post:
        P.stage_postprocess(config, target, args.steps)
    do_cont, do_color = _after_stack_color(args, auto)
    if do_cont or do_color:   # optional extras: a failure here doesn't stop the export
        from skystack import color, continuum
        try:
            if do_cont and continuum.available(P.TargetPaths.from_config(config, target), config):
                continuum.stage_continuum(config, target, star_removal=args.star_removal)
            elif do_cont:
                logger.info("Continuum subtraction: no narrowband master with its broadband channels")
            if do_color:
                color.stage_color(config, target, combos=args.combos, star_removal=args.star_removal,
                                  autocrop=args.autocrop, gradient=args.gradient, keep_xisf=args.keep_xisf)
        except Exception as e:
            logger.error("Continuum/colour step failed: %s", e)
    push_to_acp(args, target)   # optional extra: a failure here doesn't stop the export
    if do_export:
        out = P.stage_export(config, target, args.raw_lights, args.with_calibration, sessions, args.processed,
                             args.calibrated_lights, args.color_images, args.preview, only_solved=args.only_solved,
                             include_calibration_frames=args.calibration_frames,
                             include_rejected=args.rejected, separate_rejected=args.separate_rejected)
        logger.info("Client export: %s", out)


def _confirm_size(args, config, target, sessions, share: bool) -> None:
    """Ask before an export/copy over client_export.warn_size_gb, when run in a terminal.
    Run from the dashboard (a job, no terminal) it's only logged: the dashboard asked."""
    limit = P.warn_size_bytes(config)
    if limit == float("inf"):
        return
    info = P.export_size(config, target, args.raw_lights, args.with_calibration, sessions, args.processed,
                         args.calibrated_lights, args.color_images, args.only_solved,
                         getattr(args, "dataset", None), args.calibration_frames, share=share,
                         include_rejected=args.rejected, separate_rejected=args.separate_rejected)
    if info["bytes"] <= limit:
        return
    what = "copy" if share else "export"
    logger.warning("Large %s: %s", what, P.size_text(info))
    if args.yes_large or not sys.stdin.isatty():
        return
    if input(f"This {what} is {info['bytes'] / 1e9:.1f} GB. Go ahead? [y/N] ").strip().lower() != "y":
        raise SystemExit("Not confirmed; nothing exported.")


def _then_argv(args, target, sessions, carry_on=True):
    """The job to queue once a web review is finished (its decisions file is appended)."""
    from skystack import jobs

    if not carry_on:
        return ["apply-triage", "-t", target]
    opts = stack_opts(args)
    argv = jobs.pipeline_argv("finish", target, sessions or (), decisions=["<decisions>"],
                              postprocess=args.postprocess, steps=args.steps or (), export=args.export,
                              continuum=args.continuum, acp=args.acp, color=args.color, combos=args.combos or (),
                              star_removal=args.star_removal, autocrop=args.autocrop, gradient=args.gradient,
                              raw_lights=args.raw_lights, with_calibration=args.with_calibration,
                              calibration_frames=args.calibration_frames, rejected=args.rejected,
                              separate_rejected=args.separate_rejected,
                              calibrated_lights=args.calibrated_lights, color_images=args.color_images,
                              preview=args.preview, only_solved=args.only_solved,
                              processed=args.processed, weighting=opts["weighting"],
                              local_normalization=opts["local_normalization"], drizzle=opts["drizzle"],
                              drizzle_scale=opts["drizzle_scale"], drizzle_shrink=opts["drizzle_shrink"],
                              drizzle_kernel=opts["drizzle_kernel"], rejection=opts["rejection"],
                              rejection_params=opts["rejection_overrides"], trail_masking=opts["trail_masking"],
                              trail_image=opts["trail_image"])
    return argv[:-1]


def triage_on_web(args, target, sessions, carry_on=True, scope="pending", preload=None):
    next_steps = _next_steps_text(args, target) if carry_on else "applying the decisions"
    from skystack.jobs import REQUESTED_BY_ENV
    from skystack.triage_server import session_path

    entry = P.stage_triage_web(config, target, sessions, then_argv=_then_argv(args, target, sessions, carry_on),
                               next_steps=next_steps, scope=scope, preload=preload,
                               requested_by=os.environ.get(REQUESTED_BY_ENV))
    logger.info("Open the triage tool from the dashboard (Triage tab), or at %s on the dashboard's address.",
                session_path(entry))


def triage_auto(args, target, sessions, carry_on=True, scope="pending"):
    """The suggested cuts, no review; then on to the colour image(s), without the client export."""
    decisions = P.stage_triage_auto(config, target, sessions, scope=scope)
    if carry_on:
        logger.info("Auto triage done; next: %s", _next_steps_text(args, target, auto=True))
        finish_after_triage(args, target, [decisions], sessions=sessions, auto=True)
    else:
        P.stage_apply_triage(config, target, [decisions], delete=False)


def triage_here(args, target, sessions, carry_on=True, scope="pending", preload=None):
    next_steps = _next_steps_text(args, target) if carry_on else "applying the decisions"
    decisions = P.stage_triage_local(config, target, sessions, next_steps=next_steps, scope=scope,
                                     preload=preload)
    if carry_on:
        finish_after_triage(args, target, [decisions], sessions=sessions)
    else:
        P.stage_apply_triage(config, target, [decisions])


def send_triage(target, sessions, deliver, scope="pending", preload=None):
    info = P.stage_triage_send(config, target, sessions, deliver=deliver, scope=scope, preload=preload)
    logger.info("Triage package ready: %s", info["package"])
    logger.info('When decisions come back: python run_routine.py finish -t "%s" <decisions.json>', target)


def main():
    args = build_parser().parse_args()
    cmd = args.command
    sessions = getattr(args, "sessions", None)

    if cmd is None:
        P.stage_transfer(config)
        P.stage_masters(config)
        return
    if cmd == "transfer":
        return P.stage_transfer(config)
    if cmd == "daily":
        from skystack import schedule
        r = schedule.run_daily(config, job_id=os.environ.get("SKYSTACK_JOB_ID"))
        for t in r["targets"]:
            logger.info("%s: %d new, %d calibrated, %s", t["target"], t["new_lights"], t["calibrated"], t["status"])
        return None
    if cmd == "clean-zips":
        from skystack import zip_cleanup
        found = zip_cleanup.old_zips(config, args.days)
        days = zip_cleanup.settings(config)["max_age_days"] if args.days is None else args.days
        if not found:
            print(f"No client zips older than {days:g} days.")
            return None
        for z in found:
            print(f"  {z['age_days']:5.0f} days  {z['bytes'] / 1e9:6.2f} GB  {z['zip']}")
        print(f"{len(found)} zip(s), {sum(z['bytes'] for z in found) / 1e9:.1f} GB")
        if args.dry_run:
            return None
        if not args.yes and sys.stdin.isatty() and input("Remove them? [y/N] ").strip().lower() != "y":
            raise SystemExit("Not confirmed; nothing removed.")
        r = zip_cleanup.remove(config, args.days, permanent=args.permanent,
                               by=os.environ.get("SKYSTACK_REQUESTED_BY"))
        print(f"Removed {len(r['removed'])} zip(s) ({r['how']})" + (f"; {len(r['failed'])} file(s) couldn't be"
                                                                   " removed" if r["failed"] else ""))
        return None
    if cmd == "masters":
        return P.stage_masters(config)
    if cmd == "remove-small-flats":
        from skystack import small_flats
        found = small_flats.check(config)
        if not found:
            print(f"No flat batches under {small_flats.min_frames(config)} frames.")
            return None
        for b in found:
            print(f"  {b['night']}  {b['filter']} {b['exptime']}s gain {b['gain']} offset {b['offset']} "
                  f"rot {b['rotation']}: {len(b['files'])} flat(s) in {', '.join(b['folders'])}")
        print(f"{len(found)} batch(es), {sum(len(b['files']) for b in found)} flats, "
              f"{sum(b['bytes'] for b in found) / 1e6:.0f} MB")
        if args.dry_run:
            return None
        if not args.yes and sys.stdin.isatty() and input("Remove them? [y/N] ").strip().lower() != "y":
            raise SystemExit("Not confirmed; nothing removed.")
        r = small_flats.remove(config, by=os.environ.get("SKYSTACK_REQUESTED_BY"), permanent=args.permanent)
        print(f"Removed {len(r['removed'])} flat(s) ({r['how']})"
              + (f"; {len(r['failed'])} couldn't be removed" if r["failed"] else ""))
        return None
    if cmd == "migrate-layout":
        from skystack import migrate_layout as M
        config_path = Path(__file__).parent / "config.yaml"
        if args.undo:
            info = M.undo(config, config_path)
            logger.info("Moved %d back (%d errors); data_root removed from config.yaml -- restart the server",
                        info["moved_back"], len(info["errors"]))
            return
        if not args.apply:
            print(M.describe(M.dry_run(config)))
            print("\nNothing moved. Run with --apply to move (undo any time with --undo).")
            return
        log = M.apply(config, config_path)
        logger.info("Done: %d moved, %d errors; data_root set in config.yaml -- restart the server "
                    "(move log: %s)", len(log["moves"]), len(log["errors"]), Path(log["root"]) / M.MOVE_LOG)
        for e in log["errors"]:
            logger.error("Not moved: %s (%s)", e["src"], e["error"])
        return
    if cmd == "install-autointegrate":
        from skystack import color
        return logger.info("AutoIntegrate ready: %s", color.install(config))

    target = require_target(args)

    if cmd == "run" and args.full_auto:
        from skystack import full_auto
        return full_auto.run(config, target, args, sessions)
    if cmd == "run":
        mode = "build" if args.no_deliver else (args.triage or P.default_triage_mode(config, target))
        if not args.skip_transfer:
            P.stage_transfer(config)
        if not args.skip_masters:
            P.stage_masters(config)
        if not args.skip_calibrate:
            P.stage_calibrate(config, target, sessions, no_dark=args.no_dark_ok)
        if not args.skip_measure:
            P.stage_measure(config, target, sessions)
        if not args.skip_register:
            reference_stage(args, target, sessions, args.reference_frame, args.canvas, args.rebuild_reference)
            P.stage_register(config, target, sessions)
        scope = args.triage_scope
        if mode == "auto":
            triage_auto(args, target, sessions, scope=scope)
        elif mode == "local":
            triage_here(args, target, sessions, scope=scope)
        elif mode == "web":
            triage_on_web(args, target, sessions, scope=scope)
        else:
            send_triage(target, sessions, deliver=mode == "send", scope=scope)
    elif cmd == "finish":
        finish_after_triage(args, target, args.decisions, args.manifest, sessions)
    elif cmd == "calibrate":
        P.stage_calibrate(config, target, sessions, force=args.force, no_dark=args.no_dark_ok)
    elif cmd == "measure":
        info = P.stage_measure(config, target, sessions, force=args.force)
        logger.info("Measured %d frames (%d failed)", info["measured"], len(info["failed"]))
    elif cmd == "reference":
        logger.info("Reference: %s", reference_stage(args, target, sessions, args.reference_frame, args.canvas,
                                                       args.rebuild_reference))
    elif cmd == "register":
        P.stage_register(config, target, sessions, force=args.force)
    elif cmd == "triage":
        scope = "all" if args.all else "pending"
        if args.auto:
            triage_auto(args, target, sessions, carry_on=not args.no_continue, scope=scope)
        elif args.local:
            triage_here(args, target, sessions, carry_on=not args.no_continue, scope=scope, preload=args.preload)
        elif args.web:
            triage_on_web(args, target, sessions, carry_on=not args.no_continue, scope=scope,
                          preload=args.preload)
        else:
            send_triage(target, sessions, deliver=not args.no_deliver, scope=scope, preload=args.preload)
    elif cmd == "apply-triage":
        summary = P.stage_apply_triage(config, target, args.decisions, args.manifest, dry_run=args.dry_run)
        print(json.dumps({k: v for k, v in summary.items() if k not in ("moved", "deleted")}, indent=2))
    elif cmd == "stack":
        P.stage_stack(config, target, options=stack_opts(args))
        push_to_acp(args, target)
    elif cmd == "postprocess":
        results = P.stage_postprocess(config, target, args.steps, args.masters)
        failed = [r for r in results if r.get("status") != "ok"]
        if failed:
            raise SystemExit(f"{len(failed)} of {len(results)} masters failed post-processing")
    elif cmd == "color":
        from skystack import color
        info = color.stage_color(config, target, combos=args.combos, rc_astro=args.rc_astro,
                                 split_stars=args.split_stars, use_continuum=args.continuum,
                                 star_removal=args.star_removal, autocrop=args.autocrop, gradient=args.gradient,
                                 keep_xisf=args.keep_xisf)
        for r in info["results"]:
            logger.info("Colour %s: %s", r["combination"], r.get("jpg") or r.get("error"))
    elif cmd == "acp-export":
        from skystack import acp_export
        info = acp_export.stage_acp_export(config, target, args.filters)
        logger.info("ACP: %d written to %s, %d failed", len(info["written"]), info["dir"], len(info["failed"]))
    elif cmd == "acp-remove":
        from skystack import acp_export
        logger.info("ACP: removed %s", acp_export.remove(config, target, args.files) or "nothing")
    elif cmd == "continuum":
        from skystack.continuum import stage_continuum
        stage_continuum(config, target, star_removal=args.star_removal, channels=args.channels)
    elif cmd == "deliver-to-site":
        from skystack import site_delivery
        try:
            for line in site_delivery.command(config, target, args.code, args.zip, args.notes, replace=args.replace,
                                              continue_open=args.continue_open, dry_run=args.dry_run,
                                              confirmed=args.yes, prepared=args.prepare):
                print(line)
        except site_delivery.DeliveryError as e:
            raise SystemExit(f"Not delivered: {e}")
    elif cmd == "add-processed":
        info = P.stage_add_processed(config, target, args.zip)
        logger.info("Added %d post-processed masters to %s", len(info["added"]), info["zip"])
    elif cmd == "export" and args.like:
        from skystack import export_log
        log = export_log.find(config, args.like)
        opts = export_log.recreate_options(config, log)
        note = opts.pop("note")
        logger.info("Making %s again (exported %s by %s)", Path(log["zip"]).name, log.get("exported"), log.get("by"))
        if note:
            logger.warning(note)
        out = P.stage_export(config, log["target"], code=args.code, **opts)
        logger.info("Client export: %s", out)
    elif cmd == "export-logs":
        from skystack import export_log
        for log in export_log.logs(config, None if args.all else target):
            state = (f"deleted {log['deleted'][:10]}" if log.get("deleted")
                     else f"replaced {log['replaced'][:10]}" if log.get("replaced") else "zip still there")
            c = log.get("counts") or {}
            print(f"{log['id']}" + chr(10) + f"    {log.get('target')}: exported {str(log.get('exported'))[:16]}, {state}, "
                  f"{c.get('files', len(log.get('files') or []))} files")
    elif cmd == "export":
        _confirm_size(args, config, target, sessions, share=False)
        out = P.stage_export(config, target, args.raw_lights, args.with_calibration, sessions, args.processed,
                             args.calibrated_lights, args.color_images, args.preview, only_solved=args.only_solved,
                             dataset=args.dataset, include_calibration_frames=args.calibration_frames,
                             include_rejected=args.rejected, separate_rejected=args.separate_rejected,
                             code=args.code)
        logger.info("Client export: %s", out)
    elif cmd == "datasets":
        from skystack import datasets
        found = datasets.superseded_datasets(P.TargetPaths.from_config(config, target))
        for d in found:
            print(f"{d['id']}  {datasets.label(d)}")
        if not found:
            print("No superseded datasets.")
    elif cmd == "remove-stacks":
        from skystack import datasets
        paths = P.TargetPaths.from_config(config, target)
        plan = datasets.removal_plan(paths, ids=args.dataset, keep=None if args.dataset else (args.keep or 0))
        if not plan["files"]:
            raise SystemExit("No earlier stacks to remove.")
        for d in plan["datasets"]:
            print(f"  {d['id']}  {datasets.label(d)}")
        print(f"{len(plan['files'])} files, {plan['bytes'] / 1e9:.1f} GB "
              + ("deleted permanently" if args.permanent else "to the Recycle Bin"))
        if not args.yes and input("Remove? [y/N] ").strip().lower() != "y":
            raise SystemExit("Not confirmed; nothing changed.")
        done = datasets.remove(paths, ids=args.dataset, keep=None if args.dataset else (args.keep or 0),
                               by=os.environ.get("SKYSTACK_REQUESTED_BY"), permanent=args.permanent)
        print(f"Removed {done['removed']} files.")
    elif cmd == "share-masters":
        from skystack.target_summary import share_masters
        _confirm_size(args, config, target, None, share=True)
        info = share_masters(config, target, include_processed=bool(args.processed),
                             include_raw_lights=args.raw_lights or "none",
                             include_calibrated_lights=args.calibrated_lights or "none",
                             include_calibration_masters=bool(args.with_calibration),
                             include_calibration_frames=bool(args.calibration_frames),
                             include_rejected=bool(args.rejected), separate_rejected=args.separate_rejected,
                             include_color=bool(args.color_images), only_solved=args.only_solved)
        logger.info("%d copied, %d already there -> %s", len(info["copied"]), len(info["skipped"]), info["dir"])
    elif cmd == "redo":
        report = P.redo_preflight(config, target)
        if not report["ok"]:
            for problem in report["blocking"]:
                logger.error("Redo blocked: %s", problem)
            raise SystemExit(2)
        logger.info("Redo %s: %d lights; removes %d files (%.1f GB) of registered/triaged frames, moves %d "
                    "masters aside", target, report["lights"], sum(report["remove"].values()),
                    report["remove_gb"], sum(report["move_aside"].values()))
        if not args.yes and input(f'Type the target name ("{target}") to go ahead: ').strip() != target:
            raise SystemExit("Not confirmed; nothing changed.")
        P.stage_calibrate(config, target, force=True)
        P.stage_measure(config, target, force=True)
        P.clear_registration(config, target)
        reference_stage(args, target, None, rebuild=True)
        P.stage_register(config, target)
        mode = args.triage or P.default_triage_mode(config, target)
        if mode == "auto":
            triage_auto(args, target, None)
        elif mode == "local":
            triage_here(args, target, None)
        elif mode == "web":
            triage_on_web(args, target, None)
        else:
            send_triage(target, None, deliver=mode == "send")
    elif cmd == "clean-work":
        from skystack import ledger
        info = ledger.clean_work(config, target, dry_run=args.dry_run, force=args.force)
        logger.info("%s WORK/ of %s: %d files, %.1f GB", "Would delete" if args.dry_run else "Deleted", target,
                    info["files"], info["size"] / 1e9)
    elif cmd == "move-target":
        from skystack import layout
        logger.info("%s is now in %s", target, layout.move_target(config, target, client=args.client))
    elif cmd == "rename-target":
        from skystack import rename_target
        done = rename_target.rename(config, target, args.new_name, by=os.environ.get("SKYSTACK_REQUESTED_BY"))
        logger.info("%s is now %s (%s); %d stored paths and %d names updated", done["old"], done["new"],
                    done["folder"], done["paths"], done["names"])
    elif cmd in ("split-target", "list-framings", "combine-targets", "undo-regroup", "list-regroups"):
        regroup_command(args, target)
    elif cmd == "restore-frames":
        from skystack import ledger
        info = ledger.restore_kept(config, P.TargetPaths.from_config(config, target))
        logger.info("Restored %d kept frames (%d unavailable)", info["restored"], len(info["unavailable"]))
    elif cmd == "status":
        print(json.dumps(P.load_state(P.TargetPaths.from_config(config, target)), indent=2))


if __name__ == "__main__":
    main()
