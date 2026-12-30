"""Streamlit dashboard: every target's processing status, and the pipeline
(run_routine.py) for a selected target, run as background jobs.

Run with:
    streamlit run skystack_ui.py        # just you, on this computer
    python skystack_server.py           # + collaborators over Tailscale, web triage, job queue

Reads/writes the same skystack.db that `python skystack_db.py` refreshes
from the command line.
"""
import json
import logging
import math
import time
from pathlib import Path

import pandas as pd
import streamlit as st

from astro_utils.config_loader import load_config
from skystack_db import SkyStackDatabase

REPO_ROOT = Path(__file__).parent
DB_PATH = REPO_ROOT / "skystack.db"

TARGET_COLUMNS = [
    "name", "total_lights", "nights", "calibrated_frames", "measured_frames", "registered_frames",
    "calibrated_blinked_frames", "true_yield_pct", "stacked_masters", "last_scanned",
]
COLUMN_LABELS = {
    "name": "Target",
    "last_session": "Last session",
    "total_lights": "Lights",
    "nights": "Nights",
    "calibrated_frames": "Calibrated",
    "measured_frames": "Measured",
    "registered_frames": "Registered",
    "calibrated_blinked_frames": "Kept after triage",
    "true_yield_pct": "Yield %",
    "stacked_masters": "Masters",
    "last_scanned": "Last scanned",
}
JOB_STATUS_LABEL = {"running": "RUNNING", "succeeded": "SUCCESS", "failed": "**FAIL**", "died": "**FAIL**",
                    "cancelled": "CANCELLED", "queued": "QUEUED", "awaiting_approval": "AWAITING APPROVAL",
                    "needs_decision": "DECISION NEEDED",
                    "rejected": "REJECTED"}

st.set_page_config(page_title="SkyStack", layout="wide")
# Target tabs: larger, boxed, the selected one filled, so they aren't missed at a glance; on a
# phone, less empty space at the top, a smaller title, and tabs that wrap instead of scrolling.
# Colours are translucent so they read on both the light and dark themes.
st.markdown("""<style>
div[data-testid="stTabs"] [role="tablist"] {
    gap: 6px; flex-wrap: wrap; border-bottom: 2px solid rgba(128, 128, 128, 0.45); margin-bottom: 0.75rem;
}
div[data-testid="stTab"] {
    padding: 0.55rem 1.3rem; border: 1px solid rgba(128, 128, 128, 0.45); border-bottom: none;
    border-radius: 6px 6px 0 0; background: rgba(128, 128, 128, 0.08);
}
div[data-testid="stTab"] p { font-size: 1.05rem; font-weight: 600; }
div[data-testid="stTab"]:hover { background: rgba(128, 128, 128, 0.18); }
div[data-testid="stTab"][aria-selected="true"] { background: rgba(255, 75, 75, 0.14); border-color: rgba(255, 75, 75, 0.7); }
.st-key-restart_watch { position: absolute; height: 0; overflow: hidden; }   /* script only: no gap above the title */
div[data-testid="stTabs"] .react-aria-SelectionIndicator { display: none; }   /* the filled tab shows it */
@media (max-width: 640px) {
    [data-testid="stMainBlockContainer"] { padding-top: 3.75rem; padding-left: 0.9rem; padding-right: 0.9rem; }
    [data-testid="stMainBlockContainer"] h1 { font-size: 1.9rem; padding-top: 0.25rem; }
    div[data-testid="stTab"] { padding: 0.4rem 0.75rem; }
    div[data-testid="stTab"] p { font-size: 0.95rem; }
}
</style>""", unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------



def load_targets_df() -> pd.DataFrame:
    with SkyStackDatabase(DB_PATH) as db:
        df = pd.read_sql_query("SELECT * FROM targets ORDER BY name ASC", db.conn)
        measured = pd.read_sql_query(
            "SELECT target AS name, COUNT(*) AS measured_frames FROM frame_metrics GROUP BY target", db.conn)
    df = df.merge(measured, on="name", how="left")
    df["measured_frames"] = df["measured_frames"].fillna(0).astype(int)
    for col in TARGET_COLUMNS:
        if col not in df.columns:
            df[col] = None
    return df


def rescan():
    with SkyStackDatabase(DB_PATH) as db:
        n = db.refresh_targets(config)
    st.cache_data.clear()   # target lists, latest sessions and the triage notice follow the new scan
    return n


@st.cache_data(ttl=30, show_spinner=False)
def _session_folders(light_dir: str) -> list:
    d = Path(light_dir)
    return sorted(p.name for p in d.iterdir() if p.is_dir()) if d.exists() else []


@st.cache_data(ttl=30, show_spinner=False)
def _calibrated_frame_names(config_items: tuple, target: str, sessions: tuple) -> list:
    from skystack import pipeline as P
    paths = P.TargetPaths.from_config(dict(config_items), target)
    try:
        return [f.name for f in P.calibrated_frames(paths, list(sessions) or None)]
    except FileNotFoundError:
        return []


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------

NO_DARK_HELP = ("Lights with a master flat but no matching master dark are calibrated with the flat "
                "only instead of being skipped. Every stack with them is flagged at the top of the "
                "target until it is restacked; Calibrate recalibrates them on its own once a "
                "matching master dark is in the library.")


def _launch(argv):
    """Start a job now if it may, otherwise queue it as a request.

    The owner's jobs start at once (or queue behind a running one); a
    collaborator's always go through the queue, which starts them inside the
    access window -- after the owner's approval unless they're auto_run."""
    from skystack import jobs

    visitor, access = VISITOR, ACCESS
    try:
        if visitor.role == "owner":
            job = jobs.submit_request(argv, requested_by=visitor.login)
        else:
            job = jobs.submit_request(argv, requested_by=visitor.login,
                                      needs_approval=access.needs_approval(visitor.login))
        started = jobs.start_next_queued(may_start=access.may_start)
    except Exception as e:
        st.error(f"**FAIL** {e}")
        return
    if not started or started["id"] != job["id"]:
        st.session_state["flash"] = (
            "Waiting for the owner's approval." if job["status"] == "awaiting_approval"
            else "Queued: it starts when the current job finishes." if jobs.running_job()
            else "Queued: it starts when remote access opens.")
    st.rerun()


def _export_size_opts(opts: dict) -> dict:
    """render_export_contents options (jobs.pipeline_argv names) -> P.export_size keywords."""
    return dict(include_raw_lights=opts.get("raw_lights"), include_calibration_masters=opts.get("with_calibration"),
                include_processed=opts.get("processed"), include_calibrated_lights=opts.get("calibrated_lights"),
                include_color=opts.get("color_images"), only_solved=opts.get("only_solved"),
                dataset=opts.get("dataset"), include_calibration_frames=opts.get("calibration_frames"),
                include_rejected=opts.get("rejected"), separate_rejected=opts.get("separate_rejected"))


def _launch_checked(key: str, argv, target: str, opts: dict, sessions=None, share: bool = False,
                    what: str = "export") -> None:
    """_launch, but an export/copy larger than client_export.warn_size_gb (10 GB) asks
    first (render_size_prompt shows the question on the next run)."""
    from skystack import pipeline as P

    limit = P.warn_size_bytes(config)
    if limit != float("inf"):
        try:
            with st.spinner("Working out how big it is..."):
                info = P.export_size(config, target, sessions=sessions or None, share=share,
                                     **_export_size_opts(opts))
        except Exception as e:   # can't tell: don't stand in the way
            logging.getLogger(__name__).warning("Couldn't work out the %s size: %s", what, e)
            info = None
        if info and info["bytes"] > limit:
            st.session_state[f"{key}_large"] = {"argv": list(argv) + ["--yes-large"], "what": what,
                                                "text": P.size_text(info), "gb": info["bytes"] / 1e9}
            st.rerun()
    _launch(argv)


def render_size_prompt(key: str) -> None:
    """The question _launch_checked left: go ahead with a large export, or not."""
    pending = st.session_state.get(f"{key}_large")
    if not pending:
        return
    from skystack import pipeline as P
    limit_gb = P.warn_size_bytes(config) / 1e9
    with st.container(border=True):
        st.warning(f"**This {pending['what']} is about {pending['gb']:.1f} GB** (over {limit_gb:g} GB): "
                   f"{pending['text']}. Sizes are before compression; FITS frames shrink only a little. "
                   "Check there's room for it, and in the client's Dropbox, before going ahead.")
        c1, c2 = st.columns(2)
        if c1.button("Go ahead", type="primary", key=f"{key}_large_go"):
            st.session_state.pop(f"{key}_large", None)
            _launch(pending["argv"])
        if c2.button("Cancel", key=f"{key}_large_cancel"):
            st.session_state.pop(f"{key}_large", None)
            st.rerun()


def _job_line(job) -> str:
    when = f" · started {job['started']}" if job.get("started") else f" · asked {job.get('submitted')}"
    if job.get("not_before") and not job.get("started"):
        when = f" · starts at {str(job['not_before'])[11:16]}"
    if job.get("scheduled"):
        when = " (daily, scheduled)" + when
    label = JOB_STATUS_LABEL.get(job["status"], job["status"].replace("_", " ").upper())
    return (f"{label} · **{job['stage']}**"
            + (" (PixInsight or the job process exited unexpectedly)" if job["status"] == "died" else "")
            + (f" (exit {job['returncode']})" if job.get("returncode") not in (None, 0) else "")
            + when
            + (f" · ended {job['ended']}" if job.get("ended") else "")
            + (f" · by {job['requested_by']}" if job.get("requested_by") else ""))


def render_job_panel(target_name: str, was_busy: bool):
    """Latest jobs for this target, with a live log while one is running."""
    from skystack import jobs

    # A job was running when the page last fully rendered and now none is:
    # refresh the whole page once so stats, pipeline state and buttons catch up.
    if was_busy and jobs.running_job() is None:
        rescan()
        st.rerun(scope="app")

    target_jobs = jobs.list_jobs(target=target_name)[:5]
    if not target_jobs:
        st.caption("No jobs run for this target from the dashboard yet.")
        return

    latest = target_jobs[0]
    running = latest["status"] == "running"
    c1, c2 = st.columns([5, 1])
    c1.markdown(_job_line(latest))
    if running and _may_manage(latest) and c2.button("Cancel job", key=f"cancel_{latest['id']}"):
        try:
            jobs.cancel_job(latest["id"])
        except RuntimeError as e:
            st.warning(str(e))
        st.rerun(scope="app")
    with st.expander("Log", expanded=running):
        st.code("python run_routine.py " + " ".join(latest["argv"]), language="bash")
        st.code(jobs.read_log(latest, max_lines=60) or "(no output yet)", language="log")
    if len(target_jobs) > 1:
        with st.expander("Earlier jobs"):
            for j in target_jobs[1:]:
                st.markdown(_job_line(j) + f" · log: `{j['log']}`")


def _jobs_signature() -> tuple:
    """What the page shows about work in progress: the running and waiting jobs (with their
    status) and the open web reviews. When it changes, the page is out of date."""
    from skystack import jobs
    from skystack.triage_server import open_sessions

    active = tuple(sorted((j["id"], j["status"], j.get("stage"), j.get("target"))
                          for j in jobs.list_jobs() if j["status"] == "running" or j["status"] in jobs.WAITING_STATUSES))
    reviews = tuple(sorted(e["session_id"] for e in open_sessions()))
    return active, reviews


def render_job_watch(seen: tuple) -> None:
    """Polled in the background: refresh the page when a job is queued, starts or ends, or a
    web review is submitted elsewhere (the triage page, another tab, the daily schedule)."""
    try:
        now = _jobs_signature()
    except Exception:   # a job file being written: try again next tick
        return
    if now == seen:
        return
    before = {j[0] for j in seen[0]}
    new = [j for j in now[0] if j[0] not in before]
    closed = set(seen[1]) - set(now[1])
    if new:
        st.session_state["flash"] = "; ".join(
            f"{'Review submitted: ' if closed else ''}{j[2]}{f' for {j[3]}' if j[3] else ''} is "
            f"{JOB_STATUS_LABEL.get(j[1], j[1]).lower()}" for j in new)
    elif closed:
        st.session_state["flash"] = "A review was finished or closed."
    if any(j[1] == "running" for j in seen[0]) and not any(j[1] == "running" for j in now[0]):
        rescan()   # a job ended: stats and pipeline state catch up (as the job panel does)
    st.rerun(scope="app")


def render_transfer_panel(was_busy: bool):
    """Status of the latest Dropbox transfer job, polled while one runs."""
    from skystack import jobs

    if was_busy and jobs.running_job() is None:
        rescan()
        st.rerun(scope="app")

    latest = next((j for j in jobs.list_jobs() if j.get("stage") in ("transfer", "daily")), None)
    if latest is None:
        return
    st.caption(_job_line(latest).replace("**transfer**", "Last transfer")
               .replace("**daily**", "Last daily transfer + calibration"))
    with st.expander("Transfer log", expanded=latest["status"] == "running"):
        st.code(jobs.read_log(latest, max_lines=60) or "(no output yet)", language="log")


def render_masters_panel(was_busy: bool):
    """Status of the latest "Integrate calibration frames" job, polled while one runs."""
    from skystack import jobs

    if was_busy and jobs.running_job() is None:
        rescan()
        st.rerun(scope="app")

    latest = next((j for j in jobs.list_jobs() if j.get("stage") == "masters"), None)
    if latest is None:
        return
    st.caption(_job_line(latest).replace("**masters**", "Calibration frames"))
    with st.expander("Calibration frames log", expanded=latest["status"] == "running"):
        st.code(jobs.read_log(latest, max_lines=60) or "(no output yet)", language="log")


def _save_decision_uploads(uploads, triage_dir: Path, session_id: str | None) -> list:
    """Validate uploaded decisions JSON and save them next to the package."""
    from skystack.triage import DECISIONS_FORMAT

    saved, problems = [], []
    out_dir = triage_dir / "decisions"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for up in uploads:
        try:
            data = json.loads(up.getvalue().decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            problems.append(f"{up.name}: not a JSON file")
            continue
        if data.get("format") != DECISIONS_FORMAT:
            problems.append(f"{up.name}: not a SkyStack triage decisions file")
        elif session_id and data.get("session_id") != session_id:
            problems.append(f"{up.name}: belongs to package {data.get('session_id')}, "
                            f"not the latest one ({session_id})")
        else:
            dest = out_dir / f"{stamp}_{Path(up.name).name}"
            dest.write_bytes(up.getvalue())
            saved.append(dest)
    for p in problems:
        st.error(p)
    return [] if problems else saved


# ---------------------------------------------------------------------------
# Target tabs
# ---------------------------------------------------------------------------

def _stack_summary(opts: dict) -> str:
    """'psf signal weights, auto rejection, LN, no drizzle' for the stack options."""
    how = [opts.get("weighting", "psf_signal").replace("_", " ") + " weights"]
    how += [opts.get("rejection", "auto").replace("_", " ") + " rejection"]
    how += ["local normalization" if opts.get("local_normalization", True) else "no local normalization"]
    if "trail_masking" in opts:   # stacks from before trail masking don't say
        how += ["trails masked" if opts["trail_masking"] else "no trail masking"]
    how += [f"drizzle {opts['drizzle_scale']:g}x" if opts.get("drizzle") else "no drizzle"]
    return ", ".join(how)


def _after_summary(after: dict, presets: dict, auto: bool = False) -> str:
    """'stacking → BlurXTerminator → client export (auto)' for the options set in Run pipeline."""
    parts = [f"stacking ({_stack_summary(after)})"]
    if after["postprocess"]:
        parts.append(" → ".join(presets.get(s, {}).get("label", s) for s in after["steps"]))
    if after.get("continuum"):
        parts.append("continuum subtraction")
    if after.get("color"):
        parts.append("colour (" + (", ".join(after.get("combos") or []) or "auto") + ")")
    if after.get("acp"):
        parts.append("ACP coverage images")
    parts.append("no client export (check first)" if auto else
                 {None: "client export (auto)", True: "client export", False: "no export"}[after["export"]])
    return " → ".join(parts)


def render_stack_options(config: dict, prefix: str = "pl") -> dict:
    """Step 8's settings: weighting, rejection, local normalization, drizzle. Returns the pipeline_argv options."""
    from skystack import pipeline as P
    from skystack.weighting import presets

    defaults = P.stack_options(config)
    all_presets = presets(config)
    names = list(all_presets)
    weighting = st.selectbox("Subframe weighting", names, key=f"{prefix}_weighting",
                             index=names.index(defaults["weighting"]) if defaults["weighting"] in names else 0,
                             format_func=lambda n: all_presets[n].get("label", n),
                             help="Formula presets weight frames by the measured metrics, normalised within "
                                  "each filter/exposure (WBPP's formula). Edit or add presets under "
                                  "stacking.weighting_presets in config.yaml.")
    spec = all_presets[weighting]
    if spec.get("mode") == "formula":
        terms = " + ".join(f"{v} × {k.replace('_', ' ')}" for k, v in (spec.get("weights") or {}).items() if v)
        st.caption(f"Weight = {spec.get('pedestal', 0)} + {terms} (each scaled 0–1 within the group). "
                   "Frames without metrics get the group's median weight.")
    methods = list(P.REJECTION_METHODS)
    rejection = st.selectbox("Pixel rejection", methods, key=f"{prefix}_rejection",
                             index=methods.index(defaults["rejection"]),
                             format_func=lambda m: P.REJECTION_METHODS[m][0],
                             help="How outlier pixels (satellites, planes, hot pixels, cosmic rays) are "
                                  "rejected. Auto picks by the number of frames in each filter, like WBPP.")
    algorithm = P.REJECTION_METHODS[rejection][1]
    rejection_params = {}
    if algorithm:
        current = P.rejection_params(config, algorithm)
        labels = {"pcClipLow": "Low (percentile)", "pcClipHigh": "High (percentile)",
                  "sigmaLow": "Low (σ)", "sigmaHigh": "High (σ)", "linearFitLow": "Low (σ)",
                  "linearFitHigh": "High (σ)", "esdOutliersFraction": "Max outliers (fraction)",
                  "esdAlpha": "Significance", "rcrLimit": "Limit"}
        cols = st.columns(max(len(current), 1))
        for col, (name, value) in zip(cols, current.items()):
            new = col.number_input(labels.get(name, name), value=float(value), step=0.05 if value < 1 else 0.1,
                                   format="%.2f", key=f"{prefix}_rej_{name}")
            if new != value:
                rejection_params[name] = new
    elif rejection == "auto":
        st.caption("Each algorithm uses WBPP's thresholds (or stacking.rejection_params in config.yaml).")
    ln = st.checkbox("Local normalization", value=defaults["local_normalization"], key=f"{prefix}_ln",
                     help="Normalizes each frame's gradients to a reference before integrating (WBPP's LN)")
    trails = st.checkbox("Mask satellite trails", value=defaults["trail_masking"], key=f"{prefix}_trails",
                         help="Finds straight trails in each frame, even ones too faint for pixel rejection, "
                              "and sets them (and their edges) to black, which the stack leaves out. Frames "
                              "without one are untouched; the registered frames are never changed.")
    trail_image = st.checkbox("Save an image of the trails", value=defaults["trail_image"], key=f"{prefix}_trail_image",
                              disabled=not trails,
                              help="Each frame a trail was masked in, with the masked band between two red lines, "
                                   "saved beside the stack log (shown under Details)")
    drizzle = st.checkbox("Drizzle (an extra, drizzled master)", value=defaults["drizzle"], key=f"{prefix}_drizzle",
                          help="Uses the drizzle data made at registration; frames registered before that "
                               "get theirs made first")
    d1, d2, d3 = st.columns(3)
    scale = d1.number_input("Scale", 1.0, 4.0, float(defaults["drizzle_scale"]), 0.5, key=f"{prefix}_dz_scale",
                            disabled=not drizzle)
    kernel = d2.selectbox("Kernel", list(P.DRIZZLE_KERNELS), key=f"{prefix}_dz_kernel", disabled=not drizzle,
                          index=list(P.DRIZZLE_KERNELS).index(defaults["drizzle_kernel"]))
    shrink = d3.number_input("Drop shrink", 0.1, 1.0, float(defaults["drizzle_shrink"]), 0.05,
                             key=f"{prefix}_dz_shrink", disabled=not drizzle)
    return dict(weighting=weighting, local_normalization=ln, drizzle=drizzle, drizzle_scale=scale,
                drizzle_shrink=shrink, drizzle_kernel=kernel, rejection=rejection,
                rejection_params=rejection_params, trail_masking=trails,
                trail_image=trail_image and trails)


def _human_size(n: int) -> str:
    return f"{n / 1e9:.2f} GB" if n >= 1e9 else f"{n / 1e6:.0f} MB"


def render_downloads(ctx):
    """Masters, drizzled and corrected masters, downloadable by anyone who can use the dashboard."""
    from skystack.triage_server import download_path

    P, paths, target_name = ctx["P"], ctx["paths"], ctx["target"]
    groups = [("Masters", P.stacked_masters(paths), paths.master_dir),
              ("Corrected (post-processed)", P.processed_masters(paths), paths.processed_dir)]
    server_up = _triage_server_up()
    if not server_up and any(files for _, files, _ in groups):
        st.warning("Downloads are served by SkyStack's web server, which isn't running. Start SkyStack with "
                   "`python skystack_server.py`" + (" -- or prepare a download here." if VISITOR.local else "."))
    c1, c2 = st.columns(2)
    for col, (title, files, folder) in zip((c1, c2), groups):
        with col:
            st.markdown(f"**{title}**" + (f" · `{folder}`" if VISITOR.local else ""))
            if not files:
                st.caption("None yet." if title == "Masters" else
                           "None yet. Run post-processing below, or save manually processed files there.")
            for f in files:
                url = download_path(target_name, f.name, "processed" if folder == paths.processed_dir else "master")
                if VISITOR.on_this_pc:
                    url = f"http://127.0.0.1:{ACCESS.triage_port}{url}" + (f"?as={VISITOR.login}" if not VISITOR.local else "")
                size = _human_size(f.stat().st_size)
                if server_up:
                    st.markdown(f"[Download {f.name}]({url}) · {size}")
                elif VISITOR.local:
                    key = f"dl_{target_name}_{folder.name}_{f.name}"
                    if st.session_state.get(key):
                        st.download_button(f"Download {f.name} · {size}", f.read_bytes(), file_name=f.name, key=key + "_btn")
                    elif st.button(f"Prepare {f.name} ({size})", key=key + "_prep"):
                        st.session_state[key] = True
                        st.rerun()
                else:
                    st.caption(f"{f.name} · {size}")


def _step(n: int, title: str, note: str = "") -> None:
    """A pipeline step's heading: bold number and title, a one-line description under it."""
    st.markdown(f"**{n}. {title}**")
    if note:
        st.caption(note)


def _enabled(key: str, value: bool = True, help: str = None, disabled: bool = False) -> bool:
    return st.checkbox("Enabled", value=value, key=key, help=help, disabled=disabled)


CLIPBOARD_MAX_BYTES = 6_000_000   # bigger images go to the clipboard as a 3000 px JPEG


@st.cache_data(show_spinner=False, max_entries=64)
def _image_data_url(path: str, mtime: float) -> str:
    import base64
    import io
    p = Path(path)
    data = p.read_bytes()
    mime = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
    if len(data) > CLIPBOARD_MAX_BYTES:
        from PIL import Image
        im = Image.open(io.BytesIO(data))
        im.thumbnail((3000, 3000))
        buf = io.BytesIO()
        im.convert("RGB").save(buf, "JPEG", quality=92)
        data, mime = buf.getvalue(), "image/jpeg"
    return f"data:{mime};base64," + base64.b64encode(data).decode()


def _copy_image_button(image, name: str, label: str = "📋 Copy image") -> None:
    """'Copy image' (to paste into a message or email) and 'Save' for a preview.
    image: a PNG/JPEG path, or PNG/JPEG bytes. Browsers only allow copying on this PC
    (localhost) or over https; elsewhere the button says so and Save still works."""
    import base64
    import html as H

    if isinstance(image, (bytes, bytearray)):
        mime = "image/jpeg" if bytes(image[:2]) == bytes([0xFF, 0xD8]) else "image/png"
        url = f"data:{mime};base64," + base64.b64encode(bytes(image)).decode()
    else:
        url = _image_data_url(str(image), Path(image).stat().st_mtime)
    save_name = H.escape(Path(name).stem + (".png" if url.startswith("data:image/png") else ".jpg"))
    st.iframe(f"""
<style>
  body {{ margin: 0; font: 13px "Source Sans Pro", sans-serif; color: #888; background: transparent; }}
  button, a {{ font: inherit; color: inherit; background: transparent; border: 1px solid rgba(128,128,128,.45);
              border-radius: 6px; padding: 3px 10px; cursor: pointer; text-decoration: none; margin-right: 6px; }}
  button:hover, a:hover {{ border-color: #ff4b4b; color: #ff4b4b; }}
  #msg {{ font-size: 12px; }}
</style>
<button id="copy" title="Copy the image, to paste into a message or email">{H.escape(label)}</button><a id="save"
  href="{url}" download="{save_name}" title="Save the image">Save</a><span id="msg"></span>
<script>
const btn = document.getElementById("copy"), msg = document.getElementById("msg");
function png() {{
  return new Promise((resolve, reject) => {{
    const img = new Image();
    img.onload = () => {{
      const c = document.createElement("canvas");
      c.width = img.naturalWidth; c.height = img.naturalHeight;
      c.getContext("2d").drawImage(img, 0, 0);
      c.toBlob(b => b ? resolve(b) : reject(new Error("no image")), "image/png");
    }};
    img.onerror = () => reject(new Error("no image"));
    img.src = document.getElementById("save").href;
  }});
}}
btn.onclick = async () => {{
  if (!window.isSecureContext || !navigator.clipboard || !window.ClipboardItem) {{
    msg.textContent = "Copying needs this PC or https here: use Save.";
    return;
  }}
  try {{
    await navigator.clipboard.write([new ClipboardItem({{"image/png": png()}})]);
    btn.textContent = "✓ Copied";
    setTimeout(() => btn.textContent = {label!r}, 2000);
  }} catch (e) {{
    msg.textContent = "Couldn't copy (" + e.message + "): use Save.";
  }}
}};
</script>""", height=34, width="stretch")


def _preview_image(image, caption: str = None, name: str = None, share_label: str = None,
                   share_title: str = "") -> None:
    """st.image plus Copy image / Save underneath. With share_label, the copied (and saved)
    image has the title above it and the label (filter, frames, integration) under it."""
    st.image(image if isinstance(image, (bytes, bytearray)) else str(image), caption=caption, width="stretch")
    name = name or (Path(image).name if not isinstance(image, (bytes, bytearray)) else "image.png")
    if share_label and not isinstance(image, (bytes, bytearray)):
        image = _labelled_cached(str(image), Path(image).stat().st_mtime, share_label, share_title)
    _copy_image_button(image, name)


@st.cache_data(show_spinner=False, max_entries=32)
def _labelled_cached(path: str, mtime: float, label: str, title: str) -> bytes:
    from skystack.target_summary import labelled_preview
    return labelled_preview(Path(path), label, title)


def _canvas_previews(paths) -> tuple:
    from skystack import pipeline as P
    d = paths.reference_dir
    return tuple(f if f.exists() else None for f in (d / P.CANVAS_PREVIEW, d / P.CANVAS_PREVIEW_WITHOUT_FAR))


def render_canvas_check(ctx, after: dict, triage_mode: str) -> None:
    """Registration stopped because a few far frames would make the union canvas too
    large: show both canvases and let the user leave them out or keep them."""
    from skystack import jobs

    check = ctx["state"].get("canvas_check") or {}
    if not check.get("pending"):
        return
    n_far, (w, h), (kw, kh) = len(check.get("frames") or []), check["size"], check["size_without_far"]
    with st.container(border=True):
        st.markdown("**Decision needed: the registration canvas would be too large**")
        st.markdown(
            f"With all {check['n_frames']} frames the union canvas is **{w} x {h} px**, {check['ratio']:g}x the "
            f"area of one frame (limit {check['max_area_ratio']:g}x). **{n_far}** frame{'s' if n_far != 1 else ''} "
            f"far from the others stand{'' if n_far != 1 else 's'} out (red). Without {'them' if n_far != 1 else 'it'} "
            f"the canvas is **{kw} x {kh} px**, {check['ratio_without_far']:g}x one frame.")
        rotated = (ctx["state"].get("reference") or {}).get("rotated") or []
        if rotated:
            st.caption(f"{len(rotated)} rotated frame(s) aren't part of this: they're always registered and stacked.")
        everything, without = _canvas_previews(ctx["paths"])
        c1, c2 = st.columns(2)
        if everything:
            with c1:
                _preview_image(everything, caption="All frames (far ones in red)", name=f"{ctx['target']} canvas")
        if without:
            with c2:
                _preview_image(without, caption="Without the far frames (dotted: the full canvas)",
                               name=f"{ctx['target']} canvas without far frames")
        apart = (ctx["state"].get("reference") or {}).get("no_overlap") or []
        if apart:
            st.caption(f"{len(apart)} frame{'s' if len(apart) != 1 else ''} that don't overlap the others at all "
                       "were discarded automatically and aren't shown.")
        with st.expander(f"The {n_far} frame{'s' if n_far != 1 else ''} that stand out", expanded=False):
            st.code("\n".join(Path(f).name for f in check.get("frames") or []), language=None)
        st.caption("Left-out frames aren't deleted: they're skipped at registration, and the choice is "
                   "remembered for these frames. Either button carries on with the run (steps 5 onwards, with "
                   "the options below).")
        b1, b2 = st.columns(2)
        common = dict(skip_transfer=True, skip_masters=True, triage_mode=triage_mode, canvas="union", **after)
        if b1.button(f"Leave out the {n_far} frame{'s' if n_far != 1 else ''} and continue", type="primary",
                     disabled=ctx["busy"], key="canvas_reject"):
            _launch(jobs.pipeline_argv("run", ctx["target"], ctx["sessions"], far_frames="reject", **common))
        if b2.button("Keep every frame and continue", disabled=ctx["busy"], key="canvas_keep"):
            _launch(jobs.pipeline_argv("run", ctx["target"], ctx["sessions"], far_frames="keep", **common))


def render_rotation_setting(ctx, reg_cfg: dict):
    """Step 5 > Advanced: the rotation threshold, and the canvas growth / overlap that goes
    with it. Returns the threshold when it differs from config (None: use config)."""
    from skystack.canvas import DEFAULT_MAX_ROTATION, rotation_allowance

    configured = float(reg_cfg.get("max_rotation", DEFAULT_MAX_ROTATION))
    value = st.number_input(
        "Rotation threshold (degrees)", min_value=0.0, max_value=90.0, step=0.5, value=configured,
        key=f"pl_max_rotation_{ctx['target']}",
        help="Frames turned more than this from the others (modulo 180: meridian flips don't count) are "
             "still registered and stacked -- they add signal -- but kept out of the canvas, so their "
             "corners don't make every registered image larger. Default: registration.max_rotation.")
    ref = ctx["state"].get("reference") or {}
    size = (ref.get("canvas") or {})
    w, h = (size.get("width") or 1.5), (size.get("height") or 1.0)
    lim = rotation_allowance(value, w, h)
    cfg_area = reg_cfg.get("max_canvas_area", "auto")
    auto = cfg_area is None or str(cfg_area).lower() == "auto"
    st.caption(f"Frames within {value:g} degrees can make the canvas up to **{lim['canvas_growth']:.2f}x** one frame "
               f"(each registered image that much larger); they still share at least **{100 * lim['min_overlap']:.0f}%** "
               f"of their area. Canvas limit: **{lim['max_canvas_area'] if auto else float(cfg_area):.2f}x**"
               + (" (follows this threshold)" if auto else " (fixed by registration.max_canvas_area)") + ".")
    if ref.get("rotated"):
        st.caption(f"Last reference: {len(ref['rotated'])} frame(s) beyond "
                   f"{(ref.get('limits') or {}).get('max_rotation', configured):g} degrees, stacked but outside "
                   "the canvas.")
    return None if abs(value - configured) < 1e-9 else value


def render_export_contents(key: str, defaults: dict, processed_default: bool,
                           color_default: bool = False, preview_images=None) -> dict:
    """What goes with the masters (client zip, Dropbox copy): raw and calibrated lights,
    their flats/darks, the corrected masters, and whether to take only the kept frames.
    defaults is client_export-style config; returns stage options for jobs.pipeline_argv."""
    raw_d = defaults.get("include_raw_lights", "none") or "none"
    cal_d = defaults.get("include_calibrated_lights", "none") or "none"
    c1, c2 = st.columns(2)
    raw = c1.checkbox("Raw LIGHT frames", value=raw_d != "none", key=f"{key}_raw")
    calibrated = c1.checkbox("Calibrated LIGHT frames", value=cal_d != "none", key=f"{key}_calibrated")
    with_cal = c2.checkbox("Master flats/darks", key=f"{key}_cal",
                           value=bool(defaults.get("include_calibration_masters", False)),
                           help="The masters that calibrated the included lights; with no lights "
                                "included, those of the kept frames")
    cal_frames = c2.checkbox("Raw flats/darks", key=f"{key}_cal_frames",
                             value=bool(defaults.get("include_calibration_frames", False)),
                             help="The raw frames those master flats/darks were stacked from, one folder per "
                                  "master (where they still exist). Tick Master flats/darks too to include the "
                                  "masters for comparison.")
    processed = c2.checkbox("Corrected (post-processed) masters", value=processed_default,
                            key=f"{key}_processed")
    colour = c1.checkbox("Colour images", value=color_default, key=f"{key}_color",
                         help="The JPEG and XISF of each colour image")
    only_kept = st.toggle("Only frames kept in triage", key=f"{key}_only_kept",
                          value="all" not in (raw_d, cal_d), disabled=not (raw or calibrated),
                          help="Off: every frame of the target (or the selected sessions), rejected ones too")
    r1, r2 = st.columns(2)
    rejected = r1.checkbox("Also the frames rejected in triage", key=f"{key}_rejected",
                           value=bool(defaults.get("include_rejected", False)),
                           disabled=not (raw or calibrated) or not only_kept,
                           help="Raw and/or calibrated, as ticked above. They're included even if they "
                                "couldn't be plate solved, as that's often why they were rejected. With "
                                "'Only frames kept in triage' off they're in anyway.")
    has_rejected = rejected or not only_kept
    separate = r2.checkbox("Keep rejected frames separate", key=f"{key}_separate_rejected",
                           value=bool(defaults.get("separate_rejected", False)),
                           disabled=not (raw or calibrated) or not has_rejected,
                           help="Put them under rejected/raw_lights/ and rejected/calibrated_lights/ instead "
                                "of in with the kept frames")
    only_solved = st.toggle("Only frames that were plate solved", key=f"{key}_only_solved",
                            value=bool(defaults.get("only_plate_solved", True)), disabled=not (raw or calibrated),
                            help="Leave out frames ASTAP couldn't plate solve (usually badly tracked or clouded), "
                                 "raw ones too. Frames never solved (e.g. registered against a chosen frame) stay in.")
    mode = "kept" if only_kept else "all"
    out = dict(raw_lights=mode if raw else "none", calibrated_lights=mode if calibrated else "none",
               with_calibration=with_cal, calibration_frames=cal_frames, processed=processed,
               color_images=colour, only_solved=only_solved,
               rejected=bool(rejected and only_kept), separate_rejected=bool(separate and has_rejected))
    if preview_images is not None:   # the client zip: a colour JPEG next to it, as the thumbnail
        choices = ["auto", "none"] + [j.name for j in preview_images]
        default = defaults.get("preview", "auto") or "auto"
        default = next((c for c in choices if default in (c, Path(c).stem) or c.endswith(f"_{default}.jpg")),
                       "auto")
        out["preview"] = st.selectbox(
            "Thumbnail next to the zip", choices, index=choices.index(default), key=f"{key}_preview",
            format_func=lambda c: {"auto": "Auto (fullest colour combination)", "none": "None"}.get(c, c),
            help="A colour JPEG copied, unzipped, into the zip's folder (<stack date>_recent/) as "
                 "<zip name>_preview.jpg; with auto and no colour image, a stretched master")
    return out


def render_after_steps(ctx, prefix: str, auto: bool = False) -> dict:
    """Steps 8-13 (stack, post-process, continuum, colour, ACP, client export), each with its
    controls; keys start with prefix, so the Run pipeline and Triage tabs each have their own.
    auto: an automatic triage, which makes the colour image(s) and never exports.
    Returns {after (the pipeline_argv options), contents, export_choice, is_client, export_all}."""
    from skystack import auto_triage, color
    from skystack import pipeline as P
    from skystack.postprocess import default_steps

    config, target_name, presets = ctx["config"], ctx["target"], ctx["presets"]
    exp_cfg = config.get("client_export", {}) or {}
    channels = set(color.color_masters(ctx["paths"]))
    color_default = bool((config.get("color_image", {}) or {}).get("after_stack", False)) or (
        auto and auto_triage.settings(config)["color"])
    installed = color.SCRIPT.exists()

    with st.container(border=True):
        _step(8, "Stack", "Integrate the kept frames into one master per filter")
        summary = st.empty()
        with st.expander("Advanced", expanded=False):
            stack = render_stack_options(config, prefix)
        summary.caption(_stack_summary(stack))
    with st.container(border=True):
        _step(9, "Post-process", "Corrections on the linear masters, e.g. BlurXTerminator")
        post_after = _enabled(f"{prefix}_post_after", value=P.is_postprocess_after_stack(config))
        post_steps = []
        if post_after:
            post_steps = st.multiselect("Steps, in order", list(presets),
                                        default=[s for s in default_steps(config) if s in presets],
                                        format_func=lambda n: presets[n].get("label", n), key=f"{prefix}_post_steps")
    with st.container(border=True):
        _step(10, "Continuum subtraction", "Ha − R and OIII − weighted G+B "
                                           "(NightPhotons PhotometricContinuumSubtraction)")
        do_cont = _enabled(f"{prefix}_after_cont",
                           value=bool((config.get("continuum", {}) or {}).get("after_stack", False)),
                           help="Skipped when no narrowband master has its broadband channels")
        with st.expander("Advanced", expanded=False):
            removal = _star_removal_select(config, f"{prefix}_after_removal")
    with st.container(border=True):
        _step(11, "Colour images", "One JPEG per combination with AutoIntegrate")
        do_color = _enabled(f"{prefix}_after_color", disabled=not installed, value=installed and color_default,
                            help=None if installed else "Install first: python run_routine.py install-autointegrate")
        combos = []
        if do_color:
            combos = _combos_select(config, channels, f"{prefix}_after_combos")
        with st.expander("Advanced", expanded=False):
            prep = _prepare_select(config, f"{prefix}_after_prep")
    with st.container(border=True):
        from skystack import acp_export as _acp
        acp_opts = _acp.settings(config)
        _step(12, "Astro Coverage Planner", "Every master, cropped and plate-solved, to the ACP folder")
        do_acp = _enabled(f"{prefix}_after_acp", value=bool(acp_opts["dir"]) and bool(acp_opts["after_stack"]),
                          disabled=not acp_opts["dir"],
                          help=f"Replaces this target's files in {acp_opts['dir']}" if acp_opts["dir"]
                          else "Set acp_export.dir in config.yaml first")
    with st.container(border=True):
        is_client = P.is_client_target(config, target_name)
        _step(13, "Client export", "Zip of the masters for the client"
                                   + (" (this target is a client target)" if is_client else ""))
        export_all = bool(exp_cfg.get("after_stack", False))
        if auto:
            st.info("Not after an automatic triage: check the result (and add raw files if needed), then export "
                    "from Masters & export.")
            export_choice = "no"
        else:
            auto_label = "Auto (client targets only: " + ("yes for this one)" if is_client else "not this one)")
            export_choice = st.radio("Export", ["auto", "yes", "no"], horizontal=True, key=f"{prefix}_export",
                                     index=1 if export_all else 0,
                                     format_func={"auto": auto_label, "yes": "Yes", "no": "No"}.get)
        with st.expander("Advanced", expanded=False):
            contents = render_export_contents(f"{prefix}_exp", exp_cfg, bool(exp_cfg.get("include_processed", True)),
                                              bool(exp_cfg.get("include_color", True)),
                                              color.color_images(ctx["paths"]))
    after = dict(postprocess=post_after and bool(post_steps), steps=post_steps if post_after else [],
                 export=False if auto else {"auto": None, "yes": True, "no": False}[export_choice],
                 **contents,
                 continuum=do_cont, acp=do_acp, color=do_color, combos=combos, star_removal=removal, **prep, **stack)
    return {"after": after, "contents": contents, "export_choice": export_choice, "stack": stack,
            "is_client": is_client, "export_all": export_all}


def render_run_tab(ctx) -> dict:
    """Steps 1-12 in order, one card each: what it does, its main control, and an
    Advanced panel (closed) for the rest. Returns the after-triage options (8-13),
    which the Triage and Masters & export tabs reuse."""
    from skystack import jobs

    P, config, target_name, sessions, busy = ctx["P"], ctx["config"], ctx["target"], ctx["sessions"], ctx["busy"]
    totals = ctx["totals"]
    reg_cfg = config.get("registration", {}) or {}

    decision_box = st.container()   # filled at the end, once the options below are known
    left, right = st.columns(2)
    with left:
        st.markdown("#### Before triage")
        with st.container(border=True):
            _step(1, "Transfer from Dropbox", f"New files from `{config.get('dropbox_source')}`")
            do_transfer = _enabled("pl_transfer", value=False,
                                   help="Off by default: tick to copy new files from Dropbox before this run")
        with st.container(border=True):
            _step(2, "Master flats and darks", "Stack the new calibration frames into masters")
            do_masters = _enabled("pl_masters")
        with st.container(border=True):
            _step(3, "Calibrate lights", "Apply the matching master flat and dark to each light")
            do_calibrate = _enabled("pl_calibrate", help="Untick to use the lights calibrated already")
            no_dark = st.checkbox("Skip the dark for lights with no matching master dark", key="pl_no_dark",
                                  value=False, disabled=not do_calibrate, help=NO_DARK_HELP)
            if no_dark and do_calibrate:
                st.warning("Lights without a matching master dark get the flat only: their stacks are flagged "
                           "as not fully calibrated.")
            uncalibrated = max(totals["Lights"] - totals["Calibrated"], 0)
            if not do_calibrate and uncalibrated:
                st.warning(f"Skipping calibration: {uncalibrated} of {totals['Lights']} lights aren't calibrated "
                           "yet and will be left out.")
        with st.container(border=True):
            _step(4, "Measure", "PixInsight SubframeSelector: FWHM, eccentricity, stars, PSF signal… for triage")
            do_measure = _enabled("pl_measure")
        with st.container(border=True):
            _step(5, "Reference", "Plate-solved canvas that every frame is registered onto")
            canvas = st.radio("Canvas", ["union", "intersection"], horizontal=True, key="pl_canvas",
                              index=0 if reg_cfg.get("canvas", "union") == "union" else 1,
                              format_func=lambda c: {"union": "Union (all data)",
                                                     "intersection": "Intersection (common area)"}[c])
            with st.expander("Advanced", expanded=False):
                frames = _calibrated_frame_names(_config_key(config), target_name, tuple(sessions))
                ref_choice = st.selectbox(
                    "Register against", ["Auto: bounding-box canvas"] + frames, key="pl_ref",
                    help="Pick a specific calibrated light to register against instead of the "
                         "plate-solved canvas (only frames calibrated already are listed)")
                rebuild_ref = st.checkbox(
                    "Rebuild the reference", key="pl_rebuild_ref",
                    help="Normally the existing reference is kept while it covers every frame. Rebuilding "
                         "it re-registers all frames, including ones already triaged.")
                far_choices = {"ask": "Ask me", "reject": "Leave them out", "keep": "Keep them"}
                far_frames = st.radio(
                    "Far or rotated frames making the canvas too large", list(far_choices),
                    format_func=far_choices.get,
                    horizontal=True, key="pl_far_frames",
                    index=list(far_choices).index((reg_cfg.get("far_frames") or "ask").lower()),
                    help="Frames far from the others (not rotated ones: see below). Checked when the union "
                         "canvas exceeds the canvas limit. Ask: the run stops and shows the canvas here.")
                max_rotation = render_rotation_setting(ctx, reg_cfg)
            everything, without = _canvas_previews(ctx["paths"])
            if everything:
                with st.expander("Canvas preview", expanded=False):
                    check = ctx["state"].get("canvas_check") or {}
                    if check.get("decision") == "reject" and without:
                        _preview_image(without, caption=f"{len(check.get('frames') or [])} far frames left out",
                                       name=f"{ctx['target']} canvas without far frames")
                    _preview_image(everything, caption="All frames (far ones in red)",
                                   name=f"{ctx['target']} canvas")
                    apart = (ctx["state"].get("reference") or {}).get("no_overlap") or []
                    if apart:
                        st.caption(f"{len(apart)} frame{'s' if len(apart) != 1 else ''} with no overlap at all "
                                   "were discarded automatically (not shown, not registered).")
        with st.container(border=True):
            _step(6, "Register lights", "StarAlignment of the calibrated lights onto the reference")
            do_register = _enabled("pl_register", help="Untick to skip steps 5 and 6 and triage the "
                                                       "registered frames already on disk")
            triage_scope = "pending"
            if not do_register:
                on_disk, kept = totals["Registered"], totals["Kept"]
                scopes = {"pending": f"Waiting for triage ({totals['Waiting for triage']})",
                          "all": f"All registered frames still on disk ({on_disk})"}
                triage_scope = st.radio("Frames to triage", list(scopes), format_func=scopes.get, horizontal=True,
                                        index=0 if totals["Waiting for triage"] else 1, key="pl_triage_scope")
                missing = max(totals["Calibrated"] - on_disk, 0)
                if missing:
                    st.warning(
                        f"Skipping registration: only {on_disk} of {totals['Calibrated']} calibrated frames are "
                        f"registered and still on disk ({kept} kept, {totals['Rejected']} rejected, "
                        f"{totals['Waiting for triage']} waiting). {missing} were never registered or were "
                        "deleted after an earlier triage, so only those already selected can be used. Register "
                        "again to include all of them.")
                else:
                    st.caption(f"Using the {on_disk} registered frames on disk ({kept} kept so far).")
    ref_frame = None if ref_choice.startswith("Auto") else ref_choice

    with right:
        st.markdown("#### Triage and after")
        with st.container(border=True):
            _step(7, "Triage", "Blink and subframe selector; frames you reject are left out of the stack")
            modes = {"auto": "Automatic: the suggested cuts, then carry on (no client export)",
                     "local": "Review here, then carry on",
                     "web": "Review in your browser, then carry on",
                     "send": "Send to reviewers and stop",
                     "build": "Only build the triage page"}
            if not VISITOR.local:   # a window on the server PC is no use to someone elsewhere
                modes.pop("local")
            default_mode = P.default_triage_mode(config, target_name)
            if default_mode == "local" and not VISITOR.local:
                default_mode = "web"
            kind = "client" if P.is_client_target(config, target_name) else "own"
            triage_mode = st.radio("Mode", list(modes), format_func=modes.get, key=f"pl_triage_mode_{kind}",
                                   index=list(modes).index(default_mode) if default_mode in modes else 0,
                                   help="Automatic: per filter, rejects eccentricity above 0.65, stars below "
                                        "median − 1.5σ and FWHM above median + 2σ (the triage page's Suggest "
                                        "all), then runs 8–12; check the frames afterwards in the Triage tab. "
                                        "Review here: a window on this computer. Browser: a link in the "
                                        "Triage tab. Send: outbox + Discord; steps 8–13 run when the "
                                        "decisions come back.")
    with right:   # 8-13
        steps = render_after_steps(ctx, "pl", auto=triage_mode == "auto")
    after, contents, do_acp, stack = steps["after"], steps["contents"], steps["after"]["acp"], steps["stack"]
    export_choice, is_client, export_all = steps["export_choice"], steps["is_client"], steps["export_all"]

    st.caption("**Run** starts steps 1–7. " + (
        "The automatic triage carries straight on with 8–12; export when you've checked the result."
        if triage_mode == "auto" else
        "After you click **Finish review** in the triage tool, it carries on with 8–13."
        if triage_mode in ("local", "web") else "Steps 8–13 run when the reviewers' decisions come back (Triage tab)."))
    if st.button("Run", type="primary", disabled=busy, key="pl_run"):
        run_argv = jobs.pipeline_argv(
            "run", target_name, sessions, skip_transfer=not do_transfer, skip_masters=not do_masters,
            skip_measure=not do_measure, skip_calibrate=not do_calibrate, skip_register=not do_register,
            no_dark=no_dark and do_calibrate, triage_scope=triage_scope, triage_mode=triage_mode, canvas=canvas,
            reference_frame=ref_frame, rebuild_reference=rebuild_ref, max_rotation=max_rotation,
            far_frames=None if far_frames == (reg_cfg.get("far_frames") or "ask") else far_frames, **after)
        will_export = export_choice == "yes" or (export_choice == "auto" and (is_client or export_all))
        if will_export:   # estimated from today's masters and frames
            _launch_checked("pl_run", run_argv, target_name, contents, sessions, what="run's client export")
        else:
            _launch(run_argv)
    render_size_prompt("pl_run")
    with decision_box:
        render_canvas_check(ctx, {**after, "max_rotation": max_rotation}, triage_mode)

    with st.expander("Run a single stage", expanded=False):
        s1, s2 = st.columns([2, 1])
        stage = s1.selectbox("Stage", ["calibrate", "measure", "reference", "register", "stack"], key="pl_stage")
        force = s2.checkbox("Redo frames already done", key="pl_force",
                            disabled=stage not in ("calibrate", "register", "measure"),
                            help="calibrate: recalibrate every light (same file names). register: "
                                 "re-register every frame against the current reference (kept/rejected "
                                 "copies are replaced in place). measure: measure again.")
        stage_no_dark = stage == "calibrate" and st.checkbox(
            "Skip the dark for lights with no matching master dark", key="pl_stage_no_dark", help=NO_DARK_HELP)
        if st.button(f"Run '{stage}'", disabled=busy, key="pl_run_stage"):
            _launch(jobs.pipeline_argv(stage, target_name, sessions, canvas=canvas,
                                       reference_frame=ref_frame, rebuild_reference=rebuild_ref, force=force,
                                       no_dark=stage_no_dark,
                                       acp=do_acp if stage == "stack" else None, **stack))
    return after


REDO_CHECK_MAX_AGE_S = 30 * 60


def render_redo(ctx, after: dict):
    """Redo a target from scratch -- owner only, after a passing master check."""
    from datetime import datetime

    from skystack import jobs

    P, config, target_name = ctx["P"], ctx["config"], ctx["target"]
    with st.expander("Redo from scratch"):
        st.write("Recalibrates **every** light (replacing the calibrated files), re-measures them, "
                 "**deletes** the registered, kept and rejected frames, moves the masters and corrected "
                 "masters to `master/superseded/`, rebuilds the reference, re-registers, and starts a new "
                 "triage. Earlier triage decisions are lost. Raw lights are never touched.")
        if VISITOR.role != "owner":
            st.caption("Only the owner can redo a target from scratch.")
            return
        key = f"redo_check_{target_name}"
        if st.button("Check master calibration frames", key=f"redo_check_btn_{target_name}",
                     help="For every light: is there a master flat/dark in the master table (synced with "
                          "the master folders), and does the file exist? Needed before a redo."):
            with st.spinner("Checking every light's master flat/dark..."):
                try:
                    st.session_state[key] = P.redo_preflight(config, target_name)
                except Exception as e:
                    st.session_state[key] = {"ok": False, "blocking": [str(e)], "checked": datetime.now().isoformat()}
        report = st.session_state.get(key)
        if not report:
            st.caption("Run the check to enable the redo.")
            return
        age = (datetime.now() - datetime.fromisoformat(report["checked"])).total_seconds()
        if not report["ok"]:
            st.error("**FAIL** A redo isn't possible: it would lose calibrated frames. Fix this first (e.g. make the "
                     "missing masters), then check again.")
            for problem in report["blocking"]:
                st.error(f"**FAIL** {problem}")
            return
        masters = report["masters"]
        st.success(f"SUCCESS All {report['lights']} lights have their master flat/dark "
                   f"({len(masters['masters'])} masters, all on disk).")
        with st.expander("Masters that will be used"):
            st.dataframe(pd.DataFrame(sorted(((Path(m).name, n) for m, n in masters["masters"].items())),
                                      columns=["Master", "Lights"]), hide_index=True, width="stretch")
        if masters.get("previous_gone"):
            st.info("Masters the last calibration used that no longer exist (others are chosen now): "
                    + ", ".join(Path(m).name for m in masters["previous_gone"]))
        n_remove, n_aside = sum(report["remove"].values()), sum(report["move_aside"].values())
        st.warning(f"This deletes {n_remove} registered/kept/rejected files ({report['remove_gb']} GB) and "
                   f"moves {n_aside} masters aside, then recalibrates {report['lights']} lights.")
        modes = {"web": "Review in your browser", "send": "Send to reviewers", "build": "Only build the page",
                 "auto": "Automatically (no client export)"}
        if VISITOR.local:
            modes = {"local": "Review in a window here", **modes}
        default = P.default_triage_mode(config, target_name)
        mode = st.radio("Then triage", list(modes), format_func=modes.get, horizontal=True,
                        index=list(modes).index(default) if default in modes else 0,
                        key=f"redo_mode_{target_name}")
        typed = st.text_input(f'Type "{target_name}" to confirm', key=f"redo_confirm_{target_name}")
        stale = age > REDO_CHECK_MAX_AGE_S
        if stale:
            st.caption("The check is more than 30 minutes old; check again.")
        if st.button("Redo from scratch", type="primary", key=f"redo_go_{target_name}",
                     disabled=stale or typed.strip() != target_name):
            st.session_state.pop(key, None)
            _launch(jobs.pipeline_argv("redo", target_name, triage_mode=mode, **after))


def _default_mode_for(config: dict, target: str) -> str:
    """The target's default triage mode (auto for client targets), and web instead of a window
    on the server PC for someone elsewhere."""
    from skystack import pipeline as P

    mode = P.default_triage_mode(config, target)
    return "web" if mode == "local" and not VISITOR.local else mode


def _auto_triage_summary(decisions_path) -> list:
    """Rows (group, kept, rejected, cuts) of an auto triage's decisions file."""
    try:
        d = json.loads(Path(decisions_path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return []
    cuts = d.get("metric_cuts") or {}
    names = {"eccentricity": "ecc. >", "stars": "stars <", "fwhm": "FWHM >"}
    return [{"Filter / exposure": g, "Kept": n["total"] - n["rejected"], "Rejected": n["rejected"],
             "Measured": n.get("measured"),
             "Cuts": ", ".join(f"{names.get(k, k)} {v:.3g}" for k, v in (cuts.get(g) or {}).items()) or "none"}
            for g, n in sorted((d.get("groups") or {}).items())]


def render_auto_triage(ctx, after: dict, pending: list) -> None:
    """The automatic triage: what the last one did, and a button to run one now."""
    from skystack import auto_triage, jobs

    state, config = ctx["state"], ctx["config"]
    target_name, sessions, busy = ctx["target"], ctx["sessions"], ctx["busy"]
    st.markdown("**Automatic triage**")
    st.caption("Per filter/exposure, rejects eccentricity above 0.65, star count below median − 1.5σ and FWHM above "
               "median + 2σ (the triage page's Suggest all), then carries on with the steps on the right, but "
               "never exports. " + ("This is the default for this target (a client target)."
                                    if auto_triage.is_default_for(config, target_name) else ""))
    auto = state.get("auto_results")
    last = (auto or {}).get("decisions") or (
        (state.get("triage") or {}).get("decisions") if (state.get("triage") or {}).get("mode") == "auto" else None)
    rows = _auto_triage_summary(last) if last else []
    if rows:
        with st.expander("Last automatic triage", expanded=bool(auto)):
            st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    if st.button(f"Triage automatically ({len(pending)} frames waiting), then "
                 f"{_after_summary(after, ctx['presets'], auto=True)}",
                 disabled=busy or not pending, key=f"pl_auto_triage_{target_name}"):
        _launch(jobs.pipeline_argv("triage", target_name, sessions, auto=True, **{**after, "export": False}))


def render_triage_tab(ctx):
    P, paths, state, sessions = ctx["P"], ctx["paths"], ctx["state"], ctx["sessions"]
    candidates = {scope: P.triage_candidates(paths, scope, sessions) for scope in P.TRIAGE_SCOPES}
    auto = state.get("auto_results")
    if auto:
        st.info(f"**The current masters and colour images come from the automatic triage** "
                f"({str(auto.get('stacked', ''))[:16].replace('T', ' ')}). If it missed clouds or other problems, "
                "review the frames below (All registered frames, starting from the automatic decisions). Finishing "
                "that review re-stacks them and replaces everything made since: the automatic triage's masters, "
                "post-processed masters, continuum-subtracted masters and colour images are removed.")

    main, side = st.columns([3, 2])
    with side:   # what follows a triage started here, adjustable
        st.markdown("#### After triage")
        st.caption("For triages started on this tab (Run pipeline has its own settings).")
        after = render_after_steps(ctx, "tr")["after"]
    with main:
        st.caption("After triage: " + _after_summary(after, ctx["presets"]))
        render_auto_triage(ctx, after, candidates["pending"])
        st.divider()
        _render_triage_actions(ctx, after, candidates, auto)


def _render_triage_actions(ctx, after: dict, candidates: dict, auto) -> None:
    """The triage tool (the backup to the automatic triage), and the pages sent to reviewers."""
    from skystack import jobs

    P, paths, state = ctx["P"], ctx["paths"], ctx["state"]
    target_name, sessions, busy = ctx["target"], ctx["sessions"], ctx["busy"]
    # Triage frames that are already registered, without re-running 1-6
    st.markdown("**Open the triage tool on registered frames**" + (" (the backup to the automatic triage)"
                                                                     if auto else ""))
    scope_labels = {"pending": f"Waiting for triage ({len(candidates['pending'])} frames)",
                    "all": f"All registered frames, including ones already kept/rejected "
                           f"({len(candidates['all'])} frames)"}
    scope = st.radio("Frames", list(scope_labels), format_func=scope_labels.get, key=f"pl_scope_{target_name}",
                     index=0 if candidates["pending"] else 1, horizontal=True,
                     help="'All' redoes a triage: frames you now reject move to REJECTED/, frames you "
                          "keep go to BLINKED/; ones already in the right place aren't touched")
    frames_now = candidates[scope]
    measured = P.measured_frame_count(target_name, frames_now)
    if frames_now and measured < len(frames_now):
        m1, m2 = st.columns([3, 1])
        m1.caption(f"{measured} of {len(frames_now)} frames have metrics for the subframe selector"
                   + (" (it's hidden without them)." if not measured else ".")
                   + " Measuring uses the calibrated frames.")
        if m2.button("Measure first", disabled=busy, key="pl_measure_first"):
            _launch(jobs.pipeline_argv("measure", target_name, sessions))
    carry_on = st.checkbox("After the review, carry on with the steps on the right", value=True, key="pl_carry_on",
                           help="Untick to only apply the decisions (move kept/rejected frames) and stop.")
    saved = P.decision_files(paths)
    labels = {None: "Start fresh (every frame kept until you or a cut rejects it)"}
    for d in saved:
        labels[str(d["path"])] = (f"{str(d['created'])[:16].replace('T', ' ')} · {d['reviewer'] or 'unknown'} · "
                                  f"{d['rejected']} rejected" + (f" of {d['total']}" if d.get("total") else "")
                                  + (f" · {d['cuts']} cut(s)" if d["cuts"] else "") + f" · page {d['session_id']}")
    auto_file = str((auto or {}).get("decisions") or "")
    if auto_file in labels:
        labels[auto_file] += " · automatic triage (current)"
    preload = st.selectbox("Start from earlier decisions", list(labels), format_func=labels.get,
                           index=list(labels).index(auto_file) if auto_file in labels else 0,
                           key=f"pl_preload_{target_name}", disabled=not saved,
                           help="Opens the page with an earlier review's rejections and cuts applied (yours, or "
                                "a collaborator's uploaded below). Frames are matched by name, so it works for "
                                "older pages too. The page's Import… button does the same for any file.")
    starts = st.file_uploader("Add a decisions file to start from (e.g. a collaborator's, any page)",
                              type=["json"], key=f"pl_start_upload_{target_name}")
    if starts is not None and st.button("Save it as a starting point", key=f"pl_start_save_{target_name}"):
        try:
            data = json.loads(starts.getvalue().decode("utf-8"))
            from skystack.triage import DECISIONS_FORMAT
            if data.get("format") != DECISIONS_FORMAT:
                raise ValueError("not a SkyStack triage decisions file")
            out = paths.triage_dir / "decisions" / f"{time.strftime('%Y%m%d-%H%M%S')}_start_{Path(starts.name).name}"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(starts.getvalue())
            st.rerun()
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as e:
            st.error(f"**FAIL** {starts.name}: {e}")
    t1, t2, t3 = st.columns(3)
    if t1.button(f"Review in your browser ({len(frames_now)} frames)", type="primary",
                 disabled=busy or not frames_now, key="pl_review_web",
                 help="Builds the triage page; a link to it appears below. Finish review there queues the rest."):
        _launch(jobs.pipeline_argv("triage", target_name, sessions, web=True, triage_scope=scope, preload=preload,
                                   carry_on=carry_on, **after))
    if VISITOR.local and t2.button("Review in a window here", disabled=busy or not frames_now,
                                   key="pl_review_here",
                                   help="Opens the triage tool in its own window on this computer"):
        _launch(jobs.pipeline_argv("triage", target_name, sessions, local=True, triage_scope=scope, preload=preload,
                                   carry_on=carry_on, **after))
    if t3.button("Send to reviewers instead", disabled=busy or not frames_now, key="pl_send",
                 help="Builds the page, copies it to the outbox and posts to Discord"):
        _launch(jobs.pipeline_argv("triage", target_name, sessions, triage_scope=scope, preload=preload))

    render_open_reviews(target_name)

    st.divider()
    st.markdown("**Pages sent to reviewers**")
    triage = state.get("triage")
    session_id = None
    if not triage:
        st.caption("No triage page has been made for this target yet.")
    else:
        session_id = triage.get("session_id")
        package = Path(triage["package"]) if triage.get("package") else None   # automatic triage: no page
        status = "decisions applied" if triage.get("applied") else "waiting for decisions"
        extra = ""
        if triage.get("applied") and triage.get("metric_rejected") is not None:
            extra = (f" ({triage.get('kept')} kept, {triage.get('rejected')} rejected, "
                     f"{triage.get('metric_rejected')} of them by metric cuts)")
        st.write(f"Latest page `{session_id}` ({triage.get('mode', 'remote')}): "
                 f"{triage.get('n_frames')} frames, {status}{extra}.")
        delivery = triage.get("delivery") or {}
        if delivery:
            st.caption(f"Outbox: {delivery.get('outbox_path') or '—'} · Discord: {delivery.get('discord')}")
        if package and package.exists() and triage.get("mode") != "local":
            st.download_button("Download triage page", package.read_bytes(), file_name=package.name,
                               mime="text/html", key="pl_dl_pkg")

    uploads = st.file_uploader("Reviewers' decisions files (.json)", type=["json"],
                               accept_multiple_files=True, key=f"pl_uploads_{target_name}",
                               disabled=not triage or triage.get("mode") == "local")
    b1, b2 = st.columns(2)
    if b1.button(f"Apply decisions, then {_after_summary(after, ctx['presets'])}", type="primary",
                 key="pl_finish", disabled=busy or not uploads):
        saved = _save_decision_uploads(uploads, paths.triage_dir, session_id)
        if saved:
            _launch(jobs.pipeline_argv("finish", target_name, sessions, decisions=saved, **after))
    if b2.button("Apply decisions only", key="pl_apply", disabled=busy or not uploads):
        saved = _save_decision_uploads(uploads, paths.triage_dir, session_id)
        if saved:
            _launch(jobs.pipeline_argv("apply-triage", target_name, decisions=saved))


def _triage_server_up() -> bool:
    """Whether SkyStack's web server (not just anything) answers on the triage port."""
    import urllib.request

    from skystack.triage_server import PING_REPLY
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{ACCESS.triage_port}/triage/ping", timeout=0.5) as r:
            return r.read(64) == PING_REPLY
    except Exception:
        return False


def render_open_reviews(target_name: str):
    """Links to this target's web reviews that haven't been finished yet."""
    from skystack.triage_server import close_session, open_sessions, session_path

    sessions = open_sessions(target_name)
    if not sessions:
        return
    st.markdown("**Open reviews**")
    if not _triage_server_up():
        st.warning("The web triage server isn't running, so these links won't open. "
                   "Start SkyStack with `python skystack_server.py`.")
    for e in sessions:
        path = session_path(e)
        url = f"http://127.0.0.1:{ACCESS.triage_port}{path}" if VISITOR.on_this_pc else path
        if VISITOR.on_this_pc and not VISITOR.local:   # testing as someone: the review keeps that identity
            url += f"?as={VISITOR.login}"
        c1, c2, c3 = st.columns([3, 2, 1])
        c1.markdown(f"[Open the triage tool]({url}) · `{e['session_id']}`")
        c2.caption(f"then {e.get('next_steps') or 'apply the decisions'}"
                   + (f" · for {e['requested_by']}" if e.get("requested_by") else ""))
        if c3.button("Discard", key=f"discard_{e['session_id']}", help="Close this review without applying anything"):
            close_session(e["session_id"], discarded_by=VISITOR.login or "owner")
            st.rerun()


def _by_band(items, filter_of):
    """[(heading, items)]: broadband (LRGB) then narrowband (HSO), then other, each in that order."""
    from skystack.filters import band, sort_key
    items = sorted(items, key=lambda it: sort_key(filter_of(it)))
    out = []
    for heading in ("Broadband", "Narrowband", "Other"):
        group = [it for it in items if band(filter_of(it)) == heading]
        if group:
            out.append((heading, group))
    return out


def _preview_grid(sections, sheet_title: str, columns: int = 3, share_title: str = "") -> None:
    """Previews under Broadband / Narrowband headings, each with Copy/Save, and a
    'Copy all' of the whole set as one image. sections: [(heading, [(jpg, caption, short)])]."""
    multi = len(sections) > 1
    for heading, shown in sections:
        if multi or heading != "Broadband":
            st.caption(heading)
        for row in range(0, len(shown), columns):
            cols = st.columns(columns)
            for col, (jpg, caption, _) in zip(cols, shown[row:row + columns]):
                with col:
                    _preview_image(jpg, caption=caption, share_label=_, share_title=share_title)
    n = sum(len(x) for _, x in sections)
    if n > 1:
        stamp = tuple((str(j), j.stat().st_mtime) for _, x in sections for j, _, _ in x)
        sheet = _preview_sheet_cached(stamp, tuple((h, tuple((str(j), short) for j, _, short in x))
                                                   for h, x in sections), sheet_title)
        _copy_image_button(sheet, sheet_title, label=f"📋 Copy all {n} as one image")


@st.cache_data(show_spinner=False, max_entries=16)
def _preview_sheet_cached(stamp: tuple, sections: tuple, title: str) -> bytes:
    from skystack.target_summary import preview_sheet
    return preview_sheet([(h, [(Path(j), lab) for j, lab in items]) for h, items in sections], title=title)


def render_master_previews(ctx):
    """A small stretched preview of each master, broadband (LRGB) then narrowband (HSO)."""
    from skystack.target_summary import make_master_previews, master_filter_exposure, master_previews

    previews = master_previews(ctx["paths"])
    if not previews:
        return
    st.markdown("**Master previews**")
    missing = [m for m, jpg in previews.items() if jpg is None]
    if missing and st.button(f"Make previews ({len(missing)} missing)", key=f"mk_prev_{ctx['target']}",
                             help="Small auto-stretched JPEGs in master/previews/ (made after each stack)"):
        with st.spinner("Making previews..."):
            make_master_previews(ctx["paths"])
        st.rerun()
    labels = _master_labels(ctx["paths"])
    shown = []
    for m, jpg in previews.items():
        if jpg is None:
            continue
        filt, exptime = master_filter_exposure(m)
        label = labels.get(m.name.lower()) or (f"{filt} · {exptime:g} s" if exptime else filt)
        shown.append((jpg, f"{label} · {m.name}", label, filt))
    sections = [(h, [x[:3] for x in g]) for h, g in _by_band(shown, lambda x: x[3])]
    from skystack.target_summary import hours_minutes, master_integrations, primary_masters
    try:
        rows = master_integrations(ctx["paths"])
        primary = set(primary_masters([r["master"] for r in rows]))
        total = sum(r["hours"] or 0 for r in rows if r["master"] in primary)
    except Exception:
        total = 0
    _preview_grid(sections, f"{ctx['target']}: masters" + (f" · {hours_minutes(total)} total" if total else ""),
                  share_title=ctx["target"])


def _master_labels(paths) -> dict:
    """{master file name (lower case): 'H · 54 × 600 s · 09h00m'}."""
    from skystack.target_summary import integration_label, master_integrations
    try:
        rows = master_integrations(paths)
    except Exception:
        return {}
    return {Path(r["master"]).name.lower(): integration_label(r["filter"], r["n_frames"], r["exptime"], r["hours"],
                                                              r["approximate"]) for r in rows}


def _filter_labels(paths) -> dict:
    """{filter: its master's label}, for images made from a filter's master (continuum)."""
    from skystack.target_summary import integration_label, master_integrations, primary_masters
    try:
        rows = master_integrations(paths)
    except Exception:
        return {}
    primary = set(primary_masters([r["master"] for r in rows]))
    return {r["filter"]: integration_label(r["filter"], r["n_frames"], r["exptime"], r["hours"], r["approximate"])
            for r in rows if r["master"] in primary}


def _download_link(target_name: str, f: Path, kind: str) -> None:
    from skystack.triage_server import download_path

    if not _triage_server_up():
        st.caption(f"{f.name} · {_human_size(f.stat().st_size)}")
        return
    url = download_path(target_name, f.name, kind)
    if VISITOR.on_this_pc:
        url = f"http://127.0.0.1:{ACCESS.triage_port}{url}" + (f"?as={VISITOR.login}" if not VISITOR.local else "")
    st.markdown(f"[Download {f.name}]({url}) · {_human_size(f.stat().st_size)}")


def _star_removal_select(config: dict, key: str) -> str:
    from skystack.continuum import STAR_REMOVAL, STAR_REMOVAL_LABELS, settings

    options = list(STAR_REMOVAL)
    return st.selectbox("Star removal (for the starless continuum-subtracted masters)", options,
                        index=options.index(settings(config)["star_removal"]), format_func=STAR_REMOVAL_LABELS.get,
                        key=key, help="The starry subtraction is always made; this adds a starless one, "
                                      "using the weights and scale fitted on the starry images.")


def _prepare_select(config: dict, key: str) -> dict:
    """Colour-image preparation: autocrop and gradient removal (copies only; masters untouched)."""
    from skystack import color

    opts = color.prepare_settings(config)
    p1, p2 = st.columns(2)
    autocrop = p1.checkbox("Autocrop", value=opts["autocrop"], key=f"{key}_crop",
                           help="Crop to the area every channel covers, like WBPP's autocrop. Only the "
                                "colour images are cropped; the masters are not.")
    methods = list(color.GRADIENT_METHODS)
    gradient = p2.selectbox("Gradient removal", methods, index=methods.index(opts["gradient"]),
                            format_func=color.GRADIENT_LABELS.get, key=f"{key}_gradient",
                            help="On each linear channel before AutoIntegrate. GradientCorrection is built into "
                                 "PixInsight; GraXpert only while its process is still installed (without it, "
                                 "GradientCorrection is used instead)")
    keep_xisf = st.checkbox("Also keep the XISF", key=f"{key}_xisf",
                            value=bool((config.get("color_image", {}) or {}).get("keep_xisf", False)),
                            help="Off: only the JPEG is kept (and exported). On: the colour image is kept "
                                 "as XISF too, for further processing.")
    return dict(autocrop=autocrop, gradient=gradient, keep_xisf=keep_xisf)


def _combos_select(config: dict, channels: set, key: str) -> list:
    from skystack import color

    names = list(color.COMBINATIONS) if not channels else color.available_combinations(channels)
    default = color.resolve_combinations(config, channels) if channels else []
    return st.multiselect(
        "Combinations (one image each)", names, default=[d for d in default if d in names], key=key,
        help="Narrowband palettes SHO/HOS/HSO/OHS/HOO, Enhanced SHO (green at 80% for golden tones, a little "
             "contrast, saturation in the bright parts only), Foraxx (Paulo Foraxx's dynamic palette: SHO with SII, "
             "else HOO), broadband RGB/LRGB, and narrowband added into broadband, combined by SkyStack on the "
             "linear, continuum-subtracted channels: HaRGB/HaLRGB (Ha into R, and into the luminance layer with L), "
             "HaOIII-RGB/HaOIII-LRGB (Ha into R, OIII into B and partly G). Empty = auto: " + ", ".join(color.default_combinations(channels) or
                                                                        ["SHO or HOO", "(Ha)(L)RGB"]))


def render_continuum_previews(ctx):
    """Stretched previews of the continuum-subtracted masters, starless ones first."""
    from skystack import continuum as CS

    previews = CS.continuum_previews(ctx["paths"])
    if not previews:
        return
    missing = [f for f, jpg in previews.items() if jpg is None]
    if missing and st.button(f"Make previews ({len(missing)} missing)", key=f"mk_cs_prev_{ctx['target']}",
                             help="Small auto-stretched JPEGs in processed/continuum/previews/ (made after each run)"):
        with st.spinner("Making previews..."):
            CS.make_previews(ctx["paths"])
        st.rerun()
    from skystack.target_summary import master_filter_exposure

    labels = _filter_labels(ctx["paths"])
    for title, starless in (("Starless", True), ("Stars kept", False)):
        shown = []
        for f, jpg in previews.items():
            if jpg is None or f.stem.endswith("_starless") != starless:
                continue
            filt = master_filter_exposure(f)[0]
            label = (labels.get(filt) or filt) + (" · continuum-subtracted" + (", starless" if starless else ""))
            shown.append((jpg, f.name, label, filt))
        if not shown:
            continue
        st.markdown(f"*{title}*")
        sections = [(h, [x[:3] for x in g]) for h, g in _by_band(shown, lambda x: x[3])]
        _preview_grid(sections, f"{ctx['target']}: continuum, {title.lower()}", share_title=ctx["target"])


def render_color_image(ctx):
    """Continuum subtraction and AutoIntegrate colour images, on the Masters & export tab."""
    from skystack import color, jobs
    from skystack import continuum as CS

    paths, state, config = ctx["paths"], ctx["state"], ctx["config"]
    target_name, busy = ctx["target"], ctx["busy"]
    masters = color.color_masters(paths)
    cfg = config.get("color_image", {}) or {}

    st.markdown("**Continuum subtraction (NightPhotons PhotometricContinuumSubtraction)**")
    planned = CS.plan(masters, CS.settings(config)["broadband"])
    if not planned:
        st.caption(f"Needs Ha with R, or OIII with G and/or B (this target has: {', '.join(sorted(masters)) or 'none'}).")
    else:
        st.caption("Subtracts " + "; ".join(f"**{j['channel']} − {' + '.join(j['bb_channels'])}**" for j in planned)
                   + ". Several broadband channels are weighted into one continuum image from star photometry. "
                     "Writes linear `_contsub` (stars kept) and `_contsub_starless` masters to `processed/continuum/`; "
                     "the masters are not changed.")
    with st.expander("Settings", expanded=False):
        removal = _star_removal_select(config, f"cs_removal_{target_name}")
    if st.button("Run continuum subtraction", disabled=busy or not planned, key="pl_continuum"):
        _launch(jobs.pipeline_argv("continuum", target_name, star_removal=removal))
    last = state.get("continuum")
    if last:
        for r in last.get("results", []):
            if r.get("status") == "ok":
                w = ", ".join(f"{c} {x:.2f}" for c, x in zip(r.get("broadband", []), r.get("weights") or []))
                k = f"k = {r['scale']:.3f}" if r.get("scale") is not None else ""
                st.caption(f"SUCCESS {r['channel']}: {k}" + (f" · weights {w}" if w else "")
                           + (f" · {r['n_stars']} stars" if r.get("n_stars") else "")
                           + (f" · Warning: {r['warning']}" if r.get("warning") else ""))
            else:
                st.error(f"**FAIL** {r.get('channel')}: {r.get('error')}")
        st.caption(f"Last run: {last.get('completed')}")
    render_continuum_previews(ctx)
    for f in CS.continuum_files(paths):
        _download_link(target_name, f, "continuum")

    st.markdown("**Colour images (AutoIntegrate)**")
    installed = color.SCRIPT.exists()
    have = color.available_combinations(masters)
    if not have:
        st.caption(f"Needs R+G+B, or H+O / S+H+O masters (this target has: {', '.join(sorted(masters)) or 'none'}).")
    elif not installed:
        st.caption("AutoIntegrate isn't installed on this PC: run `python run_routine.py install-autointegrate`.")
    else:
        st.caption(f"One JPEG per combination with AutoIntegrate {color.VERSION}, from the masters (not changed). "
                   f"Possible here: {', '.join(have)}.")
    with st.expander("Settings", expanded=False):
        combos = _combos_select(config, set(masters), f"color_combos_{target_name}")
        s1, s2 = st.columns(2)
        rc = s1.checkbox("BlurXTerminator + NoiseXTerminator", value=bool(cfg.get("use_rc_astro", True)),
                         key=f"color_rc_{target_name}", help="Inside AutoIntegrate; retried without them if that fails")
        prep = _prepare_select(config, f"color_prep_{target_name}")
        use_cs = s2.checkbox("Continuum-subtracted narrowband for HaRGB & co",
                             value=bool(cfg.get("use_continuum", True)), key=f"color_cs_{target_name}",
                             help="Made first if missing or older than the masters. Off: AutoIntegrate "
                                  "subtracts the continuum itself.")
    if st.button("Make colour images", disabled=busy or not have or not installed, key="pl_color"):
        _launch(jobs.pipeline_argv("color", target_name, combos=combos, rc_astro=rc, continuum=use_cs,
                                   star_removal=removal, **prep))
    last = state.get("color")
    if last:
        for r in last.get("results", []):
            if r.get("status") == "ok":
                st.caption(f"SUCCESS {r['combination']}: RC-Astro {'on' if r.get('rc_astro') else 'off'}"
                           + (" · contrast/saturation finish" if r.get("finished") else "")
                           + (" · continuum-subtracted" if r.get("continuum_subtracted") else "")
                           + f" · {r.get('seconds', 0) // 60} min"
                           + (" · since removed" if r.get("jpg") and not Path(r["jpg"]).exists() else ""))
            elif r.get("status") == "skipped":
                st.caption(f"{r['combination']}: skipped ({r.get('error')})")
            else:
                st.error(f"**FAIL** {r['combination']}: {r.get('error')}")
        prep_info = last.get("prepare") or {}
        crop = prep_info.get("autocrop")
        st.caption(f"Last run: {last.get('completed')} · "
                   + (f"autocrop {crop[2] - crop[0]} x {crop[3] - crop[1]}" if crop else "no crop") + " · "
                   + f"gradient: {color.GRADIENT_LABELS.get(prep_info.get('gradient'), prep_info.get('gradient') or 'none')}")
    images = color.color_images(paths)
    owner = VISITOR.role == "owner"
    pending_key = f"color_remove_{target_name}"
    pending = st.session_state.get(pending_key)   # [names] awaiting confirmation
    if owner and pending:
        pending = [n for n in pending if n in {j.name for j in images}]
        st.warning(f"Delete {len(pending)} colour image(s) (the JPEG and any XISF)? "
                   + ", ".join(pending) + ". This can't be undone; make them again with Make colour images.")
        c1, c2 = st.columns(2)
        if c1.button("Delete", type="primary", key=f"{pending_key}_yes", disabled=not pending):
            gone = color.remove_images(paths, pending)
            st.session_state.pop(pending_key, None)
            st.toast(f"Removed {len(gone)} colour image(s)")
            st.rerun()
        if c2.button("Cancel", key=f"{pending_key}_no"):
            st.session_state.pop(pending_key, None)
            st.rerun()
    for row in range(0, len(images), 2):
        cols = st.columns(2)
        for col, jpg in zip(cols, images[row:row + 2]):
            with col:
                _preview_image(jpg, caption=jpg.name)
                _download_link(target_name, jpg, "color")
                if owner:
                    b1, b2 = st.columns(2)
                    if b1.button("Remove", key=f"color_rm_{target_name}_{jpg.name}", disabled=busy,
                                 help="Delete this colour image (JPEG and XISF)"):
                        st.session_state[pending_key] = [jpg.name]
                        st.rerun()
                    if len(images) > 1 and b2.button("Keep only this", key=f"color_keep_{target_name}_{jpg.name}",
                                                     disabled=busy, help="Delete every other colour image of this target"):
                        st.session_state[pending_key] = [j.name for j in images if j != jpg]
                        st.rerun()


def render_acp_section(ctx) -> None:
    """Coverage images for Astro Coverage Planner: push, replace, remove."""
    from skystack import acp_export, jobs

    config, target_name, busy = ctx["config"], ctx["target"], ctx["busy"]
    st.markdown("**Astro Coverage Planner (sky coverage)**")
    opts = acp_export.settings(config)
    folder = acp_export.target_dir(config, target_name)
    if folder is None:
        st.caption("Set `acp_export.dir` in config.yaml to the folder Astro Coverage Planner scans.")
        return
    st.caption(f"One file per filter in `{folder}`: the master cropped to its data and plate solved, saved as a "
               "small FITS with blank pixels and the header ACP reads (footprint, hours = EXPTIME × NCOMBINE, "
               "gear). The masters are not changed.")
    from skystack.filters import sort_key
    rows = sorted(acp_export.status(config, target_name), key=lambda r: sort_key(r["filter"]))
    there = acp_export.exported(config, target_name)
    if rows:
        st.dataframe(pd.DataFrame([{
            "Filter": r["filter"], "Master": Path(r["master"]).name, "Frames": r["n_frames"],
            "Status": r["state"], "Pushed": r["export"]["modified"].strftime("%Y-%m-%d %H:%M") if r["export"] else "",
            "Size": _human_size(r["export"]["size"]) if r["export"] else ""} for r in rows]),
            hide_index=True, width="stretch")
    else:
        st.caption("No masters to push yet.")
    stale = [r["filter"] for r in rows if r["state"] != "current"]
    with st.expander("Settings", expanded=False):
        pick = st.multiselect("Filters to push (empty = all)", [r["filter"] for r in rows], key=f"acp_f_{target_name}")
    b1, b2 = st.columns(2)
    # the filters chosen in Settings; else the new or out-of-date ones; else replace them all
    push = pick or stale
    label = (f"Push {', '.join(pick)}" if pick else f"Push {len(stale)} new or out of date" if stale
             else "Replace all")
    if b1.button(label, type="primary", disabled=busy or not rows, key=f"acp_push_{target_name}",
                 help="Writes (or replaces) the files. Runs as a job: about half a minute per master."):
        _launch(jobs.pipeline_argv("acp-export", target_name, acp_filters=push))
    if there:
        with b2.popover(f"Remove ({len(there)} file{'s' if len(there) != 1 else ''})",
                        disabled=VISITOR.role != "owner"):
            names = st.multiselect("Files", [e["name"] for e in there], default=[e["name"] for e in there],
                                   key=f"acp_rm_{target_name}")
            if st.button("Remove from the ACP folder", key=f"acp_rm_btn_{target_name}", disabled=not names):
                gone = acp_export.remove(config, target_name, names)
                st.session_state["flash"] = f"SUCCESS Removed {len(gone)} file(s) from {folder}"
                st.rerun()
    last = ctx["state"].get("acp_export")
    if last:
        for f in last.get("failed", []):
            st.error(f"**FAIL** {Path(f['master']).name}: {f['error']}")


def render_results_tab(ctx, after: dict):
    from skystack import color, jobs
    from skystack.postprocess import default_steps

    P, paths, state, config = ctx["P"], ctx["paths"], ctx["state"], ctx["config"]
    target_name, sessions, busy, presets = ctx["target"], ctx["sessions"], ctx["busy"], ctx["presets"]

    masters = P.stacked_masters(paths)
    processed = P.processed_masters(paths)
    render_downloads(ctx)

    st.markdown("**Post-processing**")
    steps_now = after["steps"] or default_steps(config)
    chosen = st.multiselect("Masters to post-process (leave empty for all)", [m.name for m in masters],
                            key=f"pl_post_masters_{target_name}", disabled=not masters)
    st.caption(f"Runs **{' → '.join(presets.get(s, {}).get('label', s) for s in steps_now)}** "
               "(steps from the Run pipeline tab, or the config defaults). The masters themselves are not changed.")
    if st.button("Run post-processing", disabled=busy or not masters, key="pl_post_run"):
        _launch(jobs.pipeline_argv("postprocess", target_name, steps=steps_now, masters=chosen))
    post = state.get("postprocess")
    if post:
        ok = sum(r.get("status") == "ok" for r in post.get("results", []))
        st.caption(f"Last post-processing ({' → '.join(post.get('steps', []))}): {ok} of "
                   f"{len(post.get('results', []))} masters OK · {post.get('completed')}")
        for r in post.get("results", []):
            if r.get("status") != "ok":
                st.error(f"**FAIL** {Path(r['input']).name}: {r.get('error')}")

    render_color_image(ctx)
    render_master_previews(ctx)

    render_acp_section(ctx)

    st.markdown("**Copy masters to Dropbox (personal processing)**")
    from skystack.target_summary import personal_share_dir
    share_dir = personal_share_dir(config)
    if share_dir is None:
        st.caption("Set `personal_share_dir` in config.yaml to enable this.")
    else:
        xisf = [m for m in masters if m.suffix.lower() == ".xisf"]
        st.caption(f"Copies the {len(xisf)} XISF masters as produced to `{share_dir / target_name}`, with "
                   f"`{target_name}_integration_summary.csv`. For data that isn't a client's.")
        with st.expander("Advanced: also copy frames", expanded=False):
            share_opts = render_export_contents(f"share_{target_name}", {}, False)
        if P.is_client_target(config, target_name):
            st.warning(f"{target_name} is a client target. Use the client "
                       "export for client data.")
        last = ctx["state"].get("share_masters")
        if last:
            st.caption(f"Last copy: {len(last.get('copied', []))} copied, {len(last.get('skipped', []))} "
                       f"already there ({last.get('n_raw', 0)} raw, {last.get('n_calibrated', 0)} calibrated "
                       f"frames, {last.get('n_calibration_masters', 0)} master flats/darks, "
                       f"{last.get('n_calibration_frames', 0)} raw flats/darks, {last.get('n_color', 0)} colour) · "
                       f"{last.get('completed')}")
        if st.button("Copy masters to Dropbox", disabled=busy or not xisf, key="pl_share_masters"):
            _launch_checked("pl_share", jobs.pipeline_argv("share-masters", target_name, **share_opts),
                            target_name, share_opts, share=True, what="copy")
        render_size_prompt("pl_share")

    st.markdown("**Client export**")
    export = state.get("export")
    if export:
        st.caption(f"Last export: `{export['zip']}` ({export.get('n_raw', 0)} raw frames, "
                   f"{export.get('n_calibrated', 0)} calibrated frames, "
                   f"{export.get('n_calibration_masters', 0)} calibration masters, "
                   f"{export.get('n_calibration_frames', 0)} raw flats/darks, "
                   + (f"{export['n_rejected']} rejected frames"
                      + (" (separate)" if export.get("separate_rejected") else "") + ", "
                      if export.get("n_rejected") else "") +
                   f"{export.get('n_processed', 0)} processed, {export.get('n_color', 0)} colour) · "
                   f"{export.get('completed')}"
                   + (f" · thumbnail `{Path(export['preview']).name}`" if export.get("preview") else ""))
    last_zip = Path(export["zip"]) if export and export.get("zip") else None
    from skystack import datasets as _datasets
    earlier = _datasets.superseded_datasets(paths)
    dataset = None
    if earlier:
        options = [None] + [d["id"] for d in earlier]
        labels = {d["id"]: _datasets.label(d) for d in earlier}
        dataset = st.selectbox(
            "Masters to export", options, key=f"zip_dataset_{target_name}",
            index=0 if masters else 1,
            format_func=lambda i: (f"Current masters ({len(masters)})" if masters else "Current masters (none)")
            if i is None else f"Earlier: {labels[i]}",
            help="An earlier set: the masters as they were before a re-stack (or a redo), from "
                 "master/superseded/, under their original names. 'Only frames kept in triage' then "
                 "means the frames those masters were stacked from. Colour images and corrected "
                 "masters are left out (they were made from the current masters).")
        last_ds = state.get("export_dataset")
        if last_ds:
            st.caption(f"Last earlier-dataset export: `{last_ds['zip']}` ({last_ds.get('label')}) · "
                       f"{last_ds.get('completed')}")
    with st.expander("Advanced: what goes in the zip", expanded=False):
        exp_cfg = config.get("client_export", {}) or {}
        zip_opts = render_export_contents(f"zip_{target_name}", exp_cfg, bool(exp_cfg.get("include_processed", True)),
                                          bool(exp_cfg.get("include_color", True)),
                                          color.color_images(paths))
    e1, e2 = st.columns(2)
    if e1.button("Export zip", disabled=busy or not (masters or dataset), key="pl_export_only"):
        if dataset:   # an earlier set: no colour images or thumbnail of the current masters
            zip_opts = {**zip_opts, "color_images": False, "preview": None, "dataset": dataset}
        _launch_checked("pl_zip", jobs.pipeline_argv("export", target_name, sessions, **zip_opts),
                        target_name, zip_opts, sessions)
    render_size_prompt("pl_zip")
    render_export_logs(target_name, busy)
    if e2.button(f"Add {len(processed)} corrected masters to the last zip", key="pl_add_processed",
                 disabled=busy or not (processed and last_zip),
                 help="Updates the last client zip in place, without re-exporting; files with the "
                      "same name are replaced"):
        _launch(jobs.pipeline_argv("add-processed", target_name))
    render_earlier_stacks(ctx)


def render_earlier_stacks(ctx) -> None:
    """The masters each re-stack set aside (master/superseded/): how many and how big, a
    per-target 'keep only the newest N after each stack', and Remove."""
    from skystack import datasets as _datasets

    P, paths, state, config, target = ctx["P"], ctx["paths"], ctx["state"], ctx["config"], ctx["target"]
    earlier = _datasets.superseded_datasets(paths)
    st.markdown("**Earlier stacks**")
    owner = VISITOR.role == "owner"
    size = sum(p.stat().st_size for p in _datasets._stray_files(paths))
    st.caption((f"{len(earlier)} earlier stack(s) in `master/superseded/`, {size / 1e9:.1f} GB. "
                if earlier else "No earlier stacks: each re-stack sets the masters it replaces aside here. ")
               + "Removing them keeps the current masters, the frames, and the stack logs (which frames "
                 "made each master), so any of them can be stacked again; a removed set can no longer "
                 "be exported as an earlier dataset. Zips already exported are not touched.")

    cfg_keep = (config.get("stacking", {}) or {}).get("keep_superseded")
    choices = ["default", "all", 0, 1, 2, 3, 5]
    now = state.get("keep_superseded", "default")
    now = "all" if now is None else now
    if now not in choices:
        choices.append(now)
    names = {"default": f"Default ({'keep all' if cfg_keep is None else f'keep the newest {cfg_keep}'})",
             "all": "Keep them all", 0: "Remove them all (keep only the current stack)"}
    pick = st.selectbox("After each stack of this target", choices, index=choices.index(now),
                        key=f"keep_sup_{target}", disabled=not owner,
                        format_func=lambda v: names.get(v, f"Keep the newest {v}"),
                        help="For an ongoing project re-stacked after every session. Default: "
                             "stacking.keep_superseded in config.yaml. "
                             + ("Removed stacks go to the Recycle Bin."
                                if not (config.get("stacking", {}) or {}).get("remove_superseded_permanently")
                                else "Removed stacks are deleted permanently (stacking.remove_superseded_permanently)."))
    if owner and pick != now:
        fresh = P.load_state(paths)
        if pick == "default":
            fresh.pop("keep_superseded", None)
        else:
            fresh["keep_superseded"] = None if pick == "all" else int(pick)
        P.save_state(paths, fresh)
        st.rerun()
    if not earlier:
        return

    labels = {d["id"]: _datasets.label(d) for d in earlier}
    with st.expander(f"Remove earlier stacks ({len(earlier)})", expanded=False):
        how = st.radio("Remove", ["all but the newest", "the ones I pick"], horizontal=True, key=f"rm_how_{target}")
        ids, keep = None, None
        if how == "the ones I pick":
            ids = st.multiselect("Earlier stacks", [d["id"] for d in earlier], key=f"rm_ids_{target}",
                                 format_func=lambda i: labels[i])
        else:
            keep = int(st.number_input("Keep the newest", 0, len(earlier), 0, key=f"rm_keep_{target}"))
        plan = _datasets.removal_plan(paths, ids=ids or [], keep=None) if ids is not None             else _datasets.removal_plan(paths, keep=keep)
        for d in plan["datasets"]:
            st.caption("✕ " + labels[d["id"]])
        permanent = st.checkbox("Delete permanently (skip the Recycle Bin, frees the space now)",
                                key=f"rm_perm_{target}", disabled=not owner)
        busy = ctx["busy"]
        if st.button(f"Remove {len(plan['datasets'])} earlier stack(s): {len(plan['files'])} files, "
                     f"{plan['bytes'] / 1e9:.1f} GB", key=f"rm_go_{target}", type="primary",
                     disabled=not (owner and plan["files"]) or busy,
                     help=("Only the owner can remove stacks" if not owner else
                           "Wait for the running job to finish" if busy else
                           "Logged in LOGS/removed_stacks.json")):
            try:
                done = _datasets.remove(paths, ids=ids, keep=keep, by=VISITOR.login or "owner", permanent=permanent)
            except Exception as e:
                st.error(f"Could not remove: {e}")
            else:
                st.toast(f"Removed {done['removed']} files ({done['bytes'] / 1e9:.1f} GB)")
                st.rerun()


@st.cache_data(ttl=20, show_spinner=False)
def _filter_summary(config_items: tuple, target: str) -> list:
    from skystack.target_summary import per_filter_summary
    return per_filter_summary(dict(config_items), target)


def _config_key(config: dict) -> tuple:
    return tuple(sorted((k, str(v)) for k, v in config.items() if isinstance(v, (str, int, float))))


def ctx_summary_frame(config: dict, target_name: str) -> pd.DataFrame:
    """Per filter, plus a total row."""
    rows = _filter_summary(_config_key(config), target_name)
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    from skystack.client_export import format_hours

    text = ("Filter", "Exposure", "Integration", "Total integration", "_hours")
    total = {c: (df[c].sum() if c not in text else "") for c in df.columns}
    hours = df["_hours"].dropna() if "_hours" in df else pd.Series(dtype=float)
    total.update({"Filter": "All", "Exposure": "", "Integration": "",
                  "Total integration": format_hours(float(hours.sum())) if len(hours) else None})
    return pd.concat([df, pd.DataFrame([total])], ignore_index=True).drop(columns=["_hours"], errors="ignore")


def summary_totals(config: dict, target_name: str) -> dict:
    keys = ("Lights", "Calibrated", "Registered", "Waiting for triage", "Kept", "Rejected")
    rows = _filter_summary(_config_key(config), target_name)
    return {k: sum(int(r.get(k) or 0) for r in rows) for k in keys}


def render_client_control(config: dict, target_name: str, paths, key: str) -> None:
    """Client or SkyShare target, whose (a client target's client), and for the owner: converting
    it (a confirmed job that moves the target's folder between Data/ and Client Data/ and
    rewrites the paths stored about it), setting its client, and renaming it (also a job)."""
    from skystack import clients, jobs, layout
    from skystack import pipeline as P

    client = P.is_client_target(config, target_name)
    if paths.legacy:
        st.caption(("Client target" if client else "SkyShare target") + " (client_export.client_targets). "
                   "Converting needs the data_root layout (`run_routine.py migrate-layout`).")
        return
    waiting = [j for j in jobs.list_jobs(target=target_name)
               if j.get("argv", [""])[0] in ("move-target", "rename-target")
               and j.get("status") in ("queued", "running", "awaiting_approval")]
    who = clients.client_of(config, target_name, client_target=client)
    owner = VISITOR.role == "owner"
    c1, c2, c3, c4 = st.columns([4, 2, 2, 2]) if owner else (*st.columns([3, 2]), None, None)
    kind = (("**Client target** for **" + who + "**") if who else "**Client target** (client not set)") if client         else "**SkyShare target**"
    c1.markdown(f"{kind} · `{paths.root.parent.name}/{target_name}`")
    if waiting:
        what = "Moving" if waiting[0]["argv"][0] == "move-target" else "Renaming"
        c2.caption(f"{what}: the job is " + waiting[0]["status"] + ".")
        return
    in_client_folder = paths.root.parent.name == layout.CLIENT_DATA
    if layout.named_for_client(target_name) and in_client_folder:
        c2.caption("Named “<target> for <client>”: always a client target.")
        if not owner:
            return
    elif not owner:
        return
    else:
        to = "SkyShare target" if in_client_folder else "client target"
        with c2.popover(f"Convert to {to}", width="stretch"):
            dest = "Data" if in_client_folder else "Client Data"
            st.markdown(f"Moves **{target_name}** with all its files to `{dest}/{target_name}`: lights, calibrated "
                        "frames, WORK, triage, masters, processed images and logs. Stored paths (target state, triage "
                        "pages and decisions, calibration log, skystack.db) are updated to match, and new lights from "
                        f"Dropbox go to the new folder. It runs as a job, after any job already running, and can be "
                        "converted back the same way.")
            if st.button(f"Move to {dest}", type="primary", key=f"{key}_confirm_{target_name}"):
                _launch(jobs.pipeline_argv("move-target", target_name, client=not in_client_folder))
                st.cache_data.clear()
                st.rerun()
    if client:
        with c3.popover("Set client", width="stretch"):
            render_set_client(config, target_name, who, key)
    with c4.popover("Rename", width="stretch"):
        render_rename_target(config, target_name, key)


def render_set_client(config: dict, target_name: str, who, key: str) -> None:
    from skystack import clients

    known = clients.known(config, CLIENT_TARGETS)
    NEW, NONE = "New client…", "No client"
    choices = [*known, NEW, NONE]
    pick = st.selectbox("Client", choices, index=choices.index(who) if who in known else (len(known) if not who
                                                                                           else 0),
                        key=f"{key}_client_pick_{target_name}",
                        help="Groups this target with the client's other targets in the target list")
    name = st.text_input("New client's name", key=f"{key}_client_new_{target_name}") if pick == NEW else         ("" if pick == NONE else pick)
    if clients.named_client(target_name):
        st.caption(f"Its name says it's {clients.named_client(target_name)}'s; what's set here comes first.")
    if st.button("Save", type="primary", key=f"{key}_client_save_{target_name}",
                 disabled=(pick == NEW and not clients.clean(name)) or clients.clean(name) == (who or "")):
        clients.set_client(config, target_name, name or None, by=VISITOR.login)
        st.rerun()


def render_rename_target(config: dict, target_name: str, key: str) -> None:
    from skystack import jobs, rename_target

    new = st.text_input("New name", value=target_name, key=f"{key}_rename_{target_name}")
    problem = None
    try:
        cleaned = rename_target.check_name(config, target_name, new)
    except ValueError as e:
        cleaned, problem = None, str(e)
    except Exception as e:   # no data_root, ...
        cleaned, problem = None, str(e)
    if problem and new.strip() != target_name:
        st.warning(problem)
    before = rename_target.former_names(config, target_name)
    st.caption("Renames its folder and updates everything that records it (target state, triage pages and "
               "decisions, skystack.db, job history, export logs, its client). N.I.N.A. can keep using the old "
               "name: new lights sent under it go to this target. Its folder in the Dropbox CLIENT DATA keeps the "
               "old name; exports from now on use the new one. Runs as a job, after any job already running."
               + (f" Earlier names: {', '.join(before)}." if before else ""))
    if st.button("Rename", type="primary", key=f"{key}_rename_go_{target_name}", disabled=cleaned is None):
        _launch(jobs.pipeline_argv("rename-target", target_name, new_name=cleaned))
        st.cache_data.clear()
        st.rerun()


@st.cache_data(ttl=60, show_spinner=False)
def _work_status(config_items: tuple, target: str) -> dict:
    from skystack import ledger
    from skystack import pipeline as P
    return ledger.work_status(P.TargetPaths.from_config(dict(config_items), target))


def _calibration_skipped(calibrated_dir: str) -> list:
    import calibrate_images
    return calibrate_images.load_skipped(Path(calibrated_dir)).get("skipped", [])


def _flat_label(path) -> str:
    """A master flat's name; a target's variant (skystack/flat_darks.py) says which."""
    if not path:
        return "—"
    p = Path(path)
    return {"WITH_DARK": f"{p.name} (variant: with dark)", "NO_DARK": f"{p.name} (variant: no dark)"}.get(
        p.parent.name, p.name)


def render_flat_darks_setting(ctx) -> None:
    """Details: whether this target's master flats have a dark subtracted ("dark flats")."""
    from skystack import flat_darks

    P, paths, config, target = ctx["P"], ctx["paths"], ctx["config"], ctx["target"]
    try:
        g = flat_darks.global_mode(config)
    except ValueError as e:
        st.error(f"**FAIL** {e}")
        return
    now = flat_darks.target_choice(ctx["state"])
    names = {"default": f"Default (flats_use_darks: {g})",
             "yes": "Yes: subtract the matching master dark from the flats",
             "no": "No: flats without a dark subtracted (e.g. the client asked)"}
    owner = VISITOR.role == "owner"
    with st.container(border=True):
        pick = st.radio("Dark flats for this target's master flats", list(names), index=list(names).index(now),
                        format_func=names.get, key=f"flat_darks_{target}", disabled=not owner,
                        help="Master flats are shared by all targets and made as flats_use_darks in config.yaml "
                             "says. When this target wants the other kind, calibration makes a variant of the "
                             "master flat from the same raw flats (once; in MASTERS/FLAT/WITH_DARK or NO_DARK) "
                             "and uses it for this target only. A dark is a short master dark in MASTERS/DARK "
                             "at the flats' exposure, gain and offset.")
        if owner and pick != now:
            fresh = P.load_state(paths)
            if pick == "default":
                fresh.pop("flats_use_darks", None)
            else:
                fresh["flats_use_darks"] = pick
            P.save_state(paths, fresh)
            st.session_state[f"flat_darks_changed_{target}"] = True
            st.rerun()
        if st.session_state.get(f"flat_darks_changed_{target}"):
            st.info("New lights are calibrated this way from now on. To apply it to lights calibrated already, "
                    "run the **calibrate** stage with **Redo frames already done** (Run pipeline > Run a single "
                    "stage), then measure, register, triage and restack.")


def _calibration_rows(log: dict) -> list:
    rows = []
    for night, by_filter in log.items():
        if not isinstance(by_filter, dict):
            continue
        for filt, by_expt in by_filter.items():
            for expt, e in (by_expt.items() if isinstance(by_expt, dict) else []):
                if not isinstance(e, dict):
                    continue
                for part in [e, *(e.get("other masters") or [])]:   # other: chosen by hand for some
                    rows.append({
                        "Night": night, "Filter": filt, "Exposure (s)": float(expt),
                        "Calibrated": part.get("num calibrated", 0), "Failed": len(part.get("failed lights") or []),
                        "Flat master": _flat_label(part.get("flat_master")),
                        "Dark master": Path(part["dark_master"]).name if part.get("dark_master") else "—",
                    })
    from skystack.filters import sort_key
    return sorted(rows, key=lambda r: (pd.to_datetime(r["Night"], format="%d-%m-%Y", errors="coerce"),
                                       sort_key(r["Filter"]), r["Exposure (s)"]))


def render_calibration_log(ctx) -> None:
    """Details > Calibration log: per night/filter/exposure, which masters were used and how
    many lights were calibrated -- and the lights that weren't, with what the library has nearby."""
    import json

    import calibrate_images

    cal_dir = Path(ctx["paths"].calibrated_dir)
    log_path = cal_dir / "calibration_log.json"
    try:
        log = json.loads(log_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        log = {}
    rows = _calibration_rows(log)
    skipped_info = calibrate_images.load_skipped(cal_dir)
    skipped = skipped_info.get("skipped", [])
    failed = [f for by_filter in log.values() if isinstance(by_filter, dict)
              for by_expt in by_filter.values() if isinstance(by_expt, dict)
              for e in by_expt.values() if isinstance(e, dict)
              for part in [e, *(e.get("other masters") or [])]
              for f in (part.get("failed lights") or [])]
    problems = bool(skipped or failed or calibrate_images.load_no_dark(cal_dir))
    title = (f"Calibration log: {sum(r['Calibrated'] for r in rows)} calibrated"
             + (f", {len(skipped)} skipped" if skipped else "") + (f", {len(failed)} failed" if failed else ""))
    with st.expander(title, expanded=problems):
        if skipped:
            st.error(f"**{len(skipped)} light frame(s) weren't calibrated** (checked "
                     f"{str(skipped_info.get('checked', '?')).replace('T', ' ')}). Add the missing masters, "
                     "then run Calibrate again.")
            st.dataframe(pd.DataFrame([{
                "Lights": g["lights"], "Missing": g["need"], "Night": g["night"], "Filter": g["filter"],
                "Exposure (s)": g["exptime"], "Gain": g["gain"], "Offset": g["offset"],
                "In the library": g["closest"], "Example": g["example"],
            } for g in calibrate_images.skipped_groups(skipped)]), hide_index=True, width="stretch")
            dark_only = [e for e in skipped if e.get("need") == "dark"]
            if dark_only:
                todo = _sessions_of(ctx["paths"], dark_only)
                st.markdown(f"**{len(dark_only)}** of them have a master flat and only lack a master dark.")
                if st.button(f"Calibrate the {len(dark_only)} without a dark", key=f"cal_no_dark_{ctx['target']}",
                             disabled=not todo, help=NO_DARK_HELP):
                    from skystack import jobs
                    _launch(jobs.pipeline_argv("calibrate", ctx["target"], todo, no_dark=True))
                st.caption("Their stacks are flagged as not fully calibrated until they're recalibrated with a "
                           "dark and restacked.")
        no_dark = calibrate_images.load_no_dark(cal_dir)
        if no_dark:
            st.warning(f"**{len(no_dark)} light(s) were calibrated without a master dark** (flat only). "
                       "Calibrate recalibrates them once a matching master dark is in the library.")
            st.dataframe(pd.DataFrame([{
                "Light": Path(e.get("light") or k).name, "Night": e.get("night"), "Filter": e.get("filter"),
                "Exposure (s)": e.get("exptime"), "Gain": e.get("gain"), "Offset": e.get("offset"),
                "Set temp": e.get("temp"), "In the library": e.get("closest"),
            } for k, e in sorted(no_dark.items())]), hide_index=True, width="stretch")
        if not rows:
            st.caption(f"No calibration log yet (`{log_path}`).")
        else:
            st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch",
                         column_config={"Exposure (s)": st.column_config.NumberColumn(format="%.1f")})
            masters = sorted({r[k] for r in rows for k in ("Flat master", "Dark master") if r[k] != "—"})
            st.caption(f"{len(rows)} night/filter/exposure group(s) · {len(masters)} master(s) used · `{log_path}`")
        if failed:
            with st.expander(f"{len(failed)} light(s) PixInsight produced no output for", expanded=False):
                st.code("\n".join(failed), language=None)
        plots = sorted((cal_dir / "summary_plots").glob("*.png")) if (cal_dir / "summary_plots").exists() else []
        if plots and st.toggle("Show summary plots", key=f"cal_plots_{ctx['target']}"):
            for p in plots:
                _preview_image(p, caption=p.name)


def _calibrate_images():
    """calibrate_images, reloaded if this dashboard process imported it before it had the
    hand-picking helpers (Streamlit reruns this file but keeps modules it imported)."""
    import importlib

    import calibrate_images
    if not hasattr(calibrate_images, "master_candidates"):
        calibrate_images = importlib.reload(calibrate_images)
    return calibrate_images


@st.cache_data(ttl=900, show_spinner="Reading the light headers…")
def _light_table(config_items: tuple, target: str, session: str) -> list:
    return _calibrate_images().light_table(target, session or None)


@st.cache_data(ttl=300, show_spinner=False)
def _master_candidates(kind: str, lights: tuple) -> list:
    return _calibrate_images().master_candidates(kind, [dict(l) for l in lights])


def _candidate_label(m: dict, kind: str) -> str:
    when = f"{m['date']}" + (f" ({m['days']:+d} d)" if m.get("days") is not None else "")
    bits = [m["name"], when]
    if kind == "flat" and m.get("rot") is not None:
        bits.append(f"rot {m['rot']:.1f}°")
    if kind == "dark" and m.get("temp") is not None:
        bits.append(f"{m['temp']:.0f} °C")
    bits.append(f"gain {m.get('gain')} / offset {m.get('offset')}" + ("" if m["settings_match"] else " ⚠ differs"))
    return " · ".join(bits)


def _master_choice(kind: str, lights: list, key: str):
    """Selectbox for one master type: KEEP, AUTO, NONE or a master path."""
    from skystack import calibration_overrides as ovr

    what = "filter" if kind == "flat" else "exposure"
    distinct = {str(l.get("filter")).upper() if kind == "flat" else l.get("exptime") for l in lights}
    fixed = [("Leave as it is", ovr.KEEP), ("Automatic match", ovr.AUTO), (f"No {kind}", ovr.NONE)]
    if len(distinct) > 1:
        st.selectbox(f"Master {kind}", [f[0] for f in fixed[:1]], key=key + "_multi", disabled=True,
                     help=f"The selected lights have more than one {what}: select one {what} to pick a {kind}.")
        return ovr.KEEP
    cands = _master_candidates(kind, tuple(tuple(sorted(l.items())) for l in lights)) if lights else []
    labels = [f[0] for f in fixed] + [_candidate_label(m, kind) for m in cands]
    values = [f[1] for f in fixed] + [m["path"] for m in cands]
    i = st.selectbox(f"Master {kind}", range(len(labels)), format_func=lambda i: labels[i], key=key,
                     help=("Flats of this filter within 60 days" if kind == "flat" else "Darks of this exposure")
                          + ", nearest night first. ⚠: gain/offset differ from the lights'.")
    return values[i]


def render_meridian(shown: list, flips: dict, key: str) -> list:
    """Where the target crossed the meridian in these lights: a caption per night and an
    altitude chart. Returns (lights before the flip, lights from the flip on) of those shown."""
    import altair as alt

    nights = sorted({r.get("night") for r in shown if r.get("night")})
    before, after, notes = [], [], []
    for night in nights:
        f = flips.get(night) or {}
        start = f.get("flip_time") or f.get("peak_time")
        if f.get("peak_time"):
            notes.append(f"night of {night}: highest altitude {f['peak_alt']:.1f}° at {f['peak_time'][11:16]}")
        if f.get("flip_time"):
            notes.append(f"pier side {f['sides'][0]} → {f['sides'][1]} from {f['flip_time'][11:16]}")
        if not f.get("peak_time") and not f.get("flip_time"):
            notes.append(f"night of {night}: no meridian crossing in these frames")
        if start:
            night_rows = [r for r in shown if r.get("night") == night and r.get("taken")]
            before += [r["light"] for r in night_rows if r["taken"] < start]
            after += [r["light"] for r in night_rows if r["taken"] >= start]
    if notes:
        st.caption("**Meridian:** " + "; ".join(notes) + ".")
    pts = pd.DataFrame([{"Taken": pd.Timestamp(r["taken"]), "Altitude": r["altitude"],
                         "Pier side": r.get("pier") or "?", "Light": r["name"], "Rotation": r.get("rotation")}
                        for r in shown if r.get("taken") and r.get("altitude") is not None])
    if not pts.empty:
        base = alt.Chart(pts).mark_circle(size=40).encode(
            x=alt.X("Taken:T", title=None), y=alt.Y("Altitude:Q", scale=alt.Scale(zero=False), title="Altitude (°)"),
            color="Pier side:N", tooltip=["Light", alt.Tooltip("Taken:T", format="%H:%M:%S"), "Altitude",
                                          "Pier side", "Rotation"])
        marks = pd.DataFrame([{"Taken": pd.Timestamp(f[k]), "What": label}
                              for f in flips.values() for k, label in (("peak_time", "highest altitude"),
                                                                       ("flip_time", "pier flip"))
                              if f.get(k) and f.get(k)[:10] in {str(t)[:10] for t in pts["Taken"]}])
        layers = base
        if not marks.empty:
            layers = base + alt.Chart(marks).mark_rule(strokeDash=[4, 3]).encode(
                x="Taken:T", color=alt.value("#888"), tooltip=["What", alt.Tooltip("Taken:T", format="%H:%M")])
        st.altair_chart(layers.properties(height=180), width="stretch", key=f"cov_chart_{key}")
    return before, after


def render_header_edit(ctx, chosen: list, cal_dir: Path, may_edit: bool) -> None:
    """Or: change a FITS keyword (usually the rotation) of the selected raw lights, so the
    automatic match picks the right masters. Undoable; the lights are recalibrated."""
    from skystack import header_edit, jobs

    ci = _calibrate_images()

    keys = {"Rotation": ci.HEADER_ROTATION_KEY, "Filter": ci.HEADER_FILTER_KEY, "Gain": ci.HEADER_GAIN_KEY,
            "Offset": ci.HEADER_OFFSET_KEY, "Exposure": ci.HEADER_EXPTIME_KEY,
            "Temperature": ci.HEADER_TEMPERATURE_KEY}
    keys = {k: v for k, v in keys.items() if v}
    light_root = Path(ctx["paths"].light_dir)
    changes = {r["light"]: header_edit.changed_keys(light_root, r) for r in chosen}
    already = [r for r in chosen if changes[r["light"]]]
    with st.container(border=True):
        st.markdown("**…or change their FITS header**")
        st.caption("E.g. set the rotation of the lights taken after the camera got knocked to the rotation of "
                   "the flats that fit them; the automatic match then picks those flats. The raw files are "
                   "changed (a HISTORY card notes it). Every change is logged for good in "
                   f"`{header_edit.log_path(light_root)}`, which keeps the true values: undo puts them back.")
        h1, h2, h3 = st.columns([1, 1, 2])
        label = h1.selectbox("Keyword", [*keys, "Other…"], key=f"hed_key_{ctx['target']}")
        key = keys.get(label) or h1.text_input("FITS keyword", key=f"hed_other_{ctx['target']}").strip().upper()
        current = sorted({str(r.get({"Rotation": "rotation", "Filter": "filter", "Gain": "gain", "Offset": "offset",
                                     "Exposure": "exptime", "Temperature": "temp"}.get(label, ""), "?"))
                          for r in chosen}) if label in keys else []
        value = h2.text_input("New value", key=f"hed_val_{ctx['target']}",
                              help="Now: " + ", ".join(current) if current else None)
        if label == "Rotation" and chosen:
            flats = _master_candidates("flat", tuple(tuple(sorted(l.items())) for l in chosen)) \
                if len({str(r.get("filter")) for r in chosen}) == 1 else []
            rots = sorted({f"{m['rot']:.2f}" for m in flats if m.get("rot") is not None})
            h3.caption("Rotation of the flats near these nights: " + (", ".join(rots) if rots else "—"))
        busy = jobs.running_job() is not None
        b1, b2 = st.columns(2)
        if b1.button(f"Set {key or 'keyword'} = {value or '…'} on {len(chosen)} light(s)",
                     key=f"hed_go_{ctx['target']}",
                     disabled=not (may_edit and chosen and key and value.strip()) or busy,
                     help="Wait for the running job to finish" if busy else
                     (None if may_edit else "Only the owner can change headers")):
            try:
                r = header_edit.set_keyword(light_root, cal_dir, chosen, key, header_edit.parse_value(value),
                                            by=VISITOR.login)
            except ValueError as e:
                st.error(str(e))
            else:
                _light_table.clear()
                msg = f"{r['changed']} header(s) changed" + (f", {r['unchanged']} had it already" if r["unchanged"]
                                                             else "")
                if r["failed"]:
                    st.error(msg + f"; {len(r['failed'])} failed, e.g. {Path(r['failed'][0][0]).name}: "
                             f"{r['failed'][0][1]}")
                else:
                    st.toast(msg)
                    st.rerun()
        if already and b2.button(f"Restore the true header on {len(already)} selected light(s)",
                                 key=f"hed_undo_{ctx['target']}", disabled=not may_edit or busy):
            r = header_edit.undo(light_root, cal_dir, already, by=VISITOR.login)
            _light_table.clear()
            st.toast(f"{r['restored']} keyword(s) put back")
            st.rerun()
        if already:
            st.caption(f"{len(already)} selected light(s) have header changes (true → now): " + "; ".join(sorted({
                f"{k} {true} → {now}" for r in already for k, (true, now) in changes[r["light"]].items()}))[:300])


def render_calibration_overrides(ctx) -> None:
    """Details > Choose calibration frames by hand: pick the master flat/dark for a set of
    lights of one night and filter, e.g. after the camera rotation changed mid-night."""
    from skystack import calibration_overrides as ovr
    from skystack import jobs

    config, target, paths = ctx["config"], ctx["target"], ctx["paths"]
    cal_dir = Path(paths.calibrated_dir)
    overrides = ovr.load(cal_dir)
    waiting = ovr.pending(overrides)
    title = "Choose calibration frames by hand / edit FITS headers" + (
        f" ({len(overrides)} light(s) set, {len(waiting)} waiting for recalibration)" if overrides else "")
    with st.expander(title, expanded=bool(waiting)):
        st.caption("For lights the automatic match gets wrong, e.g. the camera rotation changed after a meridian "
                   "flip (camera knocked the pier) so the evening's flat no longer fits. Lights you change are "
                   "recalibrated by the next Calibrate run, then measured, registered and triaged again.")
        if not Path(paths.light_dir).exists():
            st.caption(f"No lights in `{paths.light_dir}`.")
            return
        sessions = _session_folders(str(paths.light_dir))
        c1, c2, c3 = st.columns([2, 2, 1])
        session = c1.selectbox("Session folder", sessions or [""], index=max(len(sessions) - 1, 0),
                               key=f"cov_session_{target}", format_func=lambda s: s or "(all lights)")
        if c3.button("Reload", key=f"cov_reload_{target}", help="Read the headers and master library again"):
            _light_table.clear()
            _master_candidates.clear()
        rows = _light_table(_config_key(config), target, session)
        if not rows:
            st.caption("No readable lights in this session folder.")
            return
        filters = sorted({str(r["filter"]) for r in rows})
        filt = c2.selectbox("Filter", [*filters, "All filters"], key=f"cov_filter_{target}_{session}")
        shown = sorted((r for r in rows if filt == "All filters" or str(r["filter"]) == filt),
                       key=lambda r: r["taken"] or "")

        sel_key, ver_key = f"cov_sel_{target}", f"cov_ver_{target}"
        sel = st.session_state.setdefault(sel_key, set())
        st.session_state.setdefault(ver_key, 0)

        def _set(keys):
            st.session_state[sel_key] = set(keys)
            st.session_state[ver_key] += 1

        flips = _calibrate_images().meridian_flips(rows)   # per night, over every filter
        peaks = {f["peak"] for f in flips.values() if f["peak"]}
        flip_at = {f["flip"] for f in flips.values() if f["flip"]}
        pre_flip, flip_lights = render_meridian(shown, flips, f"{target}_{session}_{filt}")

        times = [r["taken"] or r["name"] for r in shown]
        if len(times) > 1:
            lo, hi = st.select_slider("Taken from … to …", options=times, value=(times[0], times[-1]),
                                      key=f"cov_range_{target}_{session}_{filt}",
                                      format_func=lambda t: t[5:] if t and t[:2] == "20" else t)
        else:
            lo = hi = times[0]
        in_range = [r["light"] for r, t in zip(shown, times) if lo <= t <= hi]
        b1, b2, b3, b4, b5, b6 = st.columns(6)
        b1.button(f"Select these {len(in_range)}", key=f"cov_rng_{target}", on_click=_set, args=(in_range,),
                  help="Select the lights taken in the range above (replaces the selection)")
        b5.button(f"Select before the meridian ({len(pre_flip)})", key=f"cov_preflip_{target}", on_click=_set,
                  args=(pre_flip,), disabled=not pre_flip,
                  help="The lights taken before the meridian flip (pier side change, else the highest altitude)")
        b6.button(f"Select after the meridian ({len(flip_lights)})", key=f"cov_flip_{target}", on_click=_set,
                  args=(flip_lights,), disabled=not flip_lights,
                  help="The lights taken from the meridian flip on (pier side change, else the highest altitude)")
        b2.button("Select all shown", key=f"cov_all_{target}", on_click=_set, args=([r["light"] for r in shown],))
        b3.button("Clear selection", key=f"cov_clr_{target}", on_click=_set, args=([],))
        b4.button("Select those set by hand", key=f"cov_set_{target}", on_click=_set,
                  args=([r["light"] for r in shown if ovr.for_light(overrides, r["light"], r["date_obs"])],))

        def _status(e):
            if not e:
                return ""
            return "waiting for recalibration" if not e.get("applied") else f"applied {e['applied'][:16]}"

        table = []
        for r in shown:
            e = ovr.for_light(overrides, r["light"], r["date_obs"])
            table.append({
                "Use": r["light"] in sel, "Taken": r["taken"], "Light": r["name"],
                "Exposure (s)": r["exptime"], "Rotation": r["rotation"],
                "Altitude": r.get("altitude"), "Pier side": r.get("pier") or "",
                "Meridian": ("⇄ flip (first on new side)" if r["light"] in flip_at else "")
                            + (" · " if r["light"] in flip_at and r["light"] in peaks else "")
                            + ("▲ highest altitude" if r["light"] in peaks else ""),
                "Automatic flat": Path(r["auto_flat"]).name if r["auto_flat"] else "— none —",
                "Automatic dark": Path(r["auto_dark"]).name if r["auto_dark"] else "— none —",
                "Flat by hand": ovr.describe(e.get("flat")) if e and "flat" in e else "",
                "Dark by hand": ovr.describe(e.get("dark")) if e and "dark" in e else "",
                "Status": _status(e),
            })
        edited = st.data_editor(
            pd.DataFrame(table), hide_index=True, width="stretch", disabled=[c for c in table[0] if c != "Use"],
            key=f"cov_ed_{target}_{session}_{filt}_{st.session_state[ver_key]}",
            column_config={"Use": st.column_config.CheckboxColumn(width="small"),
                           "Rotation": st.column_config.NumberColumn(format="%.1f°"),
                           "Altitude": st.column_config.NumberColumn(format="%.1f°")})
        visible = {r["light"] for r in shown}
        sel = (sel - visible) | {r["light"] for r, use in zip(shown, edited["Use"]) if use}
        st.session_state[sel_key] = sel
        chosen = [r for r in rows if r["light"] in sel]
        hidden = len(sel - visible)
        rotations = sorted({f'{r["rotation"]:.1f}°' for r in chosen if r["rotation"] is not None})
        st.caption(f"**{len(chosen)}** light(s) selected" + (f" ({hidden} not shown here)" if hidden else "")
                   + (" · rotation " + ", ".join(rotations) if rotations else ""))

        may_edit = VISITOR.role == "owner"
        if chosen:
            m1, m2 = st.columns(2)
            with m1:
                flat = _master_choice("flat", chosen, f"cov_flat_{target}")
            with m2:
                dark = _master_choice("dark", chosen, f"cov_dark_{target}")
            if st.button(f"Use for the {len(chosen)} selected light(s)", key=f"cov_apply_{target}", type="primary",
                         disabled=not may_edit or (flat == ovr.KEEP and dark == ovr.KEEP),
                         help=None if may_edit else "Only the owner can change calibration choices"):
                n = ovr.set_masters(cal_dir, chosen, flat=flat, dark=dark, by=VISITOR.login)
                st.toast(f"{n} light(s) changed; they're recalibrated by the next Calibrate run"
                         if n else "Nothing changed")
                st.rerun()
        else:
            st.caption("Tick lights in the table (or use the Select buttons) to choose their masters or edit "
                       "their FITS header.")
        render_header_edit(ctx, chosen, cal_dir, may_edit)

        if waiting:
            light_root = Path(paths.light_dir)

            def _session_of(e):
                try:
                    rel = Path(e["light"]).relative_to(light_root)
                except ValueError:
                    return None
                return rel.parts[0] if len(rel.parts) > 1 else None

            todo = sorted({s for s in map(_session_of, waiting) if s})
            st.info(f"**{len(waiting)} light(s) waiting for recalibration** with the masters chosen here"
                    + (f" (sessions: {', '.join(todo)})" if todo else "") + ".")
            r1, r2 = st.columns(2)
            if r1.button("Recalibrate them now", key=f"cov_run_{target}",
                         help="Calibrate only: they're measured, registered and triaged with the next pipeline run"):
                _launch(jobs.pipeline_argv("calibrate", target, todo))
            if r2.button("Recalibrate and continue the pipeline", key=f"cov_run_all_{target}", type="primary",
                         help="Calibrate, then measure, register and triage (default settings)"):
                _launch(jobs.pipeline_argv("run", target, todo, skip_transfer=True, skip_masters=True,
                                           triage_mode=_default_mode_for(config, target)))


def render_storage(ctx) -> None:
    """Where the target lives, client or not, its WORK folder, and how its masters were made."""
    from skystack import jobs, ledger

    P, config, target_name, paths = ctx["P"], ctx["config"], ctx["target"], ctx["paths"]
    st.markdown("**Storage**")
    if paths.legacy:
        st.caption(f"Folders: `{paths.light_dir}` · `{paths.calibrated_dir}` · `{paths.root}`. Older layout: "
                   "`python run_routine.py migrate-layout` shows how to move to Data/<target>/ with a WORK "
                   "folder that can be cleaned up.")
        return
    client = P.is_client_target(config, target_name)
    st.caption(f"`{paths.root}` · {'client target (Client Data)' if client else 'SkyShare target (Data)'}")
    owner = VISITOR.role == "owner"
    work = _work_status(_config_key(config), target_name)
    c1, c2 = st.columns(2)
    with c1:
        st.markdown(f"WORK folder: **{work['size'] / 1e9:.1f} GB** in {work['files']} files")
        if work["files"] and not work["ok"]:
            st.caption("Not yet: " + "; ".join(work["reasons"]) + ".")
        st.caption("Registered frames, local normalization and drizzle data: all rebuilt from CALIBRATED when "
                   "needed. Triage decisions and stack logs stay in LOGS, and stacking registers cleaned-up kept "
                   "frames again by itself.")
        if owner and st.button("Clean WORK folder", disabled=not (work["files"] and work["ok"]),
                               key=f"clean_work_{target_name}"):
            _launch(jobs.pipeline_argv("clean-work", target_name))
            st.cache_data.clear()
    with c2:
        decided = ledger.decisions(paths)
        kept = sum(1 for v in decided.values() if v == ledger.KEPT)
        st.markdown(f"Decisions on record: **{kept}** kept, **{len(decided) - kept}** rejected")
        missing = ledger.missing_kept(paths)
        if missing:
            st.caption(f"{len(missing)} kept frames have no registered file (cleaned up); stacking registers "
                       "them again.")
        render_client_control(config, target_name, paths, key="details")
    logs = ledger.latest_stack_logs(paths)
    if logs:
        with st.expander(f"How the current masters were made ({len(logs)} stack logs)", expanded=False):
            st.dataframe(pd.DataFrame([{
                "Master": name, "Made": log.get("made", "")[:16].replace("T", " "), "Frames": len(log["frames"]),
                "Rejection": log.get("rejection"),
                "Rejected": ledger.rejection_total((log.get("result") or {}).get("console_log")) or "",
                "Trails masked": (f"{sum(1 for f in log['frames'] if f.get('trails'))} frames"
                                  if log.get("trail_masking") else "off" if "trail_masking" in log else ""),
                "Weighting": log.get("weighting"),
                "Reference": (log.get("reference") or {}).get("id", "")[:24], "Log": Path(log["log"]).name,
            } for name, log in sorted(logs.items())]), hide_index=True, width="stretch")
            st.caption("Rejected: ImageIntegration's pixel rejection counts, from the stack's PixInsight log. "
                       "The rejection maps are in each master XISF (its 2nd and 3rd images), unless "
                       "stacking.rejection_maps is off.")
        render_trail_images(paths, target_name, logs)
    render_console_logs(paths, target_name)


def render_trail_images(paths, target_name: str, logs: dict) -> None:
    """Details > Trail images: for each current master that had trails masked, its image
    (made with the stack, or here from its stack log while the frames are still there)."""
    from skystack import ledger

    with_trails = {name: log for name, log in sorted(logs.items())
                   if any(f.get("trails") for f in log.get("frames", []))}
    if not with_trails:
        return
    with st.expander(f"Satellite trails masked ({len(with_trails)} masters)", expanded=False):
        name = st.selectbox("Master", list(with_trails), key=f"trimg_pick_{target_name}")
        log = with_trails[name]
        img = ledger.trail_image_path(log["log"])
        n = sum(1 for f in log["frames"] if f.get("trails"))
        if img.exists():
            st.image(str(img), caption=f"{n} frames: the masked band between the red lines", width="stretch")
            st.download_button("Download", img.read_bytes(), file_name=img.name, mime="image/jpeg",
                               key=f"trimg_dl_{target_name}")
        else:
            st.caption(f"Trails were masked in {n} frames; no image was saved with this stack.")
            if st.button("Make the image", key=f"trimg_make_{target_name}"):
                with st.spinner("Reading the frames..."):
                    made = ledger.make_trail_image(log["log"])
                st.session_state["flash"] = ("Trail image made" if made else
                                             "No image: the frames are no longer in WORK/")
                st.rerun()


def render_console_logs(paths, target_name: str) -> None:
    """Details > PixInsight logs: each stack's console output (rejection counts, weights,
    warnings): look at one, download it, delete some or all."""
    from skystack import ledger

    files = ledger.console_logs(paths)
    if not files:
        return
    total = sum(f.stat().st_size for f in files if f.exists())
    with st.expander(f"PixInsight logs ({len(files)}, {total / 1e6:.1f} MB)", expanded=False):
        pick = st.selectbox("Log", files, format_func=lambda f: f.name, key=f"pxlog_{target_name}")
        text = pick.read_text(encoding="utf-8", errors="replace") if pick and pick.exists() else ""
        st.code("\n".join(text.splitlines()[-80:]) or "(empty)", language="log")
        c1, c2, c3 = st.columns(3)
        c1.download_button("Download", text, file_name=pick.name, key=f"pxlog_dl_{target_name}")
        may = VISITOR.role == "owner"
        if c2.button("Delete this log", key=f"pxlog_rm_{target_name}", disabled=not may,
                     help=None if may else "Only the owner can delete logs"):
            n, size = ledger.delete_console_logs(paths, [pick])
            st.session_state["flash"] = f"Deleted {n} PixInsight log ({size / 1e6:.1f} MB)"
            st.rerun()
        if c3.button(f"Delete all {len(files)}", key=f"pxlog_rmall_{target_name}", disabled=not may,
                     help="The stack logs (how each master was made) stay; PixInsight's console "
                          "output and the trail images go" if may else "Only the owner can delete logs"):
            n, size = ledger.delete_console_logs(paths)
            st.session_state["flash"] = f"Deleted {n} PixInsight logs ({size / 1e6:.1f} MB)"
            st.rerun()


REGROUP_FILES = REPO_ROOT / "pipeline_jobs" / "regroup"   # frame lists handed to split-target jobs


@st.cache_data(ttl=600, show_spinner=False)
def _framings(config_items: tuple, target: str, n_lights: int) -> list:
    """The target's framings as plain rows (cached per number of lights)."""
    from skystack import regroup as R
    out = []
    for g in R.framings(R.frames_of(dict(config_items), target)):
        out.append({k: v for k, v in g.items() if k != "frames"}
                   | {"raws": [str(f.raw) for f in g["frames"]], "sessions": sorted({f.session for f in g["frames"]})})
    return out


@st.cache_data(ttl=600, show_spinner=False)
def _sessions(config_items: tuple, target: str, n_lights: int) -> list:
    """The target's nights with their settings (regroup.sessions) and raw lights (cached per number of lights)."""
    from skystack import regroup as R
    config = dict(config_items)
    frames = R.frames_of(config, target)
    raws = {}
    for f in frames:
        raws.setdefault(f.session, []).append(str(f.raw))
    return [r | {"raws": raws.get(r["Session"], [])} for r in R.sessions(config, frames)]


def _regroup_jobs(target: str) -> list:
    from skystack import jobs
    return [j for j in jobs.list_jobs(target=target)
            if (j.get("argv") or [""])[0] in ("split-target", "combine-targets", "undo-regroup")
            and j.get("status") in ("queued", "running", "awaiting_approval")]


def render_split_form(config: dict, target: str, raws: list, owner: bool, busy, waiting) -> None:
    """The new target's name (default "<target> 1", the first number free), and the button."""
    from skystack import clients, jobs, layout
    from skystack import regroup as R

    c1, c2 = st.columns([3, 2], vertical_alignment="bottom")
    name = c1.text_input("New target", value=R.numbered_name(config, target), key=f"rg_name_{target}",
                         help="A new name makes a new target; an existing one adds the frames to it")
    is_client = _is_client(config, target)
    client = c2.checkbox("Client target", value=is_client, key=f"rg_client_{target}")
    note = st.text_input("Note for the log", key=f"rg_note_{target}",
                         placeholder="e.g. gain 0 that night; re-framed on 18 Nov")
    name = " ".join(name.split())
    exists = name in layout.target_names(config)
    if name and exists:
        st.caption(f"**{name}** exists: the frames join it.")
    elif name and client and is_client and clients.client_of(config, target):
        st.caption(f"It stays **{clients.client_of(config, target)}**'s target.")
    ok = owner and raws and name and name != target and not busy and not waiting
    if st.button(f"Split off {len(raws)} frame{'s' if len(raws) != 1 else ''} to {name or '…'}", type="primary",
                 disabled=not ok, key=f"rg_go_{target}",
                 help=None if owner else "Only the owner can split targets"):
        REGROUP_FILES.mkdir(parents=True, exist_ok=True)
        f = REGROUP_FILES / f"{time.strftime('%Y%m%d-%H%M%S')}_{abs(hash(target)) % 10**6}.json"
        f.write_text(json.dumps(raws, indent=1), encoding="utf-8")
        _launch(jobs.pipeline_argv("split-target", target, into=name, frames_file=f,
                                   client=None if exists else client, note=note))
        st.cache_data.clear()
        st.rerun()


def render_regroup(ctx) -> None:
    """Details > Split or combine: frames with another framing to a target of their own, or
    another target's frames joined to this one (or this one's to another), each undoable
    from the log (<data_root>/regroup_log.json)."""
    from skystack import jobs, layout
    from skystack import regroup as R

    config, target, busy = ctx["config"], ctx["target"], ctx["busy"]
    st.markdown("**Split or combine**")
    if layout.data_root(config) is None:
        st.caption("Needs the data_root layout (`run_routine.py migrate-layout`).")
        return
    history = R.operations(config, target)
    waiting = _regroup_jobs(target)
    if waiting:
        st.info(f"A {waiting[0]['argv'][0]} job is {waiting[0]['status']}.")
    owner = VISITOR.role == "owner"
    t_split, t_combine, t_log = st.tabs(["Split off frames", "Combine targets", f"Log ({len(history)})"])

    with t_split:
        st.caption("Move some frames to a target of their own: nights shot with other settings, to stack "
                   "separately, or frames that point elsewhere (a re-framing, a different rotation), which don't "
                   "register well onto the others. Their calibrated files, triage decisions and measurements go "
                   "with them; their registered files are set aside. Undo puts everything back.")
        n_lights = int(ctx["totals"].get("Lights") or 0)
        by = st.radio("Split off by", ["session", "framing"], horizontal=True, key=f"rg_by_{target}",
                      format_func={"session": "Nights (sessions)", "framing": "Framing"}.get,
                      help="Nights: e.g. a night shot with other settings, to stack on its own. "
                           "Framing: frames that point elsewhere.")
        raws = []
        if by == "session" and st.toggle("List the nights", key=f"rg_nights_{target}",
                                         help="Reads two headers per night and filter: a second or two"):
            with st.spinner("Reading the nights' settings…"):
                nights = _sessions(_config_key(config), target, n_lights)
            table = pd.DataFrame([{"Split": False, **{k: v for k, v in r.items() if k not in ("raws", "Night")},
                                   "Filters": ", ".join(f"{k} {v}" for k, v in r["Filters"].items())}
                                  for r in nights])
            varies = [c for c in table.columns if c not in ("Split", "Session", "Frames", "Filters")
                      and table[c].dropna().nunique() > 1]
            if varies:
                st.caption("Differs between nights: " + ", ".join(f"**{c}**" for c in varies)
                           + ". Settings are read from the first and last frame of each filter.")
            edited = st.data_editor(table, hide_index=True, width="stretch", key=f"rg_ses_{target}",
                                    disabled=[c for c in table.columns if c != "Split"],
                                    column_config={"Split": st.column_config.CheckboxColumn("Split off", width="small")})
            picked = set(edited.loc[edited["Split"], "Session"]) if len(edited) else set()
            raws = [p for r in nights if r["Session"] in picked for p in r["raws"]]
        if by == "framing" and st.toggle("Find the framings", key=f"rg_find_{target}",
                                         help="Reads every light's header: a few seconds per hundred frames"):
            with st.spinner("Reading the lights' headers…"):
                groups = _framings(_config_key(config), target, n_lights)
            rows = [{
                "Framing": g["index"] or "?", "Frames": len(g["raws"]),
                "Filters": ", ".join(f"{k} {v}" for k, v in g["filters"].items()),
                "Angle (°)": round(g["pa"]) if g["pa"] is not None else None,
                "From framing 1 (°)": round(g["offset"], 2) if g["offset"] is not None else None,
                "Overlap with 1": f"{g['overlap']:.0%}" if g["overlap"] is not None else "—",
                "Sessions": ", ".join(g["sessions"]),
            } for g in groups]
            st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
            far = [g for g in groups if g["index"] and g["index"] > 1 and (g["overlap"] or 0) < 0.5]
            if far:
                st.warning(f"Framing {', '.join(str(g['index']) for g in far)} shares less than half of framing "
                           "1's field: registered together, most of each frame is empty canvas.")
            labels = {g["index"] or 0: f"Framing {g['index'] or '?'} ({len(g['raws'])} frames)" for g in groups}
            default = [g["index"] for g in far] or []
            picked = st.multiselect("Framings", list(labels), default=default, format_func=labels.get,
                                    key=f"rg_fr_{target}")
            raws = [r for g in groups if (g["index"] or 0) in picked for r in g["raws"]]
        if raws:
            render_split_form(config, target, raws, owner, busy, waiting)

    with t_combine:
        st.caption("Join two targets' frames: an overlapping framing shot under another name, or a client's data "
                   "for one of our own targets. A client's frames are copied by default, so their target stays as "
                   "it is (and new data they send still goes there); combining again copies only the new frames. "
                   "Undo takes the frames back out.")
        others = [t for t in layout.target_names(config) if t != target]
        direction = st.radio("Direction", ["here", "there"], horizontal=True, key=f"rg_dir_{target}",
                             format_func={"here": f"Add another target's frames to {target}",
                                          "there": f"Add {target}'s frames to another target"}.get)
        other = st.selectbox("Other target", others, index=None, key=f"rg_other_{target}",
                             placeholder="Choose a target")
        if other:
            source, into = (other, target) if direction == "here" else (target, other)
            default_mode = R.default_combine_mode(config, source)
            mode = st.radio("Frames", [R.COPY, R.MOVE], index=[R.COPY, R.MOVE].index(default_mode), horizontal=True,
                            key=f"rg_mode_{target}",
                            format_func={R.COPY: f"Copy ({source} keeps them)",
                                         R.MOVE: f"Move ({source} is put away when empty)"}.get)
            if _is_client(config, source) and mode == R.MOVE:
                st.warning(f"{source} is a client's target: moving takes the frames out of it.")
            if st.toggle("Compare the framings", key=f"rg_cmp_{target}_{other}",
                         help="Reads both targets' headers"):
                with st.spinner("Reading headers…"):
                    a = _framings(_config_key(config), source, _n_lights(config, source))
                    b = _framings(_config_key(config), into, _n_lights(config, into))
                st.caption(_framing_comparison(a, b, source, into))
            note = st.text_input("Note for the log", key=f"rg_cnote_{target}")
            ok = owner and not busy and not waiting
            if st.button(f"{'Copy' if mode == R.COPY else 'Move'} {source}'s frames to {into}", type="primary",
                         disabled=not ok, key=f"rg_cgo_{target}"):
                _launch(jobs.pipeline_argv("combine-targets", source, into=into, mode=mode, note=note))
                st.cache_data.clear()
                st.rerun()

    with t_log:
        if not history:
            st.caption(f"No splits or combines involving {target} yet. They're logged in "
                       f"`{R.log_path(config)}`.")
        for op in history:
            c1, c2 = st.columns([5, 1], vertical_alignment="center")
            verb = {"split": "Split", "combine": "Combined"}[op["kind"]]
            how = "copied" if op["mode"] == R.COPY else "moved"
            state = (f":gray[undone {op['undone']['when'][:16].replace('T', ' ')}]" if op.get("undone")
                     else ":orange[interrupted]" if op.get("state") != "done" else "")
            c1.markdown(f"**{op['when'][:16].replace('T', ' ')}** · {verb}: {len(op['frames'])} frames {how} "
                        f"**{op['source']}** → **{op['dest']}** {state}  \n"
                        f":gray[{op.get('by') or '—'}{' · ' + op['note'] if op.get('note') else ''} · `{op['id']}`]")
            if not op.get("undone") and owner:
                blocked = R.blockers(config, op["id"])
                if c2.button("Undo", key=f"rg_undo_{op['id']}", disabled=bool(blocked) or busy or bool(waiting),
                             help=("Undo the later operations on these frames first: " + ", ".join(blocked))
                             if blocked else "Put the frames back (copies are deleted)"):
                    _launch(jobs.pipeline_argv("undo-regroup", op["source"], op_id=op["id"]))
                    st.cache_data.clear()
                    st.rerun()


def _is_client(config: dict, target: str) -> bool:
    from skystack import layout
    return layout.is_client(config, target)


def _n_lights(config: dict, target: str) -> int:
    from skystack import pipeline as P
    return len(P._images_under(P.TargetPaths.from_config(config, target).light_dir, exclude_dirs=()))


def _framing_comparison(a: list, b: list, source: str, into: str) -> str:
    """Where the two targets' main framings are relative to each other, and how much they share."""
    from skystack import mosaic
    from skystack import regroup as R
    if not a or not b or a[0]["ra"] is None or b[0]["ra"] is None:
        return "Can't compare: no position in one target's headers."
    sep = math.hypot(*mosaic.to_tangent(a[0]["ra"], a[0]["dec"], b[0]["ra"], b[0]["dec"]))
    d = abs(a[0]["pa"] - b[0]["pa"]) % 180
    share = R.framing_overlap(a[0], b[0])
    return (f"{source}'s main framing is {sep:.2f}° from {into}'s, turned {min(d, 180 - d):.0f}°"
            + (f"; they share {share:.0%} of the field." if share is not None else "."))


def _sessions_of(paths, entries) -> list:
    """The session folders (under LIGHT/<target>/) of these skipped/no-dark entries' lights."""
    root = Path(paths.light_dir)
    out = set()
    for e in entries:
        try:
            rel = Path(e["light"]).relative_to(root)
        except (KeyError, ValueError):
            continue
        if len(rel.parts) > 1:
            out.add(rel.parts[0])
    return sorted(out)


def render_dark_banner(config: dict, target_name: str) -> None:
    """At the top of the target: its current stacks hold frames calibrated without a master
    dark (or frames waiting to be stacked are)."""
    from skystack import pipeline as P

    try:
        status = P.dark_status(config, target_name)
    except Exception as e:
        st.caption(f"Couldn't check the stacks' darks: {e}")
        return
    if status["stacks"]:
        n = sum(s["no_dark"] for s in status["stacks"])
        fixed = sum(s["fixed"] for s in status["stacks"])
        lines = "\n".join(f"- `{s['name']}`: {s['no_dark']} of {s['frames'] or '?'} frames had no master dark"
                           for s in status["stacks"])
        st.error(f"## ⚠ The current stack{'s' if len(status['stacks']) > 1 else ''} "
                 f"{'are' if len(status['stacks']) > 1 else 'is'} not properly calibrated\n"
                 f"{n} frame(s) were calibrated **without a master dark** (flat only):\n{lines}\n\n"
                 + (f"**{fixed}** of them have been recalibrated with a dark since: restack to use them. "
                    if fixed else "")
                 + "Add the matching master darks, run Calibrate (it recalibrates these frames on its own), "
                   "then measure, register, triage and restack. Don't finalize or export this target until then.")
    elif status["waiting"]:
        st.warning(f"**{status['waiting']} calibrated light(s) have no master dark** (flat only). A stack made "
                   "with them won't be properly calibrated: add the matching master darks and run Calibrate "
                   "first. Details > Calibration log lists them.")


def render_target(config: dict, target_name: str, row):
    from skystack import jobs
    from skystack import pipeline as P
    from skystack.postprocess import available_presets

    paths = P.TargetPaths.from_config(config, target_name)
    active = jobs.running_job()
    busy = active is not None
    try:
        presets = available_presets(config)
    except ValueError as e:
        st.error(f"**FAIL** {e}")
        presets = {}

    def n(col):
        v = row.get(col)
        return int(v) if pd.notna(v) else 0

    render_dark_banner(config, target_name)
    render_client_control(config, target_name, paths, key="top")
    st.dataframe(ctx_summary_frame(config, target_name), hide_index=True, width="stretch")
    y = row.get("true_yield_pct")
    st.caption(f"{n('nights')} night{'s' if n('nights') != 1 else ''} · last session {LATEST.get(target_name) or '—'} · "
               f"{n('measured_frames')} frames measured · yield (kept ÷ lights) "
               + (f"{y:.1f}%" if pd.notna(y) else "—"))

    if busy and active.get("target") != target_name:
        owner = f" for **{active['target']}**" if active.get("target") else ""
        st.info(f"A **{active['stage']}** job{owner} is running. New jobs queue and start after it "
                "(one job at a time: all PixInsight work shares one set of control files).")
    st.fragment(render_job_panel, run_every=3 if busy else None)(target_name, busy)

    sessions = st.multiselect(
        "Sessions (leave empty for all)", _session_folders(str(paths.light_dir)), key=f"sessions_{target_name}",
        help="Session folders under LIGHT/<target>/. Applies to calibrate, measure, reference, "
             "register, triage and raw-light export.")

    ctx = {"P": P, "config": config, "target": target_name, "paths": paths, "state": P.load_state(paths),
           "totals": summary_totals(config, target_name),
           "sessions": sessions, "busy": False, "presets": presets}   # busy: jobs queue instead
    if (ctx["state"].get("canvas_check") or {}).get("pending"):
        st.warning("**Registration is waiting for a decision**: a few frames far from or rotated relative to "
                   "the others would make the canvas too large. See the Run pipeline tab.")
    rotated = (ctx["state"].get("reference") or {}).get("rotated") or []
    if rotated:
        st.info(f"**{len(rotated)} frame(s) are rotated** relative to the others. If they're a different framing, "
                "split them off into a target of their own: Details > Split or combine.")
    skipped = _calibration_skipped(str(paths.calibrated_dir))
    if skipped:
        st.warning(f"**{len(skipped)} light frame(s) weren't calibrated** (no matching master, or an unreadable "
                   "header). See Details > Calibration log for which masters are missing"
                   + (" (lights that only lack a dark can be calibrated without one there)."
                      if any(e.get("need") == "dark" for e in skipped) else "."))
    tab_run, tab_triage, tab_results, tab_details = st.tabs(
        ["Run pipeline", "Triage", "Masters & export", "Details"])
    with tab_run:
        after = render_run_tab(ctx)
        render_redo(ctx, after)
    with tab_triage:
        render_triage_tab(ctx)
    with tab_results:
        render_results_tab(ctx, after)
    with tab_details:
        render_flat_darks_setting(ctx)
        render_calibration_log(ctx)
        render_calibration_overrides(ctx)
        render_storage(ctx)
        render_regroup(ctx)
        st.json(ctx["state"], expanded=False)


# ---------------------------------------------------------------------------
# Mosaic projects: panels grouped under one project, with a map of the panels
# ---------------------------------------------------------------------------

PROJECT_KEY = "project:"   # selectbox/query-param key of a project, so it can't clash with a target
CLIENT_KEY = "client:"     # the same for a client's group of targets
PANEL_STAGES = [   # (label, colour) from least to most done
    ("Lights only", "#9aa0a6"), ("Calibrated", "#4f8fd6"), ("Triaged", "#d9a33a"), ("Stacked", "#3fa66a")]


MOSAIC_PREVIEWS = REPO_ROOT / "pipeline_jobs" / "mosaic_previews"   # thumbnail cache, not in git


@st.cache_data(ttl=600, show_spinner=False)
def _panel_filters(light_dir: str, calibrated_dir: str) -> list:
    from skystack import mosaic
    cal, raw = mosaic.panel_frames(Path(light_dir), Path(calibrated_dir))
    return sorted({f for f in map(mosaic.frame_filter, cal or raw) if f})


@st.cache_data(ttl=600, show_spinner=False)
def _panel_scores(target: str, db_mtime: float) -> dict:
    """{raw stem: stars detected} of a target's measured frames (for picking a sharp one)."""
    try:
        with SkyStackDatabase(DB_PATH) as db:
            rows = db.conn.execute("SELECT raw_stem, stars FROM frame_metrics WHERE target = ?",
                                   (target,)).fetchall()
    except Exception:
        return {}
    return {r[0]: r[1] for r in rows if r[1] is not None}


@st.cache_data(ttl=3600, show_spinner=False)
def _panel_footprint(light_dir: str, calibrated_dir: str, filt, scores: dict):
    from skystack import mosaic
    return mosaic.footprint(Path(light_dir), Path(calibrated_dir), filt, scores)


@st.cache_data(ttl=3600, show_spinner=False, max_entries=8)
def _mosaic_background(placed: dict, frames: dict, sizes: dict):
    """The panels' frames stretched and warped onto their outlines: (PIL image, box)."""
    from PIL import Image
    from skystack import mosaic
    images = {n: mosaic.cached_thumbnail(Path(f), MOSAIC_PREVIEWS) for n, f in frames.items()}
    box = mosaic.extent(placed)
    return Image.fromarray(mosaic.render_background(placed, images, sizes, box)), box


@st.cache_data(ttl=3600, show_spinner=False, max_entries=8)
def _mosaic_png(project: str, placed: dict, box: tuple, background, panels: dict, subtitle: str) -> bytes:
    """The mosaic map as a PNG for Copy image / Save."""
    from skystack import mosaic
    return mosaic.map_png(placed, box, panels, background=background, title=project, subtitle=subtitle,
                          legend=PANEL_STAGES)


def _panel_stage(row) -> int:
    def n(col):
        v = row.get(col)
        return int(v) if pd.notna(v) else 0
    if n("stacked_masters"):
        return 3
    if n("calibrated_blinked_frames"):
        return 2
    if n("calibrated_frames"):
        return 1
    return 0


def _open_target(name: str) -> None:
    st.session_state["current_target"] = name


def _mosaic_clicked(key: str) -> None:
    points = (st.session_state.get(key) or {}).get("selection", {}).get("points") or []
    for p in points:
        name = p.get("customdata")
        if isinstance(name, (list, tuple)):
            name = name[0] if name else None
        if name:
            _open_target(name)
            return


def _unit(kind: str) -> str:
    return "framing" if kind == "framings" else "panel"


def _member_number(kind: str, panels: list, name: str) -> int:
    """A panel's number from its name; a framing's place in its project (1: the original)."""
    from skystack import mosaic
    if kind == "framings":
        return panels.index(name) + 1
    return mosaic.panel_of(name)[1]


def render_project(config: dict, project: str, panels: list, df: pd.DataFrame, kind: str = "mosaic") -> None:
    import plotly.graph_objects as go
    from skystack import mosaic
    from skystack import pipeline as P

    rows = {n: df.loc[df["name"] == n].iloc[0].to_dict() for n in panels}
    dirs = {n: P.TargetPaths.from_config(config, n) for n in panels}
    dirs = {n: (str(p.light_dir), str(p.calibrated_dir)) for n, p in dirs.items()}
    filters = {n: _panel_filters(*dirs[n]) for n in panels}
    from skystack.filters import sort_filters
    all_filters = sort_filters({f for fs in filters.values() for f in fs})
    c1, c2 = st.columns([1, 3], vertical_alignment="bottom")
    show_sky = c1.toggle("Sky preview", value=True, key=f"mosaic_sky_{project}",
                         help="Each panel's own frame (calibrated if it has been), stretched, under its outline")
    filt = None
    if show_sky and all_filters:
        default = mosaic.default_filter(filters.values())
        filt = c2.segmented_control("Filter", all_filters, default=default, key=f"mosaic_filter_{project}",
                                    help="Which filter's frames to show. Panels without it show another.")             or default
    db_mtime = DB_PATH.stat().st_mtime if DB_PATH.exists() else 0.0
    feet = {n: _panel_footprint(*dirs[n], filt, _panel_scores(n, db_mtime)) for n in panels}
    centre, placed = mosaic.layout(feet)
    number = {n: _member_number(kind, panels, n) for n in panels}
    unit = _unit(kind)

    def total(col):
        return int(sum(int(r.get(col)) for r in rows.values() if pd.notna(r.get(col))))

    bits = [f"{len(panels)} {unit}s", f"{total('total_lights')} lights", f"{total('calibrated_blinked_frames')} kept"]
    if centre:
        bits.insert(1, f"centre {mosaic.format_ra(centre[0])}  {mosaic.format_dec(centre[1])}")
        f0 = next(f for f in feet.values() if f)
        bits.insert(2, f"frame {f0['width']:.2f}° × {f0['height']:.2f}°")
    st.caption(" · ".join(bits) + f". Click a {unit}, or its Open button, to open that target."
               + (" Each framing (pointing and rotation) is a target of its own, so each registers and stacks "
                  "on its own canvas." if kind == "framings" else ""))

    left, right = st.columns([3, 2], gap="large")
    with left:
        if not placed:
            st.info(f"None of these {unit}s has a light frame with a position in its header yet, so they "
                    "can't be drawn. Open one from the list.")
        else:
            fig = go.Figure()
            sky = None
            if show_sky:
                with st.spinner("Rendering the sky preview (first time: a few seconds a panel)…"):
                    try:
                        sky = _mosaic_background(placed, {n: feet[n]["path"] for n in placed},
                                                 {n: tuple(feet[n]["size"]) for n in placed})
                    except Exception as e:   # a frame that can't be read: still draw the outlines
                        st.caption(f"No sky preview: {e}")
            box = sky[1] if sky else mosaic.extent(placed)
            if sky:
                fig.add_layout_image(source=sky[0], xref="x", yref="y", x=box[0], y=box[3],
                                     sizex=box[1] - box[0], sizey=box[3] - box[2], xanchor="left",
                                     yanchor="top", sizing="stretch", layer="below")
            # x is west (-east), so east is on the left as on the sky
            for n, p in placed.items():
                label, colour = PANEL_STAGES[_panel_stage(rows[n])]
                xs = [-c[0] for c in p["corners"]] + [-p["corners"][0][0]]
                ys = [c[1] for c in p["corners"]] + [p["corners"][0][1]]
                fig.add_trace(go.Scatter(
                    x=xs, y=ys, mode="lines", fill="toself", fillcolor=colour, opacity=0.9 if sky else 0.35,
                    line=dict(color=colour, width=2), customdata=[n] * len(xs), hoverinfo="skip",
                    showlegend=False))
                if sky:
                    fig.data[-1].fillcolor = "rgba(0,0,0,0)"
            names = list(placed)
            fig.add_trace(go.Scatter(
                x=[-placed[n]["center"][0] for n in names], y=[placed[n]["center"][1] for n in names],
                mode="markers+text", text=[str(number[n]) for n in names], customdata=names,
                textfont=dict(size=20, color="white" if sky else None), textposition="middle center",
                marker=dict(size=44, color=[PANEL_STAGES[_panel_stage(rows[n])][1] for n in names],
                            opacity=0.55, line=dict(width=2, color="rgba(255,255,255,0.8)")),
                hovertemplate=[f"<b>{n}</b><br>{PANEL_STAGES[_panel_stage(rows[n])][0]} · "
                               f"{int(rows[n].get('total_lights') or 0)} lights"
                               + (f"<br>preview: {Path(feet[n]['path']).name}" if sky else "")
                               + "<extra></extra>" for n in names],
                showlegend=False))
            fig.update_xaxes(range=[box[0], box[1]], constrain="domain", showticklabels=False,
                             title="← east · west →", zeroline=False, showgrid=not sky,
                             gridcolor="rgba(128,128,128,0.2)", fixedrange=True)
            fig.update_yaxes(range=[box[2], box[3]], constrain="domain", scaleanchor="x", scaleratio=1,
                             showticklabels=False, title="north ↑", zeroline=False, showgrid=not sky,
                             gridcolor="rgba(128,128,128,0.2)", fixedrange=True)
            fig.update_layout(height=520, margin=dict(l=10, r=10, t=10, b=10), dragmode=False,
                              clickmode="event+select")
            key = f"mosaic_{project}"
            st.plotly_chart(fig, key=key, on_select=lambda: _mosaic_clicked(key), selection_mode="points",
                            config={"displayModeBar": False}, width="stretch")
            st.caption(" &nbsp; ".join(f"<span style='color:{c}'>■</span> {label}" for label, c in PANEL_STAGES),
                       unsafe_allow_html=True)
            import numpy as np
            share = _mosaic_png(project, placed, box, np.asarray(sky[0]) if sky else None,
                                {n: (str(number[n]), PANEL_STAGES[_panel_stage(rows[n])][1]) for n in placed},
                                " · ".join(bits[:3]) + (f" · {filt}" if sky and filt else ""))
            _copy_image_button(share, f"{project} map")
            missing = [n for n in panels if n not in placed]
            if missing:
                st.caption("Not drawn (no position in a light's header): " + ", ".join(missing))
    with right:
        for n in panels:
            r = rows[n]
            c1, c2 = st.columns([3, 1], vertical_alignment="center")
            lights = int(r.get("total_lights") or 0)
            kept = r.get("calibrated_blinked_frames")
            c1.markdown(f"**{number[n]}** · {n}  \n:gray[{PANEL_STAGES[_panel_stage(r)][0]} · {lights} lights"
                        + (f" · {int(kept)} kept" if pd.notna(kept) and kept else "")
                        + f" · last session {LATEST.get(n) or '—'}]")
            c2.button("Open", key=f"open_panel_{n}", on_click=_open_target, args=(n,), width="stretch")


def render_client_breadcrumb(who: str, theirs: list, target: str) -> None:
    c1, c2 = st.columns([5, 1], vertical_alignment="center")
    others = len(theirs) - 1
    c1.caption(f"For client **{who}**" + (f" · {others} other target{'s' if others != 1 else ''} of theirs"
                                          if others else ""))
    c2.button("← Client", key="crumb_client", on_click=_open_target, args=(CLIENT_KEY + who,), width="stretch",
              help=f"All of {who}'s targets")


def _client_table_open() -> None:
    click = st.session_state.get("client_targets_open")
    if click is not None:
        st.session_state["current_target"] = st.session_state["_client_table_names"][click["row"]]


def render_client_page(config: dict, who: str, theirs: list, df: pd.DataFrame) -> None:
    """A client's targets (most recent first), and for the owner: renaming the client and
    adding client targets to them."""
    from skystack import clients

    if not theirs:
        st.info(f"No targets for {who} any more.")
        return
    st.session_state["_client_table_names"] = list(theirs)
    table = df.set_index("name").loc[list(theirs)].reset_index()
    table.insert(0, "open", "Open")
    table.insert(2, "last_session", [LATEST.get(n) for n in theirs])
    table.insert(3, "project", [PANEL_PROJECT.get(n, "") for n in theirs])
    st.caption(f"{len(theirs)} target{'s' if len(theirs) != 1 else ''}, most recent session first.")
    st.dataframe(table[["open", "name", "last_session", "project", *TARGET_COLUMNS[1:]]].rename(
                     columns={**COLUMN_LABELS, "project": "Project"}),
                 width="stretch", hide_index=True, column_config={
                     "open": st.column_config.ButtonColumn("", width="small", pinned=True, type="secondary",
                                                           on_click=_client_table_open, key="client_targets_open",
                                                           help="Open this target's dashboard")})
    if VISITOR.role != "owner":
        return
    c1, c2 = st.columns(2)
    with c1.popover("Rename client", width="stretch"):
        st.caption(f"Groups {who}'s targets under the new name. The targets keep their own names "
                   "(rename a target on its page).")
        new = st.text_input("Client name", value=who, key=f"client_rename_{who}")
        if st.button("Rename", type="primary", key=f"client_rename_go_{who}",
                     disabled=not clients.clean(new) or clients.clean(new) == who):
            clients.rename_client(config, who, new, theirs, by=VISITOR.login)
            st.session_state["current_target"] = CLIENT_KEY + clients.clean(new)
            st.rerun()
    others = sorted((t for t in CLIENT_TARGETS if TARGET_CLIENT.get(t) != who), key=str.casefold)
    with c2.popover("Add targets", width="stretch", disabled=not others):
        st.caption("Client targets (under Client Data/) to group under this client; one that's another "
                   "client's moves here.")
        pick = st.multiselect("Targets", others, key=f"client_add_{who}",
                              format_func=lambda t: f"{t} ({TARGET_CLIENT[t]})" if t in TARGET_CLIENT else t)
        if st.button("Add", type="primary", key=f"client_add_go_{who}", disabled=not pick):
            clients.set_clients(config, {t: who for t in pick}, by=VISITOR.login)
            st.rerun()


def render_client_editor(config: dict) -> None:
    """The owner's table of client targets and who each is for (several at once)."""
    from skystack import clients

    rows = sorted(CLIENT_TARGETS, key=lambda n: (TARGET_CLIENT.get(n) is not None,
                                                 (TARGET_CLIENT.get(n) or "").casefold(), n.casefold()))
    if not rows:
        st.caption("No client targets (under Client Data/).")
        return
    st.caption("Type a client's name for each client target; the same name (any case) groups them in the target "
               "list. Leave it empty for none. A target named “… for <client>” is that client's unless set here.")
    edited = st.data_editor(pd.DataFrame({"Target": rows, "Client": [TARGET_CLIENT.get(n) or "" for n in rows]}),
                            hide_index=True, width="stretch", key="client_editor", disabled=["Target"],
                            column_config={"Client": st.column_config.TextColumn(
                                "Client", help="Who it's for; pick the same spelling to group them")})
    changes = {t: c for t, c in zip(edited["Target"], edited["Client"].fillna(""))
               if clients.clean(c) != clients.clean(TARGET_CLIENT.get(t) or "")}
    known = ", ".join(clients.known(config, CLIENT_TARGETS)) or "none yet"
    c1, c2 = st.columns([1, 4], vertical_alignment="center")
    c2.caption(f"Clients: {known}")
    if c1.button(f"Save {len(changes)} change{'s' if len(changes) != 1 else ''}", type="primary",
                 disabled=not changes, key="client_editor_save"):
        clients.set_clients(config, changes, by=VISITOR.login)
        st.session_state.pop("client_editor", None)
        st.rerun()


def render_panel_breadcrumb(project: str, panels: list, target: str, kind: str = "mosaic") -> None:
    i = panels.index(target)
    unit = _unit(kind)
    c1, c2, c3 = st.columns([4, 1, 1], vertical_alignment="center")
    c1.caption(f"{unit.capitalize()} {_member_number(kind, panels, target)} of the **{project}** project "
               f"({len(panels)} {unit}s)")
    c2.button("← Project", key="crumb_project", on_click=_open_target, args=(PROJECT_KEY + project,),
              width="stretch", help=f"Back to the map of the {unit}s")
    if len(panels) > 1:
        nxt = panels[(i + 1) % len(panels)]
        c3.button(f"Next {unit} →", key="crumb_next", on_click=_open_target, args=(nxt,), width="stretch",
                  help=f"Open {nxt}")


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------

def _may_manage(job) -> bool:
    """The owner manages every job; a collaborator only their own, and the daily
    transfer if their account may manage the schedule."""
    return (VISITOR.role == "owner" or (VISITOR.login and job.get("requested_by") == VISITOR.login)
            or (bool(job.get("scheduled")) and _may_manage_schedule()))


def _may_manage_schedule() -> bool:
    from skystack import accounts, schedule

    return schedule.may_manage(VISITOR, accounts.get_user(VISITOR.login) if VISITOR.login else None)


def render_schedule_panel() -> None:
    """Sidebar: the daily Dropbox transfer, and turning it on/off (owner or allowed accounts)."""
    from skystack import schedule

    s = schedule.settings(config)
    with st.sidebar.expander("Daily Dropbox transfer" + ("" if s["enabled"] else " (off)")):
        st.caption(schedule.today_text(config) + " It transfers, stacks new flats/darks into masters and "
                   "calibrates the targets that got new lights. A queued one is listed under Requests, where "
                   "it can be cancelled for the day.")
        last = schedule.last_result()
        if last:
            st.caption(f"Last run {str(last.get('ended') or last.get('started'))[:16].replace('T', ' ')}: "
                       + (", ".join(f"{t['target']} {t.get('calibrated', 0)}/{t['new_lights']} calibrated"
                                    for t in last.get("targets", [])) or "no new lights"))
        if _may_manage_schedule():
            on = st.toggle("On", value=s["enabled"], key="sched_daily_on",
                           help=f"Queued at {s['queue_at']}, starts at {s['run_at']}. Turning it off also "
                                "cancels a waiting one.")
            if on != s["enabled"]:
                schedule.set_enabled(config, on, VISITOR.login or "owner")
                st.rerun()
        else:
            st.caption("Only the owner, or an account allowed to, can turn it on or off.")
        if _may_manage_schedule():
            if st.button("Run now", key="sched_run_now",
                         help="Transfer, stack and calibrate now, e.g. if the server was down this morning "
                              "or today's was cancelled. A waiting one starts at once instead; it runs "
                              "even with the schedule off."):
                try:
                    schedule.run_now(config, VISITOR.login or "owner")
                except RuntimeError as e:
                    st.warning(str(e))
                else:
                    st.session_state["flash"] = "Daily transfer: starting now (see Requests / Jobs)"
                    st.rerun()
        if VISITOR.role == "owner":
            from datetime import time as dtime
            hm = lambda t: dtime(*map(int, t.split(":")))  # noqa: E731
            with st.form("sched_times", border=False):
                c1, c2 = st.columns(2)
                q = c1.time_input("Queued at", value=hm(s["queue_at"]), step=900, key="sched_queue_at",
                                  help="From then it's listed under Requests and can be cancelled for the day")
                r = c2.time_input("Starts at", value=hm(s["run_at"]), step=900, key="sched_run_at")
                if st.form_submit_button("Save times"):
                    try:
                        schedule.set_times(config, q.strftime("%H:%M"), r.strftime("%H:%M"), VISITOR.login)
                    except ValueError as e:
                        st.error(str(e))
                    else:
                        st.session_state["flash"] = (f"Daily transfer: queued at {q:%H:%M}, starts at {r:%H:%M}"
                                                     " (a waiting one moved to the new start time)")
                        st.rerun()


def render_full_auto_switch() -> None:
    """Sidebar: the one switch of "Full automatique" (owner only)."""
    from skystack import full_auto

    s = full_auto.settings()
    if VISITOR.role != "owner":
        st.sidebar.caption("Full automatique: " + ("on" if s["enabled"] else "off"))
        return
    on = st.sidebar.toggle(
        "Full automatique", value=s["enabled"], key="full_auto_on",
        help="After the daily transfer, each client target runs on alone, one after the other: measure, register, "
             "automatic triage, stack, post-processing, colour, client zip, prepared delivery. The client sees "
             "nothing until you validate the delivery on the site. A target that looks wrong waits for you. "
             "Off: the daily transfer stops after the calibration, as before. Turning it off stops a running "
             "target before its next step.")
    if on != s["enabled"]:
        full_auto.set_enabled(on, VISITOR.login or "owner")
        st.rerun()


def render_full_auto_notice() -> None:
    """Top-of-page notice: where the Full automatique targets stand, those to review first."""
    from skystack import full_auto

    entries = full_auto.targets()
    if not entries:
        return
    label = {full_auto.HELD: "To review", full_auto.STOPPED: "Stopped", full_auto.WAITING_DELIVERY: "Zip ready",
             full_auto.PREPARED: "To validate on the site", full_auto.RUNNING: "Running",
             full_auto.QUEUED: "Queued"}
    order = list(label)
    held = sum(e["status"] == full_auto.HELD for e in entries.values())
    with st.expander(f"Full automatique: {len(entries)} target{'s' if len(entries) > 1 else ''}"
                     + (f", {held} to review" if held else ""), expanded=bool(held)):
        for name, e in sorted(entries.items(), key=lambda kv: (order.index(kv[1]["status"]), kv[0])):
            c1, c2, c3 = st.columns([5, 1, 1])
            c1.markdown(f"**{name}** · {label[e['status']]} · {str(e.get('at'))[:16].replace('T', ' ')}")
            if e.get("reason"):
                (c1.warning if e["status"] == full_auto.HELD else c1.caption)(e["reason"])
            if c2.button("Open", key=f"fa_open_{name}"):
                st.session_state["current_target"] = name
                st.rerun()
            if (VISITOR.role == "owner" and e["status"] not in (full_auto.QUEUED, full_auto.RUNNING)
                    and c3.button("Done", key=f"fa_done_{name}",
                                  help="Reviewed: take it off this list. Until then, new lights for a target to "
                                       "review don't start it again.")):
                full_auto.dismiss(name)
                st.rerun()
            if e.get("nights"):
                c1.dataframe([{"Filter": n["group"], "Night": n["night"], "Frames": n["frames"],
                               "Rejected": n["rejected"], "Background": n.get("median"),
                               "PSF SNR": n.get("psf_snr"), "Stars": n.get("stars")} for n in e["nights"]],
                             hide_index=True, width="stretch",
                             column_config={"Background": st.column_config.NumberColumn(format="%.6f"),
                                            "PSF SNR": st.column_config.NumberColumn(format="%.2f"),
                                            "Stars": st.column_config.NumberColumn(format="%.0f")})
                c1.caption("Medians per night. A night veiled from start to end rejects nothing: compare them here.")


def render_zip_cleanup_panel() -> None:
    """Sidebar (owner): client zips older than the clean-up age, removing them, and that age
    (set here, or config's client_export.cleanup.max_age_days). CLIENT DATA is only looked
    at when asked (Check): never on its own as the page refreshes."""
    from datetime import datetime as _dt

    from skystack import zip_cleanup

    if VISITOR.role != "owner":
        return
    s = zip_cleanup.settings(config)
    scan = st.session_state.get("zip_clean_scan")
    if scan and scan["days"] != s["max_age_days"]:   # the age changed since: that list no longer applies
        scan = None
        st.session_state.pop("zip_clean_scan", None)
    found = scan["found"] if scan else []
    # a fixed title and a key: it stays open through Check/Refresh/Remove/Save until closed by hand
    with st.sidebar.expander("Old client zips", key="zip_clean_panel", on_change="rerun"):
        where = "deleted permanently" if s["permanent"] else "to the Recycle Bin"
        st.caption(f"Zips (and thumbnails) in `{zip_cleanup.output_dir(config)}` older than "
                   f"**{s['max_age_days']:g} days**, by file date; {where}, only when you remove them here (or `run_routine.py clean-zips`). Each export's log (what it "
                   f"held, to make it again) is kept for {s['log_max_age_days']:g} days after its zip goes.")
        if st.button("Refresh" if scan else "Check CLIENT DATA", key="zip_clean_check",
                     help="Look for zips older than the age below (only when you press this)"):
            st.session_state["zip_clean_scan"] = {"found": zip_cleanup.old_zips(config), "days": s["max_age_days"],
                                                  "when": _dt.now().strftime("%H:%M")}
            st.rerun()
        if not scan:
            st.caption("Not checked yet.")
        elif found:
            st.caption(f"Checked at {scan['when']}: "
                       f"**{len(found)}** zip(s), {sum(z['bytes'] for z in found) / 1e9:.1f} GB: "
                       + ", ".join(f"{z['zip'].name} ({z['age_days']:.0f} d)" for z in found[:8])
                       + (" ..." if len(found) > 8 else ""))
            sure = st.checkbox(f"Yes, remove these {len(found)}", key="zip_clean_sure")
            if st.button("Remove old zips", key="zip_clean_go", disabled=not sure):
                try:
                    r = zip_cleanup.remove(config, by=VISITOR.login or "owner", zips=[z["zip"] for z in found])
                except RuntimeError as e:
                    st.error(str(e))
                else:
                    st.session_state["flash"] = (f"Removed {len(r['removed'])} old client zip(s) "
                                                 f"({r['bytes'] / 1e9:.1f} GB, {r['how']}); their export "
                                                 "logs are kept")
                    st.session_state.pop("zip_clean_sure", None)
                    st.session_state.pop("zip_clean_scan", None)
                    st.rerun()
        else:
            st.caption(f"Checked at {scan['when']}: none older than {s['max_age_days']:g} days.")
        last = zip_cleanup.last_result()
        if last and (last.get("removed") or last.get("logs_removed")):
            st.caption(f"Last clean-up {last['when'].replace('T', ' ')} by {last.get('by')}: "
                       f"{len(last.get('removed', []))} zip(s), {last.get('bytes', 0) / 1e9:.1f} GB"
                       + (f"; {len(last['logs_removed'])} old export log(s)" if last.get("logs_removed") else "")
                       + ".")
        from skystack import export_log
        st.caption(f"Export logs: `{export_log.log_dir(config)}`; each target's are under Client export. "
                   "Zips made before logs were kept have none.")
        with st.form("zip_clean_age", border=False):
            days = st.number_input("Remove zips older than (days)", min_value=1, max_value=3650, step=1,
                                   value=int(round(s["max_age_days"])), key="zip_clean_days")
            c1, c2 = st.columns(2)
            save = c1.form_submit_button("Save")
            reset = c2.form_submit_button(f"Default ({s['default_max_age_days']:g})",
                                          disabled=not s["overridden"],
                                          help="Back to client_export.cleanup.max_age_days in config.yaml")
        if s["overridden"]:
            st.caption(f"Set here by {s['overridden'].get('by')} on {str(s['overridden'].get('when'))[:10]}; "
                       f"the default is {s['default_max_age_days']:g} days.")
        if save and float(days) != s["max_age_days"]:
            zip_cleanup.set_max_age(float(days), VISITOR.login or "owner")
            st.session_state["flash"] = f"Old client zips: now those older than {days:g} days"
            st.rerun()
        if reset:
            zip_cleanup.set_max_age(None, VISITOR.login or "owner")
            st.session_state.pop("zip_clean_days", None)
            st.session_state["flash"] = f"Old client zips: back to the default, {s['default_max_age_days']:g} days"
            st.rerun()


def render_export_logs(target_name: str, busy: bool) -> None:
    """Under Client export: the logs of this target's exports, and making one again."""
    from skystack import export_log, jobs

    found = export_log.logs(config, target_name)
    if not found:
        return
    with st.expander("Export logs: what each zip held, to make it again", key=f"elog_panel_{target_name}",
                     on_change="rerun"):
        st.caption(f"{len(found)} export(s) logged.")
        def label(log):
            state = ("deleted " + log["deleted"][:10] if log.get("deleted")
                     else "replaced " + log["replaced"][:10] if log.get("replaced") else "zip still there")
            return f"{Path(log['zip']).name} · exported {str(log.get('exported'))[:16].replace('T', ' ')} · {state}"
        ids = [x["id"] for x in found]
        pick = st.selectbox("Export", ids, format_func=lambda i: label(next(x for x in found if x["id"] == i)),
                            key=f"elog_{target_name}")
        log = next(x for x in found if x["id"] == pick)
        s, c = log.get("settings"), log.get("counts") or {}
        if not s:
            st.caption(log.get("note") or "No settings in this log.")
            st.caption(f"{len(log.get('files') or [])} files were in the zip.")
            return
        frames = lambda mode: {"none": "no", "kept": "kept", "all": "all"}.get(mode, mode)  # noqa: E731
        st.caption(
            f"By {log.get('by')}. Raw lights: **{frames(s['include_raw_lights'])}**, calibrated: "
            f"**{frames(s['include_calibrated_lights'])}**"
            + (", rejected too" + (" (separate)" if s.get("separate_rejected") else "") if s.get("include_rejected") else "")
            + f"; master flats/darks: **{'yes' if s.get('include_calibration_masters') else 'no'}**, raw flats/darks: "
            f"**{'yes' if s.get('include_calibration_frames') else 'no'}**; corrected masters: "
            f"**{'yes' if s.get('include_processed') else 'no'}**, colour: **{'yes' if s.get('include_color') else 'no'}**; "
            f"only plate solved: **{'yes' if s.get('only_solved') else 'no'}**"
            + (f"; sessions {', '.join(s['sessions'])}" if s.get("sessions") else "")
            + (f"; earlier set {log['dataset'].get('label')}" if log.get("dataset") else "")
            + f". {c.get('files', len(log.get('files') or []))} files.")
        st.code(" ".join(f'"{a}"' if " " in a else a for a in log.get("command") or []), language="bash")
        try:
            opts = export_log.recreate_options(config, log)
        except Exception as e:
            st.caption(f"Can't make it again: {e}")
            return
        if opts.get("note"):
            st.warning(opts["note"])
        argv = jobs.pipeline_argv("export", target_name, like=log["id"])
        size_opts = dict(raw_lights=opts["include_raw_lights"], calibrated_lights=opts["include_calibrated_lights"],
                         with_calibration=opts["include_calibration_masters"],
                         calibration_frames=opts["include_calibration_frames"], rejected=opts["include_rejected"],
                         separate_rejected=opts["separate_rejected"], processed=opts["include_processed"],
                         color_images=opts["include_color"], only_solved=opts["only_solved"], dataset=opts["dataset"])
        if st.button("Recreate this export", key=f"elog_go_{target_name}", disabled=busy,
                     help="Exports again with these settings (the zip goes where a new export of these "
                          "masters would)"):
            _launch_checked(f"elog_{target_name}_size", argv, target_name, size_opts, opts.get("sessions"))
        render_size_prompt(f"elog_{target_name}_size")


def render_server_panel():
    """Sidebar > Server: restart skystack_server.py (password-protected for other devices)
    and, on the server PC only, set the restart password."""
    from skystack import admin, jobs

    if VISITOR.role not in ("owner", "collaborator"):
        return
    with st.sidebar.expander("Server", expanded=False):
        status = admin.server_status()
        if status is None:
            st.caption("skystack_server.py isn't running (this dashboard was started on its own), so it "
                       "can't be restarted from here.")
        else:
            st.caption(f"skystack_server.py running since {status['started'].replace('T', ' ')} (pid {status['pid']}).")
            running = jobs.running_job()
            if running:
                st.caption(f"A **{running['stage']}** job is running; it keeps running through a restart.")
            needs = admin.restart_needs_password(VISITOR)
            pw = st.text_input("Password", type="password", key="restart_pw") if needs else None
            if st.button("Restart server", key="restart_server",
                         help="Restarts the dashboard and the web triage server so code changes take effect. "
                              "This page reloads by itself after about 10 seconds; other open pages are asked to."):
                try:
                    admin.request_restart(VISITOR, pw)
                    st.html(restart_notice.asked_html(), unsafe_allow_javascript=True)
                    st.success("SUCCESS Restart requested. This page reloads by itself in about 10 seconds; "
                               "other open pages are asked to reload.")
                except PermissionError as e:
                    st.error(f"**FAIL** {e}")
                except RuntimeError as e:
                    st.error(f"**FAIL** {e}")
        if VISITOR.local:   # changing the password: this PC only (admin.set_password checks this too)
            st.markdown("**Restart password**")
            st.caption("Asked of other devices before a restart. "
                       + ("A password is set." if admin.has_password() else "No password is set (default).")
                       + " Only this computer can change it.")
            new = st.text_input("New password (empty = no password)", type="password", key="new_restart_pw")
            again = st.text_input("Repeat", type="password", key="new_restart_pw2")
            if st.button("Save password", key="save_restart_pw"):
                if new != again:
                    st.error("**FAIL** The two entries don't match.")
                else:
                    admin.set_password(VISITOR, new or None)
                    st.success("SUCCESS " + ("Password saved." if new else "Password removed."))


# ---------------------------------------------------------------------------
# Dark frames page
# ---------------------------------------------------------------------------

@st.cache_data(ttl=600, show_spinner=False)
def _master_darks(db_mtime: float) -> list:
    from skystack import darks
    return darks.master_darks(DB_PATH)


@st.cache_data(ttl=1800, show_spinner=False)
def _light_settings(config_items: tuple, since_iso: str) -> dict:
    from datetime import date
    from skystack import darks, layout
    cfg = dict(config_items)
    return darks.light_settings([layout.light_dir(cfg, t) for t in layout.target_names(cfg)],
                                date.fromisoformat(since_iso))


def _dark_chart(group: list, max_age: float):
    """Exposure against months since taken for one temperature/gain/offset; masters past
    the threshold as red crosses, the threshold as a dashed line."""
    import altair as alt

    rows = [{"Months since taken": m["age_months"], "Exposure (s)": m["exposure"],
             "Status": f"Older than {max_age:g} months" if m["age_months"] > max_age else "Current",
             "Master": m["name"], "Taken": m["taken"].isoformat(), "Frames": m["frames"] or None}
            for m in group if m["age_months"] is not None and m["exposure"]]
    if not rows:
        return None
    data = pd.DataFrame(rows)
    status = alt.Scale(domain=["Current", f"Older than {max_age:g} months"], range=["#2f6db3", "#d62728"])
    shape = alt.Scale(domain=["Current", f"Older than {max_age:g} months"], range=["circle", "cross"])
    xmax = max(max_age * 1.15, float(data["Months since taken"].max()) * 1.08 + 0.5)
    points = alt.Chart(data).mark_point(size=90, filled=True, strokeWidth=2, opacity=0.9).encode(
        x=alt.X("Months since taken:Q", title="Months since taken", scale=alt.Scale(domain=[0, xmax])),
        y=alt.Y("Exposure (s):Q", title="Exposure (s)", scale=alt.Scale(type="log"),
                axis=alt.Axis(values=[1, 3, 10, 30, 60, 120, 300, 600, 1200], grid=True)),
        color=alt.Color("Status:N", scale=status, legend=alt.Legend(orient="bottom", title=None)),
        shape=alt.Shape("Status:N", scale=shape, legend=None),
        tooltip=["Master", "Taken", "Months since taken", "Exposure (s)", "Frames", "Status"],
    )
    rule = alt.Chart(pd.DataFrame({"x": [max_age]})).mark_rule(strokeDash=[5, 4], strokeWidth=2, color="#d62728").encode(x=alt.X("x:Q", title="Months since taken"))
    return (rule + points).properties(height=230)


def render_darks_page(config: dict) -> None:
    """Master darks: which ones to take again (top), their age per temperature/gain/offset,
    and the full list."""
    from datetime import date
    from skystack import darks

    opts = darks.settings(config)
    max_age, recent = float(opts["max_age_months"]), float(opts["recent_lights_months"])
    since = date.fromordinal(date.today().toordinal() - int(recent * darks.DAYS_PER_MONTH))
    with st.spinner("Reading the master darks and the recent lights…"):
        masters = _master_darks(DB_PATH.stat().st_mtime if DB_PATH.exists() else 0.0)
        lights = _light_settings(_config_key(config), since.isoformat())
    if not masters:
        st.info("No master darks in the database yet: stack some (**Integrate calibration frames** on the Targets page, or `python run_routine.py masters`).")
        return

    todo = darks.darks_to_take(masters, lights, config)
    st.markdown("### Darks to take")
    if todo:
        n_frames = sum(r["frames"] for r in todo)
        st.warning(f"**{len(todo)} dark set{'s' if len(todo) != 1 else ''} to take** ({n_frames} frames): settings the lights "
                   f"of the last {recent:g} months use, with no master dark or only one older than {max_age:g} months. "
                   "Calibration matches gain, offset, exposure and set temperature exactly.")
        st.dataframe(pd.DataFrame([{
            "Temperature (°C)": r["temperature"], "Gain": r["gain"], "Offset": r["offset"],
            "Exposure (s)": r["exposure"], "Frames to take": r["frames"], "Why": r["reason"],
            "Newest master": str(r["newest"]) if r["newest"] else "none", "Lights using it": r["lights"], "Last light": r["last_night"],
            "Targets": r["targets"]} for r in todo]), hide_index=True, width="stretch")
        st.caption("Frames to take: as many as the newest master of that setting had (PixInsight's integration "
                   f"history or NCOMBINE), else {opts['frames_per_master']} (darks.frames_per_master); ? in the "
                   "list below: not recorded.")
    else:
        st.success(f"SUCCESS Every setting the lights of the last {recent:g} months use has a master dark "
                   f"under {max_age:g} months old.")

    groups = darks.dark_groups(masters)
    st.markdown("### Age of the master darks")
    st.caption(f"One plot per temperature, gain and offset: exposure (log scale) against months since the darks were "
               f"taken. Red crosses are older than {max_age:g} months (dashed line).")
    keys = list(groups)
    for row in range(0, len(keys), 3):
        cols = st.columns(3)
        for col, key in zip(cols, keys[row:row + 3]):
            with col:
                st.markdown(f"**{darks.group_label(*key)}**")
                chart = _dark_chart(groups[key], max_age)
                if chart is None:
                    st.caption("No dated masters.")
                else:
                    st.altair_chart(chart, width="stretch")

    st.markdown(f"### All master darks ({len(masters)})")
    st.dataframe(pd.DataFrame([{
        "Master": m["name"], "Temperature (°C)": m["temperature"], "Gain": m["gain"], "Offset": m["offset"],
        "Exposure (s)": m["exposure"], "Taken": m["taken"], "Months old": m["age_months"],
        "Frames": m["frames"] or None, "Formats": m["formats"],
        "Status": "" if m["age_months"] is None else (f"older than {max_age:g} months" if m["age_months"] > max_age else "current"),
    } for m in sorted(masters, key=lambda m: m["taken"] or date.min, reverse=True)]), hide_index=True, width="stretch")


def render_unusable_masters(config: dict) -> None:
    """Calibration page: master flats and darks calibration can never pick (skystack/master_audit.py),
    found when asked (Check), and removing them (owner)."""
    from datetime import datetime as _dt

    from skystack import master_audit as MA

    st.markdown("### Masters calibration can't use")
    st.caption("Master flats and darks that calibration skips every time: no GAIN or OFFSET in the header "
               "(both must match the light's), no date, a flat with no FILTER or a dark with no EXPTIME, or a "
               "`.fits` copy of an `.xisf` master (only `.xisf` masters are matched; client exports convert "
               "the `.xisf` when FITS is asked for, and use it where an old calibration log names the copy). "
               "Their raw frames are in `USED/`, so stacking doesn't make them again.")
    scan = st.session_state.get("unusable_scan")
    if st.button("Check again" if scan else "Check the master folders", key="unusable_check",
                 help="Reads the master index (and the headers of masters it left out): a few seconds"):
        with st.spinner("Checking the master flats and darks…"):
            st.session_state["unusable_scan"] = scan = {"found": MA.check(config),
                                                        "when": _dt.now().strftime("%H:%M")}
        st.session_state.pop("unusable_sure", None)
    if not scan:
        st.caption("Not checked yet.")
        return
    found = scan["found"]
    if not found:
        st.success(f"Checked at {scan['when']}: every master flat and dark can be matched.")
        return
    groups = {"header": [x for x in found if not MA.is_twin(x)], "twin": [x for x in found if MA.is_twin(x)]}
    titles = {"header": "Missing what calibration matches on", "twin": "FITS copies of XISF masters"}
    c = st.columns(2)
    for col, (k, items) in zip(c, groups.items()):
        col.metric(titles[k], f"{len(items)}", f"{sum(x['bytes'] for x in items) / 1e9:.1f} GB", delta_color="off")
    picked = []
    for k, items in groups.items():
        if not items:
            continue
        with st.expander(f"{titles[k]}: {len(items)} ({sum(x['bytes'] for x in items) / 1e9:.1f} GB)",
                         expanded=k == "header"):
            table = pd.DataFrame([{
                "Remove": True, "Kind": x["kind"].title(), "Master": x["name"], "Why": "; ".join(x["reasons"]),
                "Filter": x["header"].get("filter"), "Gain": x["header"].get("gain"),
                "Offset": x["header"].get("offset"), "Exposure (s)": x["header"].get("exptime"),
                "Night": x["header"].get("date"), "MB": round(x["bytes"] / 1e6), "path": x["path"]}
                for x in sorted(items, key=lambda x: (x["kind"] != "FLAT", x["name"].lower()))])
            edited = st.data_editor(table, hide_index=True, width="stretch", key=f"unusable_ed_{k}",
                                    column_order=[c for c in table.columns if c != "path"],
                                    disabled=[c for c in table.columns if c != "Remove"],
                                    column_config={"Remove": st.column_config.CheckboxColumn(width="small")})
            picked += list(edited.loc[edited["Remove"], "path"])
    st.caption(f"Checked at {scan['when']}. Removals are logged in `{MA.log_path(config)}`.")
    if VISITOR.role != "owner":
        st.caption("Only the owner can remove masters.")
        return
    size = sum(x["bytes"] for x in found if x["path"] in set(picked)) / 1e9
    c1, c2 = st.columns(2)
    permanent = c1.checkbox("Delete permanently", key="unusable_permanent",
                            help="Frees the space now. Otherwise they go to the Recycle Bin (which Windows may "
                                 "empty or refuse past its size limit).")
    sure = c2.checkbox(f"Yes, remove these {len(picked)} ({size:.1f} GB)", key="unusable_sure",
                       disabled=not picked)
    if st.button(f"Remove {len(picked)} master{'s' if len(picked) != 1 else ''}", type="primary",
                 key="unusable_go", disabled=not (picked and sure)):
        with st.spinner(f"Removing {len(picked)} masters…"):
            try:
                r = MA.remove(config, picked, by=VISITOR.login or "owner", permanent=permanent)
            except RuntimeError as e:
                st.error(str(e))
                return
        st.session_state["flash"] = (f"Removed {len(r['removed'])} master(s), {r['bytes'] / 1e9:.1f} GB ({r['how']})"
                                     + (f"; {len(r['failed'])} couldn't be removed" if r["failed"] else "")
                                     + (f"; {len(r['kept'])} kept (usable now)" if r["kept"] else ""))
        st.session_state.pop("unusable_scan", None)
        st.session_state.pop("unusable_sure", None)
        st.cache_data.clear()
        st.rerun()


def render_small_flat_batches(config: dict) -> None:
    """Calibration page: raw flat batches with too few frames to stack (skystack/small_flats.py),
    found when asked (Check), and removing them (owner)."""
    from datetime import datetime as _dt

    from skystack import small_flats as SF

    n = SF.min_frames(config)
    st.markdown("### Flat batches too small to stack")
    st.caption(f"Raw flats waiting in `{config.get('flat_base_dir')}` whose batch (same night, filter, exposure, "
               f"gain, offset and rotation) has fewer than {n} frames (`flat_min_frames`). No master is made from "
               "them, so they stay in the folder and the masters stage reports them every time.")
    scan = st.session_state.get("small_flats_scan")
    if st.button("Check again" if scan else "Check the flats folder", key="small_flats_check",
                 help="Reads the header of every raw flat not stacked yet"):
        with st.spinner("Reading the raw flats…"):
            st.session_state["small_flats_scan"] = scan = {"found": SF.check(config),
                                                           "when": _dt.now().strftime("%H:%M")}
        st.session_state.pop("small_flats_sure", None)
    if not scan:
        st.caption("Not checked yet.")
        return
    found = scan["found"]
    if not found:
        st.success(f"Checked at {scan['when']}: every flat batch has at least {n} frames.")
        return
    total = sum(b["bytes"] for b in found)
    st.metric("Too-small batches", f"{len(found)}",
              f"{sum(len(b['files']) for b in found)} flats · {total / 1e6:.0f} MB", delta_color="off")
    table = pd.DataFrame([{
        "Remove": True, "Night": b["night"], "Filter": b["filter"], "Exposure (s)": b["exptime"],
        "Gain": b["gain"], "Offset": b["offset"], "Rotation": b["rotation"], "Flats": len(b["files"]),
        "MB": round(b["bytes"] / 1e6, 1), "Folder": ", ".join(b["folders"]), "i": i}
        for i, b in enumerate(found)])
    edited = st.data_editor(table, hide_index=True, width="stretch", key="small_flats_ed",
                            column_order=[c for c in table.columns if c != "i"],
                            disabled=[c for c in table.columns if c != "Remove"],
                            column_config={"Remove": st.column_config.CheckboxColumn(width="small")})
    picked = [found[i] for i in edited.loc[edited["Remove"], "i"]]
    files = [f for b in picked for f in b["files"]]
    st.caption(f"Checked at {scan['when']}. Removals are logged in `{SF.log_path(config)}`.")
    if VISITOR.role != "owner":
        st.caption("Only the owner can remove flats.")
        return
    size = sum(b["bytes"] for b in picked) / 1e6
    c1, c2 = st.columns(2)
    permanent = c1.checkbox("Delete permanently", key="small_flats_permanent",
                            help="Frees the space now. Otherwise they go to the Recycle Bin.")
    sure = c2.checkbox(f"Yes, remove these {len(files)} flats ({size:.0f} MB)", key="small_flats_sure",
                       disabled=not files)
    if st.button(f"Remove {len(files)} flat{'s' if len(files) != 1 else ''} from {len(picked)} batch"
                 f"{'es' if len(picked) != 1 else ''}", type="primary", key="small_flats_go",
                 disabled=not (files and sure)):
        with st.spinner(f"Removing {len(files)} flats…"):
            try:
                r = SF.remove(config, files, by=VISITOR.login or "owner", permanent=permanent)
            except RuntimeError as e:
                st.error(str(e))
                return
        st.session_state["flash"] = (f"Removed {len(r['removed'])} flat(s), {r['bytes'] / 1e6:.0f} MB ({r['how']})"
                                     + (f"; {len(r['failed'])} couldn't be removed" if r["failed"] else "")
                                     + (f"; {len(r['kept'])} kept (their batch is big enough now)"
                                        if r["kept"] else ""))
        st.session_state.pop("small_flats_scan", None)
        st.session_state.pop("small_flats_sure", None)
        st.rerun()


# ---------------------------------------------------------------------------
# Sign-in and accounts
# ---------------------------------------------------------------------------

def render_sign_in() -> None:
    """A remote device that isn't signed in: SkyStack username and password. The device
    is then remembered by its address, so it isn't asked again."""
    from skystack import accounts

    st.markdown("### Sign in")
    st.caption(f"Use your SkyStack account. This device is then remembered for {ACCESS.remember_days} days "
               "(by its address), so you won't be asked again here. Each of your devices signs in once.")
    with st.form("sign_in"):
        username = st.text_input("Username", autocomplete="username")
        password = st.text_input("Password", type="password", autocomplete="current-password")
        submitted = st.form_submit_button("Sign in", type="primary")
    if submitted:
        try:
            accounts.sign_in(username, password, VISITOR.address, VISITOR.tailscale_login,
                             path=ACCESS._users_file())
            st.rerun()
        except PermissionError as e:
            st.error(f"**FAIL** {e}")
    st.caption("No account yet? Ask the owner of this SkyStack to create one.")


def render_account_panel() -> None:
    """Sidebar > Account, for a signed-in remote visitor: change password, sign out of this device."""
    from skystack import accounts

    if VISITOR.local or not VISITOR.login:
        return
    with st.sidebar.expander("Account", expanded=False):
        n = len(accounts.devices(VISITOR.login, ACCESS._users_file()))
        st.caption(f"Signed in on {n} device{'s' if n != 1 else ''}; this one is {VISITOR.address}.")
        if st.button("Sign out of this device", key="sign_out"):
            accounts.sign_out(VISITOR.address, ACCESS._users_file())
            st.rerun()
        st.markdown("**Change password**")
        current = st.text_input("Current password", type="password", key="pw_current")
        new = st.text_input("New password (8+ characters)", type="password", key="pw_new")
        again = st.text_input("Repeat", type="password", key="pw_again")
        if st.button("Change password", key="pw_change"):
            if new != again:
                st.error("**FAIL** The two entries don't match.")
            else:
                try:
                    accounts.set_password(VISITOR, VISITOR.login, new, current, ACCESS._users_file())
                    st.success("SUCCESS Password changed.")
                except (PermissionError, ValueError) as e:
                    st.error(f"**FAIL** {e}")


SWITCH_STATUS = {"ok": "success", "reverted": "warning", "failed": "error", "broken": "error"}


def render_test_page() -> None:
    """Test (owner only): run the server on another git branch, e.g. a feature branch before
    it's merged into main. skystack/branches.py does the switch, the check and the way back."""
    from skystack import admin, branches, jobs

    st.markdown("### Test a branch")
    st.caption("Switch the server to another git branch, e.g. a feature branch before it's merged into main. "
               "The server restarts on it; if its dashboard doesn't come up, it goes back to the branch it "
               "was on by itself. Running jobs must finish first. Uncommitted changes go along to the other "
               "branch (or, where they'd clash with it, stop the switch).")
    try:
        current = branches.current_branch()
        all_branches = branches.list_branches()
        changed = branches.uncommitted()
    except branches.SwitchError as e:
        st.error(f"**FAIL** git: {e}")
        return
    here = next((b for b in all_branches if b["current"]), None)
    line = f"Running on **{current or 'no branch (detached HEAD)'}**"
    if here:
        line += f" · `{branches.git('rev-parse', '--short', 'HEAD', check=False)}` {here['subject']}"
        if here["upstream"] and (here["ahead"] or here["behind"]):
            line += f" · vs GitHub: {here['ahead']} ahead, {here['behind']} behind"
    st.markdown(line)
    if changed:
        st.caption(f"Uncommitted changes ({len(changed)}): " + ", ".join(f"`{c}`" for c in changed[:12])
                   + (" …" if len(changed) > 12 else ""))

    last = branches.last_switch()
    if last:
        kind = SWITCH_STATUS.get(last.get("status"), "info")
        head = (f"Last switch {str(last.get('time', '')).replace('T', ' ')}: {last.get('from')} → "
                f"{last.get('to')}, **{last.get('status')}**")
        getattr(st, kind)(head)
        with st.expander("Log of the last switch"):
            st.code("\n".join(last.get("log") or []) or "(empty)", language=None)

    if st.button("Check GitHub for branches", key="branches_fetch",
                 help="git fetch: new branches and commits pushed to GitHub"):
        try:
            with st.spinner("Fetching…"):
                branches.fetch()
            st.rerun()
        except branches.SwitchError as e:
            st.error(f"**FAIL** {e}")

    st.dataframe([{
        "Branch": ("▶ " if b["current"] else "") + b["name"],
        "Where": " + ".join(w for w, on in (("this PC", b["local"]), ("GitHub", b["remote"])) if on),
        "Last commit": str(b.get("date") or "")[:16].replace("T", " "),
        "Message": b.get("subject"),
        "vs main": "" if b["name"] == branches.MAIN else f"{b['ahead_main']} ahead, {b['behind_main']} behind",
        "Test page": "yes" if b["has_test_page"] else "no",
    } for b in all_branches], hide_index=True, width="stretch")

    status = admin.server_status()
    if status is None:
        st.warning("skystack_server.py isn't running (this dashboard was started on its own), so it can't "
                   "switch branches from here.")
        return
    running = jobs.running_job()
    if running:
        st.info(f"A **{running['stage']}** job is running: switch once it's done.")

    by_name = {b["name"]: b for b in all_branches}
    others = [b["name"] for b in all_branches if not b["current"]]
    pull = bool(here and here["upstream"] and here["behind"] and not here["ahead"])
    choices = ([current] if pull else []) + others
    if not choices:
        st.caption("No other branch to switch to.")
        return
    default = next((n for n in choices if n != branches.MAIN), choices[0])
    pick = st.selectbox("Branch", choices, index=choices.index(default), key="branch_pick",
                        format_func=lambda n: f"{n} (update: {by_name[n]['behind']} new commit(s) on GitHub)"
                        if n == current else n)
    chosen = by_name[pick]
    if not chosen["has_test_page"]:
        st.warning(f"**{pick} has no Test page** (it was made before this one), so you can't switch back from "
                   f"the dashboard while it runs. To come back, on this PC: `git switch {current or branches.MAIN}`"
                   ", then Restart server in the sidebar.")
    if chosen["name"] != branches.MAIN and chosen["behind_main"]:
        st.caption(f"{pick} is {chosen['behind_main']} commit(s) behind main: what's been added to main since "
                   "isn't in it.")
    needs = admin.restart_needs_password(VISITOR)
    pw = st.text_input("Restart password", type="password", key="branch_pw") if needs else None
    label = f"Update {pick} and restart" if pick == current else f"Switch to {pick} and restart"
    if st.button(label, type="primary", key="branch_switch", disabled=bool(running),
                 help="The server checks the branch's dashboard, then restarts on it (about a minute). This page "
                      "reloads by itself; other open pages are asked to."):
        try:
            branches.request_switch(VISITOR, pick, pw)
            st.html(restart_notice.asked_html(), unsafe_allow_javascript=True)
            st.success(f"SUCCESS Switching to {pick}. The dashboard is down for about a minute while it's checked "
                       "and restarted; this page reloads by itself.")
        except (PermissionError, ValueError, RuntimeError, branches.SwitchError) as e:
            st.error(f"**FAIL** {e}")


def render_users_page() -> None:
    """Accounts (server PC only): who can sign in, their role and devices."""
    from skystack import accounts

    path = ACCESS._users_file()
    all_users = accounts.users(path)
    st.markdown("### Users")
    st.caption("Everyone except this computer signs in with an account. A device stays signed in for "
               f"{ACCESS.remember_days} days after its last visit (remote_access.remember_days). Collaborators "
               "can use the dashboard inside the access windows; owners any time. Only this computer can "
               "manage accounts.")
    legacy = sorted({*ACCESS.owners, *ACCESS.collaborators} - set(all_users))
    if legacy:
        st.info("These logins in config.yaml (remote_access.owners / collaborators) have no account yet, so they "
                "can't sign in: " + ", ".join(legacy) + ". Create one for each (their auto_run is the default "
                "below).")

    if all_users:
        rows = []
        for u, e in sorted(all_users.items()):
            devs = accounts.devices(u, path)
            rows.append({"Username": u, "Name": e.get("name"), "Role": e.get("role"),
                         "Jobs start without approval": e.get("role") == "owner" or bool(e.get("auto_run")),
                         "Devices": len(devs), "Last seen": (devs[0].get("last_seen") or "").replace("T", " ") if devs else "",
                         "Created": (e.get("created") or "").replace("T", " ")})
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    else:
        st.caption("No accounts yet.")

    with st.expander("Add an account", expanded=not all_users):
        with st.form("add_user", clear_on_submit=True):
            c1, c2 = st.columns(2)
            username = c1.text_input("Username", help="Letters, digits and . _ @ + - (an email address works)",
                                     value=legacy[0] if legacy else "")
            name = c2.text_input("Name", help="Shown in the sidebar and on job lines")
            c3, c4 = st.columns(2)
            role = c3.selectbox("Role", list(accounts.ROLES), index=1,
                                help="owner: everything, any time. collaborator: inside the access windows.")
            auto_run = c4.checkbox("Their jobs start without my approval",
                                   value=bool(ACCESS.collaborators.get(legacy[0], {}).get("auto_run")) if legacy else False)
            p1, p2 = st.columns(2)
            pw = p1.text_input("Password (8+ characters)", type="password")
            pw2 = p2.text_input("Repeat", type="password")
            if st.form_submit_button("Create account", type="primary"):
                if pw != pw2:
                    st.error("**FAIL** The two passwords don't match.")
                else:
                    try:
                        accounts.add_user(VISITOR, username, pw, name, role, auto_run, path)
                        st.session_state["flash"] = (f"SUCCESS Account {username.strip().lower()} created. Give them "
                                                     "the username and password; they can change it after signing in.")
                        st.rerun()
                    except (PermissionError, ValueError) as e:
                        st.error(f"**FAIL** {e}")

    if not all_users:
        return
    st.markdown("#### Manage an account")
    who = st.selectbox("Account", sorted(all_users), key="manage_user")
    e = all_users[who]
    c1, c2, c3, c4 = st.columns(4)
    new_name = c1.text_input("Name", value=e.get("name") or "", key=f"name_{who}")
    new_role = c2.selectbox("Role", list(accounts.ROLES), index=list(accounts.ROLES).index(e.get("role", "collaborator")),
                            key=f"role_{who}")
    new_auto = c3.checkbox("Jobs start without approval", value=bool(e.get("auto_run")), key=f"auto_{who}",
                           disabled=new_role == "owner")
    new_sched = c4.checkbox("May turn the daily transfer on/off", value=bool(e.get("manage_schedule")),
                            key=f"sched_{who}", disabled=new_role == "owner",
                            help="The owner always may. Also lets them cancel the queued daily transfer.")
    if st.button("Save changes", key=f"save_{who}"):
        accounts.update_user(VISITOR, who, path, name=new_name, role=new_role, auto_run=new_auto,
                             manage_schedule=new_sched)
        st.success("SUCCESS Saved.")
        st.rerun()

    st.markdown("**Devices signed in**")
    devs = accounts.devices(who, path)
    if not devs:
        st.caption("None.")
    for d in devs:
        d1, d2 = st.columns([4, 1])
        d1.caption(f"{d['address']}" + (f" · Tailscale {d['tailscale_login']}" if d.get("tailscale_login") else "")
                   + f" · signed in {d['signed_in'].replace('T', ' ')} · last seen {d['last_seen'].replace('T', ' ')}")
        if d2.button("Sign out", key=f"out_{who}_{d['address']}"):
            accounts.sign_out(d["address"], path)
            st.rerun()

    r1, r2 = st.columns(2)
    with r1:
        st.markdown("**Reset password**")
        npw = st.text_input("New password (8+ characters)", type="password", key=f"reset_{who}")
        if st.button("Reset", key=f"reset_btn_{who}"):
            try:
                accounts.set_password(VISITOR, who, npw, path=path)
                st.success("SUCCESS Password reset.")
            except (PermissionError, ValueError) as err:
                st.error(f"**FAIL** {err}")
    with r2:
        st.markdown("**Remove account**")
        sure = st.checkbox(f"Remove {who} and sign out their devices", key=f"rm_sure_{who}")
        if st.button("Remove", key=f"rm_{who}", disabled=not sure):
            accounts.remove_user(VISITOR, who, path)
            st.rerun()


def render_sidebar():
    from skystack import jobs

    st.sidebar.markdown(f"**Signed in:** {VISITOR.label} · {VISITOR.role}")
    if VISITOR.on_this_pc and not VISITOR.local:
        st.sidebar.warning("Test mode: this tab acts as this login (`?as=` in the address, or "
                           "`skystack_server.py --act-as`). Open the dashboard without it to be the owner.")
    st.sidebar.caption(ACCESS.status_text())
    render_account_panel()
    render_server_panel()
    render_schedule_panel()
    render_full_auto_switch()
    render_zip_cleanup_panel()
    if VISITOR.role == "owner" and ACCESS.enabled:
        with st.sidebar.expander("Remote access"):
            ov = ACCESS.override()
            labels = {"auto": "Follow the schedule", "open": "Open now", "closed": "Closed now"}
            mode = st.radio("Collaborator access", list(labels), format_func=labels.get,
                            index=list(labels).index(ov["mode"]), key="ra_mode")
            hours = st.number_input("For how many hours (0 = until changed)", 0, 72, 0, key="ra_hours",
                                    disabled=mode == "auto")
            if st.button("Apply", key="ra_apply"):
                from datetime import datetime, timedelta
                ACCESS.set_override(mode, datetime.now() + timedelta(hours=hours) if hours and mode != "auto" else None,
                                    by=VISITOR.login or "owner")
                st.rerun()
            if ACCESS.collaborators:
                st.caption("Collaborators: " + ", ".join(
                    f"{c} ({'runs on its own' if o.get('auto_run') else 'needs approval'})"
                    for c, o in ACCESS.collaborators.items()))
            else:
                st.caption("No collaborators yet (remote_access.collaborators in config.yaml).")

    running = jobs.running_job()
    st.sidebar.markdown("**Running**")
    if running is None:
        st.sidebar.caption("No job running.")
    else:
        box = st.sidebar.container(border=True)
        box.markdown(_job_line(running) + (f" · {running['target']}" if running.get("target") else ""))
        if _may_manage(running):
            if box.button("Cancel job", key=f"side_cancel_{running['id']}",
                          help="Stops the job and everything it started, PixInsight included. Use it if "
                               "PixInsight hangs ('Not responding'); if PixInsight crashes, the job "
                               "notices and stops on its own."):
                try:
                    jobs.cancel_job(running["id"])
                except RuntimeError as e:
                    st.sidebar.warning(str(e))
                st.rerun()

    waiting = jobs.waiting_jobs()
    st.sidebar.markdown(f"**Requests** ({len(waiting)})")
    if not waiting:
        st.sidebar.caption("Nothing waiting.")
    for j in waiting:
        box = st.sidebar.container(border=True)
        box.markdown(_job_line(j))
        box.caption(" ".join(j["argv"]))
        cols = box.columns(3)
        if j["status"] == "awaiting_approval" and VISITOR.role == "owner":
            if cols[0].button("Approve", key=f"ok_{j['id']}"):
                jobs.approve_request(j["id"], by=VISITOR.login or "owner")
                jobs.start_next_queued(may_start=ACCESS.may_start)
                st.rerun()
            if cols[1].button("Reject", key=f"no_{j['id']}"):
                jobs.reject_request(j["id"], by=VISITOR.login or "owner")
                st.rerun()
        if _may_manage(j) and cols[2].button("Cancel", key=f"x_{j['id']}"):
            jobs.cancel_job(j["id"])
            st.rerun()


config = load_config(REPO_ROOT / "config.yaml")

from skystack import jobs as _jobs, restart_notice  # noqa: E402
from skystack.remote_access import AccessConfig, identify, may_use_dashboard  # noqa: E402

ACCESS = AccessConfig.from_config(config)
VISITOR = identify(st.context.headers, ACCESS, act_as=st.query_params.get("as"),   # ?as=: test a login
                   address=st.context.ip_address)
_ok, _why = may_use_dashboard(VISITOR, ACCESS)
with st.container(key="restart_watch"):   # before any st.stop(): every page, the sign-in included
    st.html(restart_notice.watch_html(restart_notice.server_id()), unsafe_allow_javascript=True)
st.title("SkyStack")
if VISITOR.role == "signed-out":
    render_sign_in()
    st.stop()
if not _ok:
    st.error(_why)
    st.caption(ACCESS.status_text())
    st.stop()

_jobs.start_next_queued(may_start=ACCESS.may_start)   # move the queue along, even without skystack_server.py
try:
    _seen_jobs = _jobs_signature()
except Exception:
    _seen_jobs = ((), ())
st.fragment(render_job_watch, run_every=5)(_seen_jobs)   # e.g. a submitted review's follow-up job
render_sidebar()
if "flash" in st.session_state:
    st.toast(st.session_state.pop("flash"))
PAGES = {"targets": "Targets", "darks": "Calibration", **({"users": "Users"} if VISITOR.local else {}),
         **({"test": "Test"} if VISITOR.role == "owner" else {})}
_page = st.segmented_control("Page", list(PAGES), format_func=PAGES.get, label_visibility="collapsed",
                             default=st.query_params.get("page") if st.query_params.get("page") in PAGES else "targets",
                             key="page")
if _page is None:   # clicking the selected one again unselects it: stay where we were
    _page = st.query_params.get("page") if st.query_params.get("page") in PAGES else "targets"
if _page in ("darks", "users", "test"):
    st.query_params["page"] = _page
    if _page == "darks":
        render_darks_page(config)
        render_unusable_masters(config)
        render_small_flat_batches(config)
    elif _page == "test":
        render_test_page()
    else:
        render_users_page()
    st.stop()
if "page" in st.query_params:
    del st.query_params["page"]
_active_job = _jobs.running_job()
_transfer_busy = _active_job is not None and _active_job.get("stage") in ("transfer", "daily")
_masters_busy = _active_job is not None and _active_job.get("stage") == "masters"
col1, col2, col3 = st.columns([1, 1, 3])
with col1:
    if st.button("Rescan targets", type="primary"):
        with st.spinner("Scanning target directories..."):
            n_targets = rescan()
        st.success(f"SUCCESS Refreshed {n_targets} targets.")
        st.rerun()
with col2:
    if st.button("Transfer from Dropbox",
                 help=f"Move new files from {config.get('dropbox_source')} to "
                      f"{config.get('local_target')} (runs in the background; "
                      "targets are rescanned when it finishes)"):
        _launch(["transfer"])
    _masters_active = any(j.get("stage") == "masters"
                          and (j["status"] == "running" or j["status"] in _jobs.WAITING_STATUSES)
                          for j in _jobs.list_jobs())
    if st.button("Integrate calibration frames", disabled=_masters_active,
                 help=f"Stack the new flats in {config.get('flat_base_dir')} and darks in "
                      f"{config.get('dark_base_dir')} into masters with PixInsight and index them (runs in the "
                      "background). Frames already stacked (USED folders) are left alone; the ones "
                      "stacked now move there."):
        _launch(["masters"])
with col3:
    st.fragment(render_transfer_panel, run_every=3 if _transfer_busy else None)(_transfer_busy)
    st.fragment(render_masters_panel, run_every=3 if _masters_busy else None)(_masters_busy)

df = load_targets_df()
if df.empty:
    st.info("No targets yet. Click **Rescan targets** to scan your LIGHT directory.")
    st.stop()

@st.cache_data(ttl=60, show_spinner=False)
def _latest_sessions(config_items: tuple, names: tuple) -> dict:
    from skystack import layout
    from skystack.target_summary import latest_session
    return {n: latest_session(layout.light_dir(dict(config_items), n)) for n in names}


@st.cache_data(ttl=60, show_spinner=False)
def _triage_todo(config_items: tuple, names: tuple) -> list:
    from skystack import pipeline as P
    return P.triage_todo(dict(config_items), names)


def render_daily_notice() -> None:
    """Top-of-page notice after the daily transfer: the targets whose new lights were
    calibrated, each with a button to continue the pipeline, and the job's log."""
    from skystack import jobs, schedule

    todo = schedule.to_continue()
    result = schedule.last_result()
    if not todo or not result:
        return
    when = str(result.get("ended") or result.get("started") or "")[:16].replace("T", " ")
    with st.container(border=True):
        st.markdown(f"**New lights calibrated by the daily transfer** ({when}). Continue the pipeline "
                    "(measure, reference, register, then triage) for:")
        for t in todo:
            c1, c2 = st.columns([3, 1])
            text = f"**{t['target']}**: {t['calibrated']} of {t['new_lights']} new lights calibrated"
            if t.get("status") != "ok":
                text += f" · {t.get('skipped', 0)} skipped, {t.get('failed', 0)} failed ({t.get('error', '')})"
            c1.markdown(text)
            mode = _default_mode_for(config, t["target"])
            if c2.button("Continue pipeline", key=f"daily_go_{t['target']}", type="primary",
                         help="Run pipeline from step 4 with the default settings; triage: " + mode
                              + (" (the suggested cuts, then on to the colour image; no client export)"
                                 if mode == "auto" else "")):
                schedule.mark(target=t["target"], by=VISITOR.login)
                _launch(jobs.pipeline_argv("run", t["target"], skip_transfer=True, skip_masters=True,
                                           skip_calibrate=True, triage_mode=mode))
        notes = [f"transfer {result['transfer']}"] if result.get("transfer") != "ok" else []
        notes += [f"calibration masters {result['masters']}"] if result.get("masters") != "ok" else []
        if notes:
            st.warning("Daily job: " + "; ".join(notes))
        job = None
        if result.get("job_id"):
            try:
                job = jobs.read_job(result["job_id"])
            except (OSError, ValueError, KeyError):
                job = None
        with st.expander("Daily job log"):
            st.code((jobs.read_log(job, max_lines=300) if job else "") or "(no log)", language="log")
        if (VISITOR.role == "owner" or _may_manage_schedule()) and st.button("Dismiss", key="daily_dismiss"):
            schedule.mark(by=VISITOR.login)
            st.rerun()


def render_triage_notice(todo: list) -> None:
    """Top-of-page notice: targets with a triage step still to complete, each a button to open it."""
    if not todo:
        return
    with st.expander(f"Triage to complete: {len(todo)} target{'s' if len(todo) > 1 else ''}", expanded=False):
        cols = st.columns(min(len(todo), 4))
        for i, t in enumerate(todo):
            what = [f"{t['pending']} frames waiting"] if t["pending"] else []
            what += [f"sent to reviewers {t['sent'][:10]}, decisions not applied"] if t["sent"] else []
            col = cols[i % len(cols)]
            if col.button(t["target"], key=f"todo_{t['target']}", help="Open this target",
                          type="primary" if t["target"] == st.session_state.get("current_target") else "secondary"):
                st.session_state["current_target"] = t["target"]
                st.rerun()
            col.caption(" · ".join(what))


LAST_TARGETS = Path(__import__("os").environ.get("SKYSTACK_LAST_TARGETS")   # tests point this elsewhere
                    or REPO_ROOT / "pipeline_jobs" / "ui_last_target.json")    # {device: target}, not in git


def _device_key() -> str:
    """This device: the server PC itself, or a Tailscale login plus the device's tailnet
    address (each of someone's devices has its own), so each remembers its own target."""
    if VISITOR.local:
        return "this-pc"
    headers = {str(k).lower(): v for k, v in (st.context.headers or {}).items()}
    address = (headers.get("x-forwarded-for") or "").split(",")[0].strip()
    return f"{VISITOR.login or 'unknown'}@{address or 'unknown'}"


def _remembered_target():
    try:
        return json.loads(LAST_TARGETS.read_text(encoding="utf-8")).get(_device_key())
    except (OSError, ValueError):
        return None


def _remember_target(name: str) -> None:
    if st.session_state.get("_remembered") == name:
        return
    from skystack import admin
    try:
        data = json.loads(LAST_TARGETS.read_text(encoding="utf-8")) if LAST_TARGETS.exists() else {}
    except (OSError, ValueError):
        data = {}
    if data.get(_device_key()) != name:
        data[_device_key()] = name
        try:
            admin._write(LAST_TARGETS, data)   # atomic, retried if the file is busy
        except OSError:
            return   # only a convenience
    st.session_state["_remembered"] = name


def _table_open() -> None:
    """An Open button clicked in the targets table: open that row's target."""
    click = st.session_state.get("targets_open")
    if click is not None:
        st.session_state["current_target"] = st.session_state["_table_names"][click["row"]]


latest = LATEST = _latest_sessions(_config_key(config), tuple(df["name"]))
# most recent session first (so last night's target opens by default); undated ones last, by name
names = sorted(df["name"], key=lambda n: (latest[n] is None, -(latest[n].toordinal() if latest[n] else 0), n))
render_full_auto_notice()
render_daily_notice()
render_triage_notice(_triage_todo(_config_key(config), tuple(names)))
# Mosaic panels, and the framings split off a target (Details > Split or combine), are listed
# under their project: the project (its map) first, where its most recent member would be,
# then its members (panels in panel order; framings with the original first).
from skystack import mosaic as _mosaic
from skystack import regroup as _regroup
PROJECTS = _mosaic.group_projects(names)
PROJECT_KIND = {proj: "mosaic" for proj in PROJECTS}
_in_mosaic = {p for ps in PROJECTS.values() for p in ps}
for _proj, _members in _regroup.framing_projects(config, names).items():
    _members = [m for m in _members if m not in _in_mosaic]
    if len(_members) >= 2:
        _key = _proj if _proj not in PROJECTS else f"{_proj} framings"
        PROJECTS[_key], PROJECT_KIND[_key] = _members, "framings"
PANEL_PROJECT = {p: proj for proj, ps in PROJECTS.items() for p in ps}
# Client targets are grouped under their client (skystack/clients.py), like projects: the
# client first, where their most recent target would be, then their targets (a project
# whose targets are all theirs goes under them too).
from skystack import clients as _clients
from skystack import layout as _layout
CLIENT_TARGETS = {n for n in names if _layout.is_client(config, n)}
CLIENTS = _clients.groups(config, names, CLIENT_TARGETS)
TARGET_CLIENT = {t: c for c, ts in CLIENTS.items() for t in ts}
PROJECT_CLIENT = {proj: TARGET_CLIENT[ms[0]] for proj, ms in PROJECTS.items()
                  if ms and ms[0] in TARGET_CLIENT and all(TARGET_CLIENT.get(m) == TARGET_CLIENT[ms[0]] for m in ms)}
OPTION_DEPTH = {}   # how far in an option is listed: 1 under a client or project, 2 under both
options = []


def _add_option(o: str, depth: int) -> None:
    options.append(o)
    OPTION_DEPTH[o] = depth


def _add_project(proj: str, depth: int) -> None:
    _add_option(PROJECT_KEY + proj, depth)
    for m in PROJECTS[proj]:
        _add_option(m, depth + 1)


for n in names:
    proj = PANEL_PROJECT.get(n)
    who = PROJECT_CLIENT.get(proj) if proj else TARGET_CLIENT.get(n)
    if who:
        if CLIENT_KEY + who in options:
            continue
        _add_option(CLIENT_KEY + who, 0)
        for m in names:   # theirs, most recent first
            mp = PANEL_PROJECT.get(m)
            if mp is not None:
                if PROJECT_CLIENT.get(mp) == who and PROJECT_KEY + mp not in options:
                    _add_project(mp, 1)
            elif TARGET_CLIENT.get(m) == who:
                _add_option(m, 1)
    elif proj is not None:
        if PROJECT_KEY + proj not in options:
            _add_project(proj, 0)
    else:
        _add_option(n, 0)


def _option_label(o: str) -> str:
    indent = " " * max(0, OPTION_DEPTH.get(o, 0) - 1) + ("↳ " if OPTION_DEPTH.get(o, 0) else "")
    if o.startswith(CLIENT_KEY):
        who = o[len(CLIENT_KEY):]
        n = len(CLIENTS.get(who, []))
        return f"👤 {who} · {n} target{'s' if n != 1 else ''}"
    if o.startswith(PROJECT_KEY):
        proj = o[len(PROJECT_KEY):]
        if PROJECT_KIND.get(proj) == "framings":
            return f"{indent}▦ {proj} · {len(PROJECTS[proj])} framings"
        return f"{indent}▦ {proj} · mosaic, {len(PROJECTS[proj])} panels"
    return f"{indent}{o}"



# The chosen target lives in session_state["current_target"], not in the widget's own state:
# a rescan can change the options, which makes Streamlit rebuild the widget (and fall
# back to the first, most recent target). Without a key, the widget is rebuilt at `index`.
# A new tab/refresh/restart starts from ?target= in the address, then this device's last
# target, then the most recent session.
if st.session_state.get("current_target") not in options:
    wanted = [st.query_params.get("target"), _remembered_target()]
    st.session_state["current_target"] = next((t for t in wanted if t in options), None) or next(
        (o for o in options if not o.startswith((CLIENT_KEY, PROJECT_KEY))), options[0])   # a target, not a group
current = st.session_state["current_target"]
target_name = st.selectbox("Target", options, index=options.index(current), format_func=_option_label,
                           placeholder="Type to search targets",
                           help="Type part of a name to filter the list. Sorted by most recent session; "
                                "client targets under their client (👤), mosaic panels and split-off framings "
                                "under their project (▦), which shows a map of them.")
if target_name != current:
    st.session_state["current_target"] = target_name

CLIENT_FILTERS = {"all": "All targets", "clients": "Client targets", "own": "All but client targets"}
with st.expander(f"All targets ({len(df)}), by most recent session", expanded=False):
    clients = CLIENT_TARGETS
    shown_filter = st.segmented_control("Show", list(CLIENT_FILTERS), format_func=CLIENT_FILTERS.get,
                                        default="all", key="targets_client_filter", label_visibility="collapsed")
    listed = [n for n in names if shown_filter in (None, "all") or (n in clients) == (shown_filter == "clients")]
    st.session_state["_table_names"] = listed   # the Open buttons index this list
    table = df.set_index("name").loc[listed].reset_index()
    table.insert(0, "open", "Open")
    table.insert(2, "last_session", [latest[n] for n in listed])
    table.insert(3, "client", [TARGET_CLIENT.get(n) or ("(not set)" if n in clients else "") for n in listed])
    table.insert(4, "project", [PANEL_PROJECT.get(n, "") for n in listed])
    if not listed:
        st.caption("No targets match.")
    st.dataframe(table[["open", "name", "last_session", "client", "project", *TARGET_COLUMNS[1:]]].rename(
                     columns={**COLUMN_LABELS, "client": "Client", "project": "Project"}),
                 width="stretch", hide_index=True, column_config={
                     "open": st.column_config.ButtonColumn("", width="small", pinned=True, type="secondary",
                                                           on_click=_table_open, key="targets_open",
                                                           help="Open this target's dashboard")})

if VISITOR.role == "owner" and CLIENT_TARGETS:
    with st.expander("Clients: who each client target is for", key="client_editor_panel", on_change="rerun"):
        render_client_editor(config)

if st.query_params.get("target") != target_name:
    st.query_params["target"] = target_name   # a refresh (or a bookmark) comes back here
_remember_target(target_name)
if target_name.startswith(CLIENT_KEY):
    who = target_name[len(CLIENT_KEY):]
    st.subheader(f"👤 {who}")
    render_client_page(config, who, CLIENTS.get(who, []), df)
    st.session_state["_rendered_target"] = target_name
    st.stop()
if target_name.startswith(PROJECT_KEY):
    project = target_name[len(PROJECT_KEY):]
    st.subheader(f"▦ {project}")
    render_project(config, project, PROJECTS[project], df, kind=PROJECT_KIND.get(project, "mosaic"))
    st.session_state["_rendered_target"] = target_name
    st.stop()
st.subheader(target_name)
if target_name in TARGET_CLIENT and target_name not in PANEL_PROJECT:
    render_client_breadcrumb(TARGET_CLIENT[target_name], CLIENTS[TARGET_CLIENT[target_name]], target_name)
if target_name in PANEL_PROJECT:
    render_panel_breadcrumb(PANEL_PROJECT[target_name], PROJECTS[PANEL_PROJECT[target_name]], target_name,
                            kind=PROJECT_KIND.get(PANEL_PROJECT[target_name], "mosaic"))
row = df.loc[df["name"] == target_name].iloc[0].to_dict()
if st.session_state.get("_rendered_target") != target_name:   # a different target: say so while it loads
    with st.spinner(f"Loading {target_name}…"):
        render_target(config, target_name, row)
    if st.session_state.get("_rendered_target") is not None:
        st.toast(f"Opened {target_name}")
else:
    render_target(config, target_name, row)
st.session_state["_rendered_target"] = target_name
