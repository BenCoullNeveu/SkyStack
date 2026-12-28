"""Run SkyStack as a small server, for remote collaborators over Tailscale.

    python skystack_server.py

Starts, all bound to 127.0.0.1 only:
  - the dashboard (Streamlit) on remote_access.dashboard_port (8501)
  - the web triage server on remote_access.triage_port (8502)
  - the job queue: every few seconds, starts the next queued request that
    may run now (collaborators' requests only inside the access windows),
    and queues the daily Dropbox transfer (skystack/schedule.py)
and, with remote_access.manage_tailscale_serve, publishes them with
`tailscale serve` while remote access is open and withdraws them when it
closes. Without it, publish once by hand (see README, "Remote access").

The dashboard's "Restart server" (sidebar > Server) asks it to restart: it
stops the dashboard and the triage server and starts itself again with the
same arguments, so code changes take effect (see skystack/admin.py). The
Test page restarts it on another git branch, and back on the previous one if
the new one doesn't come up (see skystack/branches.py).

Run it from your logged-in Windows session (e.g. a Task Scheduler task "At
log on"), not as a service: PixInsight needs the desktop. Ctrl+C stops it.
"""
import argparse
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

from astro_utils.config_loader import load_config
from datetime import datetime

from skystack import admin, branches, jobs, schedule
from skystack.remote_access import ACT_AS_ENV, AccessConfig, tailscale_serve
from skystack.triage_server import TriageServer

REPO_ROOT = Path(__file__).parent
TICK_S = 15
HEARTBEAT_S = 5      # admin.HEARTBEAT_MAX_AGE_S (30 s) leaves room for a few missed writes

logging.basicConfig(level="INFO", format="%(asctime)s - %(levelname)s - %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
logger = logging.getLogger("skystack_server")


def _access() -> AccessConfig:
    # re-read each tick, so edits to config.yaml (collaborators, windows) apply without a restart
    return AccessConfig.from_config(load_config(REPO_ROOT / "config.yaml"))


def _start_dashboard(port: int) -> subprocess.Popen:
    # No file watching: Streamlit's hot reload can catch a module mid-save and keep a broken
    # copy of it. Code changes take effect with the dashboard's Restart server instead.
    return subprocess.Popen([
        sys.executable, "-m", "streamlit", "run", str(REPO_ROOT / "skystack_ui.py"),
        "--server.address", "127.0.0.1", "--server.port", str(port),
        "--server.headless", "true", "--browser.gatherUsageStats", "false",
        "--server.fileWatcherType", "none", "--server.runOnSave", "false",
        "--client.toolbarMode", "minimal",   # no "Deploy" button (it eats room on a phone)
    ], cwd=REPO_ROOT)


def _port_taken(port: int) -> list:
    """Addresses where something already listens on `port` (e.g. a forgotten `streamlit run`).
    A browser opening localhost may reach that one instead of ours, over IPv6."""
    import socket

    taken = []
    for family, addr in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as sock:
                sock.settimeout(0.5)
                if sock.connect_ex((addr, port)) == 0:
                    taken.append(addr)
        except OSError:
            pass
    return taken


def _other_server():
    """The heartbeat of another skystack_server.py that is still running, or None."""
    import psutil

    beat = admin.server_status()
    if not beat or beat.get("pid") == os.getpid():
        return None
    try:
        proc = psutil.Process(int(beat["pid"]))
        return beat if "skystack_server" in " ".join(proc.cmdline()) else None
    except (psutil.Error, ValueError, KeyError):
        return None


def tick(access: AccessConfig) -> None:
    try:   # the daily Dropbox transfer: queued at 07:00, starts at 09:00 (skystack/schedule.py)
        schedule.tick(load_config(REPO_ROOT / "config.yaml"))
    except Exception as e:
        logger.warning("Daily transfer schedule: %s", e)
    job = jobs.start_next_queued(may_start=access.may_start)
    if job:
        logger.info("Started queued job %s: %s (requested by %s)", job["id"], " ".join(job["argv"]),
                    job.get("requested_by") or "owner")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--no-tailscale", action="store_true",
                        help="Don't touch `tailscale serve`, even with manage_tailscale_serve")
    parser.add_argument("--act-as", metavar="LOGIN",
                        help="Testing: treat visits from this PC as this Tailscale login (e.g. a "
                             "collaborator's), to try their view, the window and approvals")
    args = parser.parse_args()
    if args.act_as:
        os.environ[ACT_AS_ENV] = args.act_as   # inherited by the dashboard process too
        logger.warning("TEST MODE: visits from this PC count as %s", args.act_as)

    other = _other_server()
    if other:
        logger.error("SkyStack is already running (skystack_server.py, pid %s, since %s). Use Restart server in "
                     "the dashboard sidebar, or stop that one first (Ctrl+C in its window, or end pid %s).",
                     other["pid"], str(other.get("started", "?")).replace("T", " "), other["pid"])
        sys.exit(1)
    started = datetime.now().isoformat(timespec="seconds")
    admin.take_restart_request()   # a request left from before this start is stale
    access = _access()
    taken = _port_taken(access.dashboard_port)
    if taken:
        logger.error("Port %d is already in use on %s, probably by another SkyStack dashboard "
                     "(`streamlit run skystack_ui.py`). Browsers opening localhost:%d may reach that one "
                     "instead. Stop it, then restart this server.", access.dashboard_port, " and ".join(taken),
                     access.dashboard_port)
    dashboard = _start_dashboard(access.dashboard_port)
    triage = TriageServer(access, on_submit=lambda job: tick(_access())).start()
    logger.info("Dashboard http://127.0.0.1:%d · web triage http://127.0.0.1:%d/triage/ · %s",
                access.dashboard_port, triage.port, access.status_text())
    served, restart, last_tick, last_beat = None, None, 0.0, 0.0
    try:
        while True:
            if time.monotonic() - last_tick >= TICK_S:
                last_tick = time.monotonic()
                access = _access()
                tick(access)
                if access.manage_tailscale_serve and not args.no_tailscale:
                    want = access.enabled and access.is_open()
                    if want != served:
                        logger.info("%s the dashboard on the tailnet (%s)", "Publishing" if want else "Withdrawing",
                                    access.status_text())
                        tailscale_serve(want, access)
                        served = want
                if dashboard.poll() is not None:
                    logger.warning("Dashboard exited (code %s); restarting", dashboard.returncode)
                    dashboard = _start_dashboard(access.dashboard_port)
            if time.monotonic() - last_beat >= HEARTBEAT_S:
                last_beat = time.monotonic()
                admin.write_heartbeat(started)
            try:
                restart = admin.take_restart_request()
            except OSError as e:
                logger.warning("Couldn't read the restart request: %s", e)
            if restart:
                logger.warning("Restart requested by %s at %s", restart.get("requested_by"), restart.get("time"))
                break
            time.sleep(1)
    except KeyboardInterrupt:
        logger.info("Stopping")
    finally:
        dashboard.terminate()
        try:
            dashboard.wait(timeout=15)
        except subprocess.TimeoutExpired:
            dashboard.kill()
        triage.stop()
        try:
            admin.HEARTBEAT.unlink(missing_ok=True)
        except OSError:
            pass
        if served and not restart:   # a restart publishes again straight away
            tailscale_serve(False, access)
    if restart:
        # a new process, so changed code is loaded; running jobs are separate processes and carry on
        def start() -> subprocess.Popen:
            logger.info("Starting again: %s", " ".join([sys.executable, *sys.argv]))
            return subprocess.Popen([sys.executable, *sys.argv], cwd=REPO_ROOT)

        if restart.get("branch"):   # the Test page: switch, check it works, else back to this branch
            branches.restart_on_branch(restart, start, access.dashboard_port)
        else:
            start()


if __name__ == "__main__":
    main()
