"""Deliver a client zip to the SkyShare site (its "ops" API): run_routine.py deliver-to-site.

Reads what the pipeline already made -- the client zip (stage_export), the integration
summary and the triage ledger -- and changes none of it. Not to be confused with
skystack/delivery.py, which sends triage pages to reviewers.

    open the delivery -> upload the zip in parts -> send the preview image
        -> close it with the night's summary

With prepared (deliver-to-site --prepare, and the pipeline's "Full automatique"), the last step
marks the delivery ready instead of closing it: the client sees nothing and gets no e-mail until
someone validates it in the site's admin.

Closing shows the files to the client and marks the night delivered; the site sends its
own e-mail. The session code (8 hex characters) comes from the target's name,
"<target> [code] for <client>" (or just "<target> [code]"), or from --code.

The summary can only be worked out where the frames were stacked, so stage_export also writes
it next to the zip, in the Dropbox CLIENT DATA (night_summary.json). A machine that has only
that folder can then deliver: when the file is there it is used, and nothing is worked out here.

Settings: site_delivery.base_url in config.yaml, or the SITE_BASE_URL environment variable
(it wins). The key is a secret, read from OPS_KEY_SKYSTACK only: never put it in
config.yaml. Neither the key nor the presigned URLs are ever logged.

Progress is saved after every step in <data_root>/LOGS/site_deliveries/<site>_<code>.json
(pipeline_jobs/site_deliveries/ on a machine without the data), so
running the command again after a cut carries on with the same upload. That file matters:
the site hands back a delivery that is still open without saying what it holds, and
sending the zip to it again would give the client two.

Only kind "full" (one zip, file kind "masters") for now. "raw" (raw frames after the masters)
and "cumul" (several nights, which also needs "codes") are for later.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import math
import os
import re
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional
from urllib.parse import urlsplit

from skystack import jobs

logger = logging.getLogger(__name__)

URL_ENV_VAR = "SITE_BASE_URL"
KEY_ENV_VAR = "OPS_KEY_SKYSTACK"
LOG_DIR = Path("LOGS") / "site_deliveries"
SUMMARY_FILE = "night_summary.json"

KIND = "full"
FILE_KIND = "masters"
LABEL = "Calibrated masters"        # what the client reads next to the file (80 characters at most)

RETRY_DELAYS_S = (1, 2, 4, 8)       # between the 5 attempts of a call or a part
API_TIMEOUT_S = (30, 120)           # connect, read
PART_TIMEOUT_S = (30, 900)

# the site's limits (utils/deliveries.ts, utils/multipart.ts)
MIN_KEY_LENGTH = 32
MAX_PARTS = 10000
MAX_FILE_NAME = 120
MAX_FILTERS = 20
MAX_EXPOSURE_S = 3600
MAX_NOTES = 1000
MAX_PREVIEW_BYTES = 4 * 1024 * 1024
PREVIEW_TRIES = ((2000, 85), (2000, 70), (1400, 70), (1000, 60))   # longest side, JPEG quality

_CODE = re.compile(r"[0-9a-f]{8}")
_CODE_IN_NAME = re.compile(r"\[([0-9a-f]{8})\](?:\s+for\s+\S|\s*$)", re.IGNORECASE)


class DeliveryError(RuntimeError):
    """Nothing more can be done without someone; the message says what."""


class SiteError(DeliveryError):
    """The site refused a call. unsure: an earlier attempt of it got no answer, so it may
    have gone through."""

    def __init__(self, status: int, message: str, unsure: bool = False):
        super().__init__(f"The site answered {status}: {message}")
        self.status, self.site_message, self.unsure = status, message, unsure


class UploadGone(DeliveryError):
    """The storage no longer knows this upload (it expires after some days)."""


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def base_url(config: Mapping[str, Any]) -> str:
    url = os.environ.get(URL_ENV_VAR) or (config.get("site_delivery", {}) or {}).get("base_url") or ""
    url = str(url).strip().rstrip("/")
    if not url:
        raise DeliveryError(f"No site address: set site_delivery.base_url in config.yaml, or {URL_ENV_VAR}.")
    parts = urlsplit(url)
    local = parts.hostname in ("127.0.0.1", "localhost")
    if not parts.hostname or not (parts.scheme == "https" or (parts.scheme == "http" and local)):
        raise DeliveryError(f"The site address must start with https:// (got {url!r}).")
    return url


def api_key() -> str:
    key = (os.environ.get(KEY_ENV_VAR) or "").strip()
    if not key:
        raise DeliveryError(f"No key: set the {KEY_ENV_VAR} environment variable.")
    if len(key) < MIN_KEY_LENGTH:
        raise DeliveryError(f"{KEY_ENV_VAR} is too short: the site ignores keys under {MIN_KEY_LENGTH} characters.")
    return key


def session_code(target: str, code: Optional[str] = None) -> str:
    """The session's code: from "<target> [code]" (with or without " for <client>"), or the one given."""
    found = _CODE_IN_NAME.search(str(target))
    in_name = found.group(1).lower() if found else None
    given = str(code).strip().lower() if code else None
    if given and not _CODE.fullmatch(given):
        raise DeliveryError(f"{code!r} is not a session code (8 characters, 0-9 and a-f).")
    if given and in_name and given != in_name:
        raise DeliveryError(f"--code {given} is not the code in the target's name ({in_name}).")
    if not (given or in_name):
        raise DeliveryError(f'No session code in {target!r} (expected "<target> [code]"): pass --code.')
    return given or in_name


# ---------------------------------------------------------------------------
# What to send
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Plan:
    target: str
    code: str
    zip_path: Path
    size: int
    mtime_ns: int
    file_name: str
    summary: Dict[str, Any]
    preview: Optional[Path] = None

    @property
    def fingerprint(self) -> Dict[str, Any]:
        return {"path": str(self.zip_path), "size": self.size, "mtime_ns": self.mtime_ns}


def site_file_name(name: str) -> str:
    """The name as the site keeps it, cut before the extension: the site cuts at 120
    characters, and refuses a name that lost its .zip."""
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", Path(name).stem)
    return stem[:MAX_FILE_NAME - 4] + ".zip"


def _number(x: float):
    return int(x) if float(x).is_integer() else round(float(x), 3)


def night_summary(paths, notes: Optional[str] = None) -> Dict[str, Any]:
    """The night's summary, one row per filter and exposure that was stacked. Kept: the
    frames in the master (integration_summary.json, as in the zip's CSV). Rejected: from the
    triage ledger, which outlives WORK/, plus frames put in rejected/ by hand."""
    from skystack import ledger
    from skystack.filters import canonical, sort_key
    from skystack.pipeline import REGISTERED_POSTFIX, _images_under, frame_key
    from skystack.target_summary import exposure_of, filter_of

    if not paths.summary_file.exists():
        raise DeliveryError(f"No integration summary for {paths.target} ({paths.summary_file}): stack it first.")
    rows: Dict[tuple, Dict[str, Any]] = {}
    for g in json.loads(paths.summary_file.read_text()):
        if g.get("status") != "ok":
            continue
        name, exposure = str(g.get("filter") or "").strip(), float(g.get("exptime") or 0)
        row = rows.setdefault((canonical(name) or name.lower(), exposure),
                              {"filter": name, "kept": 0, "rejected": 0, "exposure_s": exposure})
        row["kept"] += int(g.get("n_frames") or 0)
    if not rows:
        raise DeliveryError(f"No stacked master in {paths.summary_file}.")

    decisions = ledger.decisions(paths)
    rejected = {k for k, d in decisions.items() if d == ledger.REJECTED}
    rejected |= {frame_key(p) for p in _images_under(paths.rejected_dir, exclude_dirs=())
                 if p.stem.endswith(REGISTERED_POSTFIX)} - set(decisions)
    unmatched = 0
    for key in rejected:
        filt, exposure = filter_of(Path(key)), exposure_of(Path(key))
        same = [r for (f, e), r in rows.items() if f == (canonical(filt) or filt.lower())
                and (exposure is None or abs(e - exposure) < 1e-3)]
        if len(same) == 1:
            same[0]["rejected"] += 1
        else:
            unmatched += 1
    if unmatched:
        logger.warning("%d rejected frame(s) belong to no stacked master (filter/exposure); not in the summary",
                       unmatched)

    filters = []
    for row in sorted(rows.values(), key=lambda r: (sort_key(r["filter"]), r["exposure_s"])):
        exposure = row["exposure_s"]
        filters.append({**row, "exposure_s": _number(exposure), "integration_s": _number(row["kept"] * exposure)})
    return _for_site(filters, notes)


def _for_site(filters: List[Dict[str, Any]], notes: Optional[str]) -> Dict[str, Any]:
    """The summary as the site takes it, within its limits."""
    for row in filters:
        if not row["filter"] or len(row["filter"]) > 32 or not 0 < row["exposure_s"] <= MAX_EXPOSURE_S:
            raise DeliveryError(f"The site can't take this row of the summary: {row}")
    if len(filters) > MAX_FILTERS:
        raise DeliveryError(f"{len(filters)} filter/exposure groups: the site takes {MAX_FILTERS} at most.")
    if notes and len(notes) > MAX_NOTES:
        raise DeliveryError(f"The notes are {len(notes)} characters long: the site takes {MAX_NOTES} at most.")
    return {"version": 1, "filters": filters, **({"notes": notes} if notes else {})}


# ---------------------------------------------------------------------------
# The summary next to the zip (night_summary.json)
# ---------------------------------------------------------------------------

def write_shared_summary(paths, zip_path: Path, code: Optional[str] = None,
                         preview: Optional[Path] = None) -> Optional[Path]:
    """Write night_summary.json next to a client zip just made. The zip is what matters: a
    summary that can't be made is only a warning (and an earlier one is removed)."""
    out = Path(zip_path).with_name(SUMMARY_FILE)
    try:
        out.unlink(missing_ok=True)
        try:
            code = session_code(paths.target, code)
        except DeliveryError as e:
            logger.warning("%s has no session code. %s", SUMMARY_FILE, e)
            code = None
        filters = night_summary(paths)["filters"]
        kept, rejected = sum(f["kept"] for f in filters), sum(f["rejected"] for f in filters)
        out.write_text(json.dumps({
            "version": 1, "code": code, "filters": filters,
            "totals": {"frames": kept + rejected, "kept": kept, "rejected": rejected,
                       "integration_s": _number(sum(f["integration_s"] for f in filters))},
            "jpeg": Path(preview).name if preview else None,
            "zip": Path(zip_path).name, "zip_bytes": Path(zip_path).stat().st_size,
        }, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        logger.warning("No %s next to %s: %s", SUMMARY_FILE, Path(zip_path).name, e)
        return None
    logger.info("Night summary: %s", out)
    return out


def refresh_shared_summary(zip_path: Path) -> None:
    """The zip was added to (add-processed): note its new size."""
    try:
        data = _read_shared(zip_path)
        if data:
            data["zip_bytes"] = Path(zip_path).stat().st_size
            Path(zip_path).with_name(SUMMARY_FILE).write_text(json.dumps(data, indent=2, ensure_ascii=False),
                                                              encoding="utf-8")
    except (DeliveryError, OSError) as e:
        logger.warning("%s not updated: %s", SUMMARY_FILE, e)


def _load_shared(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["version"] != 1 or Path(data["zip"]).name != data["zip"]:
            raise ValueError("not the expected contents")
        return data
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise DeliveryError(f"Can't read {path} (still syncing?): {e}") from None


def _read_shared(zip_path: Path) -> Optional[Dict[str, Any]]:
    """The night_summary.json next to a zip, or None if there is none or it's another zip's."""
    path = Path(zip_path).with_name(SUMMARY_FILE)
    if not path.is_file():
        return None
    data = _load_shared(path)
    return data if data["zip"] == Path(zip_path).name else None


def has_shared_summary(zip_path: Path) -> bool:
    try:
        return _read_shared(zip_path) is not None
    except DeliveryError:
        return False


def _shared_filters(data: Mapping[str, Any], zip_path: Path) -> List[Dict[str, Any]]:
    """Its rows, once the zip has the size it had when they were written."""
    if zip_path.is_file() and zip_path.stat().st_size != data.get("zip_bytes"):
        raise DeliveryError(f"{zip_path.name} is {zip_path.stat().st_size} bytes, {SUMMARY_FILE} says "
                            f"{data.get('zip_bytes')}: still syncing, or changed since. Wait, or export it again.")
    try:
        rows = [{"filter": str(r["filter"]), "kept": int(r["kept"]), "rejected": int(r["rejected"]),
                 "exposure_s": _number(r["exposure_s"]), "integration_s": _number(r["integration_s"])}
                for r in data["filters"]]
    except (KeyError, TypeError, ValueError) as e:
        raise DeliveryError(f"{SUMMARY_FILE} next to {zip_path.name} is damaged ({e!r}): export it again.") from None
    if not rows:
        raise DeliveryError(f"{SUMMARY_FILE} next to {zip_path.name} has no filter: export it again.")
    return rows


def _preview_of(zip_path: Path, shared: Optional[Mapping[str, Any]]) -> Optional[Path]:
    """The JPEG next to the zip: the one night_summary.json names, else <zip name>_preview.jpg."""
    name = shared.get("jpeg") if shared else f"{zip_path.stem}_preview.jpg"
    path = zip_path.with_name(Path(str(name)).name) if name else None
    if path and path.is_file():
        return path
    if shared and name:
        logger.warning("The preview image %s isn't there (still syncing?): it won't be sent", name)
    return None


def _shared_zip(config: Mapping[str, Any], target: str) -> Optional[Path]:
    """Where the target wasn't stacked: the zip of its <date>_recent folder in CLIENT DATA."""
    from skystack.zip_cleanup import output_dir

    root = output_dir(config)
    found = sorted((root / target).glob(f"*_recent/{SUMMARY_FILE}")) if root else []
    if len(found) > 1:
        raise DeliveryError(f"Several recent exports of {target} ({', '.join(f.parent.name for f in found)}; still "
                            "syncing?): wait, or pass --zip.")
    return found[0].with_name(_load_shared(found[0])["zip"]) if found else None


def _exported_zip(config: Mapping[str, Any], paths) -> Path:
    """The target's last client zip, if it holds the current masters."""
    from skystack import pipeline as P

    export = P.load_state(paths).get("export") or {}
    if not export.get("zip"):
        shared = _shared_zip(config, paths.target)
        if shared:
            return shared
        raise DeliveryError(f"No client zip on record for {paths.target}: run 'export' first, or pass --zip.")
    masters = P.stacked_masters(paths)
    made = max((datetime.fromtimestamp(m.stat().st_mtime) for m in masters), default=None)
    if made is None or export.get("stack_id") != f"{made:%Y%m%d%H%M%S}":   # as stage_export makes it
        raise DeliveryError(f"The last client zip of {paths.target} doesn't hold its current masters: export again "
                            "(or pass --zip to choose the file yourself).")
    return Path(export["zip"])


def _check_zip(zip_path: Path, target: str, summary: Mapping[str, Any]) -> None:
    """The zip is this target's (every path in it starts with <target>/), and its
    integration summary gives the figures about to be sent."""
    if not zip_path.is_file():
        raise DeliveryError(f"Client zip not found: {zip_path} (still syncing, or removed by clean-zips? Then export it again.)")
    try:
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            other = next((n for n in names if not n.startswith(f"{target}/")), None)
            if not names or other:
                raise DeliveryError(f"{zip_path.name} is not a client zip of {target!r}"
                                    + (f" (it holds {other!r})." if other else " (it is empty)."))
            csv_name = f"{target}/integration_summary.csv"
            text = zf.read(csv_name).decode("utf-8") if csv_name in names else None
    except zipfile.BadZipFile:
        raise DeliveryError(f"{zip_path} is not a readable zip (still being written?).") from None
    if text is None:
        raise DeliveryError(f"{zip_path.name} has no integration_summary.csv: export it again.")

    in_zip: Dict[tuple, int] = {}
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith("FILTER,")), len(lines))
    for row in csv.reader(io.StringIO("\n".join(lines[start + 1:]))):
        if len(row) < 3:
            break
        key = (row[0].strip(), float(row[1]))
        in_zip[key] = in_zip.get(key, 0) + int(row[2])
    now = {(f["filter"], float(f["exposure_s"])): f["kept"] for f in summary["filters"]}
    if in_zip != now:
        raise DeliveryError(f"{zip_path.name} was made from another stack than the current one (frames per filter "
                            f"in the zip: {in_zip}, now: {now}): export it again.")


def prepare(config: Mapping[str, Any], target: str, code: Optional[str] = None, zip_path: Optional[Path] = None,
            notes: Optional[str] = None) -> Plan:
    """Everything the delivery needs, checked, without any network call."""
    from skystack.pipeline import TargetPaths

    if code:
        session_code(target, code)   # a wrong one is said first
    paths = TargetPaths.from_config(config, target)
    zip_path = Path(zip_path).absolute() if zip_path else _exported_zip(config, paths)
    shared = _read_shared(zip_path)
    exported_for = (shared or {}).get("code")
    code = session_code(target, code or exported_for)
    if exported_for and code != exported_for:
        raise DeliveryError(f"{zip_path.name} was exported for session {exported_for}, not {code}.")
    summary = _for_site(_shared_filters(shared, zip_path), notes) if shared else night_summary(paths, notes)
    _check_zip(zip_path, target, summary)
    st = zip_path.stat()
    return Plan(target, code, zip_path, st.st_size, st.st_mtime_ns, site_file_name(zip_path.name), summary,
                _preview_of(zip_path, shared))


def describe(plan: Plan, site: str) -> str:
    lines = [f"Target:   {plan.target}", f"Session:  {plan.code}", f"Site:     {site}",
             f"Zip:      {plan.zip_path} ({plan.size / 1e9:.2f} GB, sent as {plan.file_name})",
             f"Preview:  {plan.preview or 'none'}", "Summary:"]
    lines += [f"  {f['filter']:<8} {f['kept']} kept, {f['rejected']} rejected, {f['exposure_s']} s each, "
              f"{f['integration_s']} s in all" for f in plan.summary["filters"]]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Progress, on disk
# ---------------------------------------------------------------------------

def state_path(config: Mapping[str, Any], site: str, code: str) -> Path:
    from skystack import layout

    root = layout.data_root(config)
    folder = Path(root) / LOG_DIR if root and Path(root).is_dir() else jobs.DEFAULT_JOBS_DIR / "site_deliveries"
    return folder / f"{re.sub(r'[^A-Za-z0-9.-]', '_', urlsplit(site).netloc)}_{code}.json"


def _load(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise DeliveryError(f"Can't read the delivery's progress in {path}: {e}") from None


def _save(path: Path, state: Dict[str, Any]) -> None:
    state["updated"] = datetime.now().isoformat(timespec="seconds")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(path)


# ---------------------------------------------------------------------------
# The site's API
# ---------------------------------------------------------------------------

class Site:
    def __init__(self, url: str, key: str, sleep: Callable[[float], None] = time.sleep):
        import requests

        # at DEBUG, urllib3 logs whole addresses: a presigned one lets anybody write the part
        logging.getLogger("urllib3").setLevel(logging.INFO)
        self.url, self._key, self._sleep = url, key, sleep
        self._requests, self._http = requests, requests.Session()

    def _authorize(self, request):
        request.headers["Authorization"] = f"Bearer {self._key}"
        return request

    def post(self, path: str, body: Mapping[str, Any]) -> Dict[str, Any]:
        return self._call(f"deliveries{path}", json=dict(body))

    def post_preview(self, code: str, jpeg: bytes) -> None:
        self._call("previews", params={"code": code}, data=jpeg, headers={"Content-Type": "image/jpeg"})

    def _call(self, path: str, **content) -> Dict[str, Any]:
        """One call, tried again when the site can't be reached or is failing (429, 5xx)."""
        unsure = False
        for attempt in range(len(RETRY_DELAYS_S) + 1):
            if attempt:
                self._sleep(RETRY_DELAYS_S[attempt - 1])
            try:
                # no redirects: a followed one turns the POST into a GET and drops the key
                r = self._http.post(f"{self.url}/api/ops/{path}", **content, auth=self._authorize,
                                    timeout=API_TIMEOUT_S, allow_redirects=False)
            except self._requests.RequestException as e:
                unsure, error = True, DeliveryError(f"Can't reach {self.url} ({type(e).__name__}).")
            else:
                if r.status_code == 429 or r.status_code >= 500:
                    unsure = unsure or r.status_code >= 500
                    error = SiteError(r.status_code, self._message(r), unsure)
                else:
                    return self._answer(r, unsure)
            logger.warning("%s Attempt %d of %d.", error, attempt + 1, len(RETRY_DELAYS_S) + 1)
        raise error

    @staticmethod
    def _message(r) -> str:
        try:
            body = r.json()
        except ValueError:
            return r.reason or "no message"
        if not isinstance(body, dict):
            return "no message"
        details = f" {json.dumps(body['details'])}" if body.get("details") else ""
        return f"{body.get('error') or 'no message'}{details}"

    def _answer(self, r, unsure: bool) -> Dict[str, Any]:
        if 300 <= r.status_code < 400:
            raise DeliveryError(f"{self.url} redirects to {urlsplit(r.headers.get('Location', '')).netloc or '?'}: "
                                "set the site's final address.")
        if r.status_code in (401, 403):
            raise SiteError(r.status_code, f"{self._message(r)}. Check {KEY_ENV_VAR} (the site must have the same key).")
        if r.status_code != 200:
            raise SiteError(r.status_code, self._message(r), unsure)
        try:
            return dict(r.json())
        except (ValueError, TypeError):
            raise DeliveryError(f"{self.url} didn't answer like the SkyShare site (no JSON): check the address.") from None

    def put_part(self, sign: Callable[[], str], data: bytes, number: int) -> None:
        """One part, to a freshly signed address at each attempt. The key is never sent there."""
        for attempt in range(len(RETRY_DELAYS_S) + 1):
            if attempt:
                self._sleep(RETRY_DELAYS_S[attempt - 1])
            url = sign()
            try:
                # auth: does nothing, but keeps requests from adding a password from ~/.netrc
                r = self._http.put(url, data=data, auth=lambda request: request, timeout=PART_TIMEOUT_S,
                                   allow_redirects=False)
            except self._requests.RequestException as e:
                why = type(e).__name__   # not the message: it holds the address
            else:
                if 200 <= r.status_code < 300:
                    return
                if r.status_code == 404:
                    raise UploadGone("The storage no longer has this upload.")
                why = f"the storage answered {r.status_code}"
            logger.warning("Part %d not sent (%s). Attempt %d of %d.", number, why, attempt + 1,
                           len(RETRY_DELAYS_S) + 1)
        raise DeliveryError(f"Part {number} could not be sent ({why}). Run the command again to carry on from there.")


# ---------------------------------------------------------------------------
# The delivery
# ---------------------------------------------------------------------------

def prepare_on_site(config: Mapping[str, Any], target: str, zip_path: Optional[Path] = None) -> Dict[str, Any]:
    """Send everything and leave the delivery to be validated on the site ("Full automatique")."""
    return deliver(config, prepare(config, target, zip_path=zip_path), prepared=True)


def deliver(config: Mapping[str, Any], plan: Plan, replace: bool = False, continue_open: bool = False,
            sleep: Callable[[float], None] = time.sleep, prepared: bool = False) -> Dict[str, Any]:
    """Open, upload, close. {"id", "files", "state_file", "preview" (sent or not)}. Run again after a cut, it carries on.
    prepared: marked ready instead of closed, for someone to validate on the site."""
    site = Site(base_url(config), api_key(), sleep)
    path = state_path(config, site.url, plan.code)
    state = _load(path)

    if state.get("close_sent") and not state.get("closed"):
        return _finish_earlier(site, path, state, plan)
    if state.get("closed"):
        state = {}   # that one is over: this is a new delivery

    try:
        delivery_id = _open(site, plan, state, replace, continue_open)
    except SiteError as e:
        if (prepared and e.status == 409 and "prepared delivery" in e.site_message.lower()
                and state.get("ready_sent") and state.get("zip") == plan.fingerprint):
            logger.info("This zip is already prepared on the site")
            return {"id": state["delivery_id"], "files": 1, "state_file": str(path)}
        raise
    if state.get("delivery_id") != delivery_id:
        state = {"site": site.url, "code": plan.code, "target": plan.target, "kind": KIND, "replace": replace,
                 "delivery_id": delivery_id}
        _save(path, state)

    if state.get("zip") and state["zip"] != plan.fingerprint:
        if state.get("file_done"):
            raise DeliveryError(
                f"The open delivery already holds an earlier version of the zip ({state['zip']['path']}), and the "
                "client would get both. Nothing was sent. Have that delivery cleared on the site, then remove "
                f"{path} and run this again.")
        logger.info("The zip has changed since the interrupted upload: starting it over")
        _abort(site, path, state)

    if not state.get("file_done"):
        try:
            _upload(site, plan, path, state)
        except UploadGone:
            logger.warning("The interrupted upload has expired: starting it over")
            _forget_upload(path, state)
            _upload(site, plan, path, state)
    sent = _send_preview(site, plan)   # before closing, so the client finds it with the files
    if prepared:
        return {**_ready(site, path, state, plan.summary), "preview": sent}
    return {**_close(site, path, state, plan.summary), "preview": sent}


def small_jpeg(path: Path) -> bytes:
    """The image, reduced to what the site takes. The file itself isn't touched."""
    from PIL import Image

    with Image.open(path) as im:
        icc = im.info.get("icc_profile")
        full = im.convert("RGB")
    for side, quality in PREVIEW_TRIES:
        full.thumbnail((side, side))   # never enlarges
        out = io.BytesIO()
        full.save(out, "JPEG", quality=quality, **({"icc_profile": icc} if icc else {}))
        if out.tell() <= MAX_PREVIEW_BYTES:
            return out.getvalue()
    raise DeliveryError(f"{path.name} is still over {MAX_PREVIEW_BYTES} bytes once reduced.")


def _send_preview(site: Site, plan: Plan) -> bool:
    """The preview is an extra: whatever goes wrong with it, the delivery goes on."""
    if not plan.preview:
        return False
    try:
        site.post_preview(plan.code, small_jpeg(plan.preview))
    except Exception as e:   # an unreadable image, a refusal (e.g. one added by hand on the site)...
        logger.warning("Preview image not sent: %s", e)
        return False
    logger.info("Preview image sent")
    return True


def _open(site: Site, plan: Plan, state: Mapping[str, Any], replace: bool, continue_open: bool) -> str:
    try:
        r = site.post("", {"code": plan.code, "kind": KIND, **({"replace": True} if replace else {})})
    except SiteError as e:
        if e.status == 404:
            raise SiteError(404, f"no session {plan.code} on the site ({e.site_message}).") from None
        if e.status == 409 and "already delivered" in e.site_message.lower():
            raise SiteError(409, f"session {plan.code} is already delivered. Use --replace to replace what the "
                                 "client has.") from None
        raise
    if r.get("reused") and r.get("id") != state.get("delivery_id") and not continue_open:
        raise DeliveryError(
            f"A delivery is already open for session {plan.code}, and this machine has no record of it: it may "
            "already hold a file, and the client would get two. Nothing was sent. Look at it in the site's admin; "
            "if it holds no file, run this again with --continue-open.")
    if not r.get("id"):
        raise DeliveryError("The site opened the delivery without giving its id.")
    return r["id"]


def _forget_upload(path: Path, state: Dict[str, Any]) -> None:
    state.pop("upload", None)
    state.pop("zip", None)
    _save(path, state)


def _abort(site: Site, path: Path, state: Dict[str, Any]) -> None:
    """Free the parts already stored. If that fails they expire by themselves."""
    upload = state.get("upload")
    if upload:
        try:
            site.post(f"/{state['delivery_id']}/files/abort",
                      {"uploadId": upload["uploadId"], "fileId": upload["fileId"]})
        except DeliveryError as e:
            logger.warning("Couldn't cancel the earlier upload: %s", e)
    _forget_upload(path, state)


def _unchanged(plan: Plan) -> bool:
    try:
        st = plan.zip_path.stat()
    except OSError:
        return False
    return (st.st_size, st.st_mtime_ns) == (plan.size, plan.mtime_ns)


def _upload(site: Site, plan: Plan, path: Path, state: Dict[str, Any]) -> None:
    files = f"/{state['delivery_id']}/files"
    if not state.get("upload"):
        r = site.post(f"{files}/create", {"size": plan.size, "fileName": plan.file_name})
        part_size, count = int(r["partSize"]), int(r["partCount"])
        if part_size <= 0 or count != math.ceil(plan.size / part_size) or count > MAX_PARTS:
            raise DeliveryError(f"The site's parts don't add up: {count} of {part_size} bytes for {plan.size}.")
        state["upload"] = {"uploadId": r["uploadId"], "fileId": r["fileId"], "partSize": part_size,
                           "partCount": count, "done": []}
        state["zip"] = plan.fingerprint
        _save(path, state)
    upload = state["upload"]
    ids = {"uploadId": upload["uploadId"], "fileId": upload["fileId"]}
    if upload["done"]:
        logger.info("Carrying on: %d of %d parts already sent", len(upload["done"]), upload["partCount"])

    with open(plan.zip_path, "rb") as fh:
        for n in range(1, upload["partCount"] + 1):
            if n in upload["done"]:
                continue
            fh.seek((n - 1) * upload["partSize"])
            data = fh.read(upload["partSize"])
            site.put_part(lambda: site.post(f"{files}/sign-part", {**ids, "partNumber": n})["url"], data, n)
            upload["done"].append(n)
            _save(path, state)
            logger.info("Part %d of %d sent", n, upload["partCount"])

    if not _unchanged(plan):   # the parts would be a mix of two files
        _abort(site, path, state)
        raise DeliveryError(f"{plan.zip_path.name} changed while it was being sent. Nothing was delivered: "
                            "run the command again once it's finished.")
    try:
        site.post(f"{files}/complete", {**ids, "size": plan.size, "kind": FILE_KIND, "label": LABEL,
                                        "fileName": plan.file_name})
    except SiteError as e:
        if e.status == 404:
            raise UploadGone(str(e)) from None
        if e.status == 409 and "incomplete" in e.site_message.lower():
            _abort(site, path, state)
            raise DeliveryError(f"{e} The upload was cancelled: run the command again to start it over.") from None
        raise
    state["file_done"] = True
    _save(path, state)


def _ready(site: Site, path: Path, state: Dict[str, Any], summary: Mapping[str, Any]) -> Dict[str, Any]:
    """The site answers the same when asked twice, so a lost answer needs no care."""
    state.update(ready_sent=True)
    _save(path, state)
    files = site.post(f"/{state['delivery_id']}/ready", {"summary": summary}).get("files")
    return {"id": state["delivery_id"], "files": files, "state_file": str(path)}


def _close(site: Site, path: Path, state: Dict[str, Any], summary: Mapping[str, Any]) -> Dict[str, Any]:
    asked_before = bool(state.get("close_sent"))
    state.update(close_sent=True, summary=dict(summary))
    _save(path, state)
    try:
        files = site.post(f"/{state['delivery_id']}/close", {"summary": summary}).get("files")
    except SiteError as e:
        if e.status == 409 and (asked_before or e.unsure):
            logger.info("The site had already closed this delivery (its answer was lost)")
            files = 1
        else:
            if not e.unsure:   # refused for sure
                state["close_sent"] = False
                _save(path, state)
            raise
    state.update(closed=datetime.now().isoformat(timespec="seconds"), files=files)
    _save(path, state)
    return {"id": state["delivery_id"], "files": files, "state_file": str(path)}


def _finish_earlier(site: Site, path: Path, state: Dict[str, Any], plan: Plan) -> Dict[str, Any]:
    """The last run asked to close and got no answer: settle that one before anything else."""
    logger.info("The last run got no answer when closing the delivery: asking again")
    done = _close(site, path, state, state["summary"])
    if state.get("zip") != plan.fingerprint:
        raise DeliveryError("The earlier delivery is now closed, with the zip it was made with. The zip has changed "
                            "since: run this again with --replace to send the new one.")
    return done


def command(config: Mapping[str, Any], target: str, code: Optional[str] = None, zip_path: Optional[Path] = None,
            notes: Optional[str] = None, replace: bool = False, continue_open: bool = False, dry_run: bool = False,
            confirmed: bool = False, ask: Callable[[str], str] = input, prepared: bool = False) -> List[str]:
    """run_routine.py deliver-to-site: the lines to print at the end."""
    plan = prepare(config, target, code, zip_path, notes)
    site = base_url(config)
    print(describe(plan, site))
    if dry_run:
        return ["Dry run: nothing was sent."]
    api_key()   # missing: say so before asking
    if not confirmed:
        what = "prepare the delivery; the client sees nothing until it is validated on the site" if prepared else \
            "REPLACE what the client has" if replace else "show the files to the client and mark the night delivered"
        try:
            answer = ask(f"This will {what}. {'Send' if prepared else 'Deliver'}? [y/N] ")
        except EOFError:
            raise DeliveryError("Nobody to confirm; nothing sent. Use --yes to go ahead without asking.") from None
        if answer.strip().lower() != "y":
            raise DeliveryError("Not confirmed; nothing sent.")
    done = deliver(config, plan, replace=replace, continue_open=continue_open, prepared=prepared)
    return [f"{'Prepared, to validate on the site' if prepared else 'Delivered'}: session {plan.code}, {done['files']} file(s), delivery {done['id']}.",
            *(["Preview image: " + ("sent." if done["preview"] else "not sent.")] if "preview" in done else [])]
