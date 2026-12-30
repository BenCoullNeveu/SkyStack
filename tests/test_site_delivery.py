"""deliver-to-site, against a fake site on 127.0.0.1 that checks what the real one checks.
No test may reach another address."""
import json
import logging
import math
import re
import shutil
import socket
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from skystack import ledger
from skystack import pipeline as P
from skystack import site_delivery as D
from tests.test_pipeline import TARGET, _stacked_once, tree  # noqa: F401  (fixture)

KEY = "test-key-" + "k" * 40
CODE = "1a2b3c4d"
PART = 200   # bytes; the real site uses 64 MiB
SUMMARY = {"version": 1, "filters": [{"filter": "L", "kept": 6, "rejected": 2, "exposure_s": 300,
                                      "integration_s": 1800}]}


@pytest.fixture(autouse=True)
def only_localhost(monkeypatch):
    real = socket.socket.connect

    def connect(self, address):
        assert address[0] in ("127.0.0.1", "::1"), f"a test tried to reach {address}"
        return real(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.delenv(D.KEY_ENV_VAR, raising=False)
    monkeypatch.setenv(D.URL_ENV_VAR, "http://127.0.0.1:9")   # never the address in config.yaml


class FakeSite:
    """The site's delivery routes and its storage. fail: {step: [what to do, ...]}, used up one
    per call: a status, "lost" (done, but the answer never arrives) or "cut" (not done)."""

    def __init__(self):
        self.sessions = {CODE}
        self.deliveries, self.uploads, self.calls, self.fail = {}, {}, [], {}
        self.key_seen_by_storage, self.previews = False, []
        site = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _do(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                step = "put" if self.command == "PUT" else self.path.split("?")[0].rsplit("/", 1)[-1]
                planned = site.fail.get(step) or []
                what = planned.pop(0) if planned else None
                if what == "cut":
                    site.calls.append((step, "cut"))
                    return self.connection.close()
                if isinstance(what, int):
                    status, answer = what, {"error": f"planned {what}"}
                else:
                    status, answer = site.handle(self, step, body)
                site.calls.append((step, status))
                if what == "lost":
                    return self.connection.close()
                data = json.dumps(answer).encode()
                self.send_response(status)
                if status == 308:
                    self.send_header("Location", "https://elsewhere.example/x")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_POST = do_PUT = _do

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def steps(self, step):
        return [status for s, status in self.calls if s == step]

    def handle(self, request, step, body):
        auth = request.headers.get("Authorization")
        if step == "put":
            self.key_seen_by_storage |= auth is not None
            m = re.fullmatch(r"/storage/([^/]+)/(\d+)\?X-Amz-Signature=(\w+)", request.path)
            up = self.uploads.get(m.group(1))
            if not up:
                return 404, {}
            if m.group(3) not in up["signed"]:
                return 403, {}
            up["signed"].discard(m.group(3))   # one use, so a retry must sign again
            up["parts"][int(m.group(2))] = body
            return 200, {}
        if auth != f"Bearer {KEY}":
            return 401, {"error": "Unauthorized"}
        if step == "previews":
            assert request.path == f"/api/ops/previews?code={CODE}" and request.headers["Content-Type"] == "image/jpeg"
            assert body[:3] == b"\xff\xd8\xff" and len(body) <= 4 * 1024 * 1024
            self.previews.append((body, [d["state"] for d in self.deliveries.values()]))
            return 200, {"ok": True}
        assert request.headers["Content-Type"] == "application/json"
        data = json.loads(body)
        if step == "deliveries":
            return self.open(data)
        d = self.deliveries.get(request.path.split("/")[4])
        if step == "ready" and d and d["state"] == "ready":
            return 200, {"ok": True, "files": len(d["files"])}
        if not d or (d["state"] != "open" and step != "abort"):
            return 409, {"error": "Delivery not open"}
        if step == "create":
            assert data["fileName"].endswith(".zip") and len(data["fileName"]) <= 120
            up = {"file": str(uuid.uuid4()), "size": data["size"], "parts": {}, "signed": set()}
            upload = f"up{len(self.calls)}"
            self.uploads[upload] = up
            return 200, {"uploadId": upload, "fileId": up["file"], "partSize": PART,
                         "partCount": math.ceil(data["size"] / PART)}
        if step == "ready":
            d.update(state="ready", summary=data["summary"])
            return 200, {"ok": True, "files": len(d["files"])}
        if step == "close":
            if not d["files"]:
                return 400, {"error": "No file in this delivery"}
            d.update(state="closed", summary=data["summary"])
            if d["replaces"]:
                self.deliveries[d["replaces"]]["state"] = "replaced"
            return 200, {"ok": True, "files": len(d["files"])}
        up = self.uploads.get(data["uploadId"])
        if step == "abort":
            self.uploads.pop(data["uploadId"], None)
            return 200, {"ok": True}
        if step == "sign-part":
            signature = uuid.uuid4().hex
            if up:
                up["signed"].add(signature)
            return 200, {"url": f"{self.url}/storage/{data['uploadId']}/{data['partNumber']}"
                                f"?X-Amz-Signature={signature}"}
        assert step == "complete" and data["kind"] == "masters" and 0 < len(data["label"]) <= 80
        if data["fileId"] in d["files"]:   # asked again: same file, no double
            return 200, {"ok": True, "fileId": data["fileId"]}
        if not up:
            return 404, {"error": "Upload not found"}
        whole = b"".join(up["parts"][n] for n in sorted(up["parts"]))
        if sorted(up["parts"]) != list(range(1, math.ceil(data["size"] / PART) + 1)) or len(whole) != data["size"]:
            return 409, {"error": "Upload incomplete: 0 of 1 parts, 0 of 1 bytes"}
        d["files"][data["fileId"]] = whole
        return 200, {"ok": True, "fileId": data["fileId"]}

    def open(self, data):
        assert data["kind"] == "full" and set(data) <= {"code", "kind", "replace"}
        if data["code"] not in self.sessions:
            return 404, {"error": "Unknown session"}
        for id_, d in self.deliveries.items():
            if d["state"] == "ready":
                return 409, {"error": "A prepared delivery is waiting for validation. Discard it in the admin first."}
            if d["state"] == "open":
                return 200, {"ok": True, "id": id_, "reused": True}
        closed = next((i for i, d in self.deliveries.items() if d["state"] == "closed"), None)
        if closed and not data.get("replace"):
            return 409, {"error": 'Already delivered. Send "replace": true to replace this delivery.'}
        id_ = str(uuid.uuid4())
        self.deliveries[id_] = {"state": "open", "files": {}, "replaces": closed, "summary": None}
        return 200, {"ok": True, "id": id_, "reused": False}


@pytest.fixture
def site(monkeypatch):
    s = FakeSite()
    monkeypatch.setenv(D.URL_ENV_VAR, s.url)
    monkeypatch.setenv(D.KEY_ENV_VAR, KEY)
    yield s
    s.server.shutdown()
    s.server.server_close()


@pytest.fixture
def exported(tree, tmp_path):  # noqa: F811
    config, paths, *_ = tree
    _stacked_once(config, paths, tmp_path)   # 6 kept, 2 rejected
    return config, paths, P.stage_export(config, TARGET)


def _deliver(config, **options):
    return D.deliver(config, D.prepare(config, TARGET, CODE), sleep=lambda s: None, **options)


def _only(site):
    (d,) = site.deliveries.values()
    return d


# --- the code ---------------------------------------------------------------

def test_the_code_comes_from_the_target_name_or_the_option():
    assert D.session_code("M 31 [1a2b3c4d] for Zoé Martin") == CODE
    assert D.session_code("M 31 [1A2B3C4D] for X") == CODE
    assert D.session_code("M 31 for X", " 1A2B3C4D ") == CODE
    assert D.session_code("M 31 [1a2b3c4d] for X", CODE) == CODE
    assert D.session_code("M 31 [1a2b3c4d]") == CODE
    for target, code, why in (("M 31 for X", None, "pass --code"), ("M 31 [1a2b3c4d]x", None, "pass --code"),
                              ("M 31", "1a2b3c4", "not a session code"), ("M 31", "1a2b3c4g", "not a session code"),
                              ("M 31 [1a2b3c4d] for X", "ffffffff", "not the code")):
        with pytest.raises(D.DeliveryError, match=why):
            D.session_code(target, code)


def test_file_names_keep_their_extension_when_cut():
    assert D.site_file_name("M 31 [1a2b3c4d] for Zoé_20261227.zip") == "M_31__1a2b3c4d__for_Zo__20261227.zip"
    long = D.site_file_name("x" * 300 + ".zip")
    assert len(long) == 120 and long.endswith(".zip")


# --- settings ---------------------------------------------------------------

def test_the_address_and_the_key(monkeypatch):
    config = {"site_delivery": {"base_url": "https://site.example/"}}
    monkeypatch.delenv(D.URL_ENV_VAR)
    assert D.base_url(config) == "https://site.example"
    monkeypatch.setenv(D.URL_ENV_VAR, "https://other.example")
    assert D.base_url(config) == "https://other.example"
    for bad in ("http://site.example", "site.example"):
        monkeypatch.setenv(D.URL_ENV_VAR, bad)
        with pytest.raises(D.DeliveryError, match="https"):
            D.base_url(config)
    with pytest.raises(D.DeliveryError, match=D.KEY_ENV_VAR):
        D.api_key()
    monkeypatch.setenv(D.KEY_ENV_VAR, "short")
    with pytest.raises(D.DeliveryError, match="too short"):
        D.api_key()


# --- the summary and the zip ------------------------------------------------

def test_the_summary_survives_the_work_folder_cleanup(exported):
    config, paths, _ = exported
    assert D.night_summary(paths) == SUMMARY
    shutil.rmtree(paths.blinked_dir)
    shutil.rmtree(paths.rejected_dir)
    assert D.night_summary(paths, "Clouds after 3 am") == {**SUMMARY, "notes": "Clouds after 3 am"}


def test_the_summary_per_filter_and_exposure(exported):
    _, paths, _ = exported
    ok = {"status": "ok"}
    paths.summary_file.write_text(json.dumps([
        {**ok, "filter": "Ha", "exptime": "600.00", "n_frames": 47}, {**ok, "filter": "L", "exptime": "300.00", "n_frames": 5},
        {**ok, "filter": "L", "exptime": "300.00", "n_frames": 1},   # another binning: added up
        {**ok, "filter": "L", "exptime": "0.50", "n_frames": 3},
        {"status": "error", "filter": "O", "exptime": "600.00", "n_frames": 9}]))
    ledger.record(paths, {f"LIGHT_H_x_600.00s_{i}__01012025": {"decision": "rejected"} for i in range(3)})
    ledger.record(paths, {"LIGHT_O_x_600.00s_1__01012025": {"decision": "rejected"}})   # no master: left out
    assert D.night_summary(paths)["filters"] == [
        {"filter": "L", "kept": 3, "rejected": 0, "exposure_s": 0.5, "integration_s": 1.5},
        {"filter": "L", "kept": 6, "rejected": 2, "exposure_s": 300, "integration_s": 1800},
        {"filter": "Ha", "kept": 47, "rejected": 3, "exposure_s": 600, "integration_s": 28200}]


def test_a_zip_that_is_not_the_current_one_is_refused(exported, tmp_path):
    import zipfile

    config, paths, out = exported
    other = tmp_path / "other.zip"
    with zipfile.ZipFile(other, "w") as zf:
        zf.writestr("M 42/masters/x.fits", b"x")
    with pytest.raises(D.DeliveryError, match="not a client zip of"):
        D.prepare(config, TARGET, CODE, other)
    other.write_bytes(b"half a zip")
    with pytest.raises(D.DeliveryError, match="not a readable zip"):
        D.prepare(config, TARGET, CODE, other)

    out.with_name(D.SUMMARY_FILE).unlink()   # worked out here again
    summary = json.loads(paths.summary_file.read_text())
    paths.summary_file.write_text(json.dumps([{**g, "n_frames": 5} for g in summary]))
    with pytest.raises(D.DeliveryError, match="another stack"):
        D.prepare(config, TARGET, CODE)
    paths.summary_file.write_text(json.dumps(summary))

    state = P.load_state(paths)
    P.save_state(paths, {**state, "export": {**state["export"], "stack_id": "20200101000000"}})
    with pytest.raises(D.DeliveryError, match="current masters"):
        D.prepare(config, TARGET, CODE)
    P.save_state(paths, state)
    out.unlink()
    with pytest.raises(D.DeliveryError, match="not found"):
        D.prepare(config, TARGET, CODE)


# --- the delivery -----------------------------------------------------------

def test_a_full_delivery(exported, site, caplog):
    config, _, out = exported
    caplog.set_level(logging.DEBUG)
    before = out.read_bytes()
    done = _deliver(config)
    d = _only(site)
    assert len(before) > 2 * PART   # several parts
    assert d["state"] == "closed" and list(d["files"].values()) == [before] and d["summary"] == SUMMARY
    assert done["files"] == 1 and out.read_bytes() == before
    assert site.steps("put") == [200] * math.ceil(len(before) / PART)
    # secrets: the key only goes to the site, and neither it nor a signed address is written anywhere
    assert not site.key_seen_by_storage
    saved = open(done["state_file"], encoding="utf-8").read()
    for text in (caplog.text, saved):
        assert KEY not in text and "Signature" not in text


def test_a_prepared_delivery_is_never_closed(exported, site):
    config, _, out = exported
    site.fail["ready"] = ["lost"]
    first = _deliver(config, prepared=True)
    d = _only(site)
    assert d["state"] == "ready" and d["summary"] == SUMMARY and list(d["files"].values()) == [out.read_bytes()]
    assert site.steps("close") == [] and site.steps("ready") == [200, 200]
    puts = len(site.steps("put"))
    assert _deliver(config, prepared=True)["id"] == first["id"]          # asked again: nothing sent twice
    assert len(site.steps("put")) == puts and len(site.deliveries) == 1
    with pytest.raises(D.SiteError, match="waiting for validation"):      # nor closed behind the admin's back
        _deliver(config)
    assert d["state"] == "ready" and site.steps("close") == []
    d["state"] = "discarded"                                              # in the site's admin
    assert _deliver(config, prepared=True)["id"] != first["id"] and len(site.deliveries) == 2


def test_an_interrupted_upload_carries_on(exported, site):
    config, _, out = exported
    site.fail["put"] = [None] + ["cut"] * 5
    with pytest.raises(D.DeliveryError, match="Part 2 could not be sent") as e:
        _deliver(config)
    assert "Signature" not in str(e.value) and _only(site)["state"] == "open"
    first = len(site.steps("put"))
    _deliver(config)
    assert len(site.uploads) == 1 and list(_only(site)["files"].values()) == [out.read_bytes()]
    assert len(site.steps("put")) - first == math.ceil(out.stat().st_size / PART) - 1   # part 1 not sent again


def test_passing_failures_are_tried_again(exported, site):
    config, _, out = exported
    site.fail.update({"deliveries": [503], "create": [429], "put": [500, "cut", "lost"], "complete": ["lost"]})
    _deliver(config)
    assert list(_only(site)["files"].values()) == [out.read_bytes()] and _only(site)["state"] == "closed"


def test_a_lost_answer_to_close_is_not_a_second_delivery(exported, site):
    config, *_ = exported
    site.fail["close"] = ["lost"]
    _deliver(config)
    assert site.steps("close") == [200, 409] and _only(site)["state"] == "closed"


def test_no_answer_at_all_to_close_is_settled_by_the_next_run(exported, site):
    config, *_ = exported
    site.fail["close"] = ["lost"] + ["cut"] * 4
    with pytest.raises(D.DeliveryError, match="Can't reach"):
        _deliver(config)
    _deliver(config, replace=True)   # even so, no second delivery
    assert len(site.deliveries) == 1 and site.steps("deliveries") == [200]


def test_a_refused_close_is_not_taken_for_done(exported, site):
    config, *_ = exported
    site.fail["close"] = [400]
    with pytest.raises(D.SiteError, match="400"):
        _deliver(config)
    _deliver(config)
    assert _only(site)["state"] == "closed" and len(_only(site)["files"]) == 1


def test_an_expired_upload_starts_over(exported, site):
    config, _, out = exported
    site.fail["put"] = [None] + ["cut"] * 5
    with pytest.raises(D.DeliveryError):
        _deliver(config)
    site.uploads.clear()
    _deliver(config)
    assert list(_only(site)["files"].values()) == [out.read_bytes()]


def test_a_zip_made_again_between_two_runs_starts_over(exported, site):
    config, _, out = exported
    site.fail["put"] = [None] + ["cut"] * 5
    with pytest.raises(D.DeliveryError):
        _deliver(config)
    P.stage_export(config, TARGET, include_raw_lights="kept")
    _deliver(config)
    assert site.steps("abort") == [200] and list(_only(site)["files"].values()) == [out.read_bytes()]


def test_a_new_zip_never_joins_one_already_in_the_open_delivery(exported, site):
    config, *_ = exported
    site.fail["close"] = [400]
    with pytest.raises(D.SiteError):
        _deliver(config)
    P.stage_export(config, TARGET, include_raw_lights="kept")
    with pytest.raises(D.DeliveryError, match="would get both"):
        _deliver(config)
    assert len(_only(site)["files"]) == 1 and _only(site)["state"] == "open"


def test_a_zip_that_changes_while_it_is_sent(exported, site, monkeypatch):
    config, _, out = exported
    monkeypatch.setattr(D, "_unchanged", lambda plan: False)
    with pytest.raises(D.DeliveryError, match="changed while"):
        _deliver(config)
    assert not _only(site)["files"] and not site.uploads and _only(site)["state"] == "open"


def test_already_delivered_needs_replace(exported, site):
    config, *_ = exported
    _deliver(config)
    with pytest.raises(D.SiteError, match="--replace"):
        _deliver(config)
    assert len(site.deliveries) == 1
    _deliver(config, replace=True)
    assert [d["state"] for d in site.deliveries.values()] == ["replaced", "closed"]


def test_a_delivery_open_without_a_record_here(exported, site):
    config, *_ = exported
    site.open({"code": CODE, "kind": "full"})
    with pytest.raises(D.DeliveryError, match="--continue-open"):
        _deliver(config)
    assert not site.uploads
    _deliver(config, continue_open=True)
    assert _only(site)["state"] == "closed"


@pytest.mark.parametrize("setup, message", [
    (lambda s: s.sessions.clear(), "no session 1a2b3c4d"),
    (lambda s: s.fail.update(deliveries=[401]), D.KEY_ENV_VAR),
    (lambda s: s.fail.update(deliveries=[403]), D.KEY_ENV_VAR),
    (lambda s: s.fail.update(deliveries=[409]), "409"),
    (lambda s: s.fail.update(deliveries=[308]), "redirects to elsewhere.example"),
])
def test_refusals_stop_at_once(exported, site, setup, message):
    setup(site)
    with pytest.raises(D.DeliveryError, match=message) as e:
        _deliver(exported[0])
    assert KEY not in str(e.value) and [s for s, _ in site.calls] == ["deliveries"]


# --- the command ------------------------------------------------------------

def test_the_dry_run_needs_no_key_and_no_network(exported, monkeypatch, capsys):
    def no_network(*a):
        raise AssertionError("network used")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    assert D.command(exported[0], TARGET, CODE, dry_run=True) == ["Dry run: nothing was sent."]
    shown = capsys.readouterr().out
    assert CODE in shown and "6 kept, 2 rejected, 300 s each, 1800 s in all" in shown


def test_nothing_is_sent_without_a_yes(exported, site):
    def nobody(_):
        raise EOFError

    for ask in (lambda _: "", lambda _: "n", nobody):
        with pytest.raises(D.DeliveryError, match="nothing sent"):
            D.command(exported[0], TARGET, CODE, ask=ask)
    assert site.calls == []
    assert "Delivered: session 1a2b3c4d, 1 file(s)" in D.command(exported[0], TARGET, CODE, ask=lambda _: "y")[0]


def test_run_routine_command(exported, site, monkeypatch, capsys):
    import run_routine

    monkeypatch.setattr(run_routine, "config", exported[0])
    monkeypatch.setattr(sys, "argv", ["run_routine.py", "deliver-to-site"])
    with pytest.raises(SystemExit):   # no default target
        run_routine.main()
    monkeypatch.setattr(sys, "argv", ["run_routine.py", "deliver-to-site", TARGET])
    with pytest.raises(SystemExit, match="Not delivered: No session code"):
        run_routine.main()
    assert site.calls == []
    monkeypatch.setattr(sys, "argv", ["run_routine.py", "deliver-to-site", TARGET, "--code", CODE, "--yes"])
    run_routine.main()
    assert "Delivered: session" in capsys.readouterr().out and _only(site)["state"] == "closed"


# --- night_summary.json, and a machine with only CLIENT DATA -------------------

def _jpeg(path, size=(3000, 1500), noise=False):
    from PIL import Image

    im = Image.effect_noise(size, 120) if noise else Image.new("RGB", size, (90, 30, 60))
    im.save(path, "JPEG", quality=100)
    return path


@pytest.fixture
def elsewhere(tree, tmp_path, monkeypatch):  # noqa: F811
    """The VPS: a copy of CLIENT DATA, and nothing else of what the pipeline made."""
    config, paths, *_ = tree
    _stacked_once(config, paths, tmp_path)
    out = P.stage_export(config, TARGET, code=CODE)
    _jpeg(out.with_name(f"{out.stem}_preview.jpg"))
    data = json.loads(out.with_name(D.SUMMARY_FILE).read_text(encoding="utf-8"))
    out.with_name(D.SUMMARY_FILE).write_text(json.dumps({**data, "jpeg": f"{out.stem}_preview.jpg"}), encoding="utf-8")
    root = tmp_path / "vps" / "CLIENT DATA"
    shutil.copytree(config["client_export"]["output_dir"], root)
    monkeypatch.setattr(D.jobs, "DEFAULT_JOBS_DIR", tmp_path / "vps" / "jobs")
    gone = str(tmp_path / "no such disk")
    vps = {**config, "data_root": gone, "client_export": {**config["client_export"], "output_dir": str(root)}}
    for key in ("light_base_dir", "calibrated_output_dir", "registered_output_dir"):
        vps[key] = gone
    (zip_path,) = root.glob("*/*/*.zip")
    return vps, zip_path


def test_the_export_writes_the_summary_next_to_the_zip(exported, caplog):
    config, paths, out = exported
    shared = out.with_name("night_summary.json")
    expected = {**SUMMARY, "code": None, "jpeg": None, "zip": out.name, "zip_bytes": out.stat().st_size,
                "totals": {"frames": 8, "kept": 6, "rejected": 2, "integration_s": 1800}}
    data = json.loads(shared.read_text(encoding="utf-8"))
    assert {**data, "jpeg": None} == expected
    assert data["jpeg"] is None or out.with_name(data["jpeg"]).is_file()
    P.stage_export(config, TARGET, code=CODE.upper())
    assert json.loads(shared.read_text(encoding="utf-8"))["code"] == CODE
    before = out.read_bytes()
    with pytest.raises(D.DeliveryError, match="not a session code"):   # before anything is written
        P.stage_export(config, TARGET, code="nope")
    assert out.read_bytes() == before


def test_a_summary_that_cannot_be_made_does_not_stop_the_export(exported, monkeypatch, caplog):
    config, _, out = exported

    def broken(*a):
        raise D.DeliveryError("no figures")

    monkeypatch.setattr(D, "night_summary", broken)
    assert P.stage_export(config, TARGET) == out and out.is_file()
    assert not out.with_name(D.SUMMARY_FILE).exists() and "no figures" in caplog.text   # nor the earlier one


def test_adding_to_the_zip_keeps_the_summary_right(exported, tmp_path, monkeypatch):
    config, paths, out = exported
    extra = tmp_path / "masterLight_BIN-1_EXPOSURE-300.00s_FILTER-L_bxtc.fits"
    extra.write_bytes(b"x" * 5000)
    monkeypatch.setattr(P, "processed_masters", lambda paths: [extra])
    before = out.stat().st_size
    P.stage_add_processed(config, TARGET)
    assert out.stat().st_size != before
    assert D.prepare(config, TARGET, CODE).summary == SUMMARY


def test_a_delivery_from_a_machine_without_the_data(elsewhere, site, monkeypatch, tmp_path):
    from PIL import Image
    import io

    config, zip_path = elsewhere

    def local(*a):
        raise AssertionError("worked out locally")

    monkeypatch.setattr(D, "night_summary", local)
    plan = D.prepare(config, TARGET)   # the code comes from the file
    assert (plan.code, plan.zip_path, plan.summary) == (CODE, zip_path, SUMMARY)
    done = D.deliver(config, plan, sleep=lambda s: None)
    d = _only(site)
    assert d["state"] == "closed" and d["summary"] == SUMMARY and list(d["files"].values()) == [zip_path.read_bytes()]
    ((image, states),) = site.previews
    assert states == ["open"] and done["preview"]   # sent before closing
    assert Image.open(io.BytesIO(image)).size == (2000, 1000)
    assert done["state_file"].startswith(str(tmp_path / "vps" / "jobs")) and not (tmp_path / "no such disk").exists()
    assert D.prepare(config, TARGET, CODE, zip_path, "Clouds").summary == {**SUMMARY, "notes": "Clouds"}


def test_what_is_not_fully_synced_is_refused(elsewhere, site):
    config, zip_path = elsewhere
    shared = zip_path.with_name(D.SUMMARY_FILE)
    text = shared.read_text(encoding="utf-8")
    data = json.loads(text)
    for contents, why in ((text[:40], "still syncing"), (json.dumps({**data, "zip_bytes": 1}), "still syncing"),
                          (json.dumps({**data, "zip": "../x.zip"}), "Can't read"),
                          (json.dumps({**data, "filters": [{}]}), "damaged"),
                          (json.dumps({**data, "filters": []}), "no filter"),
                          (json.dumps({**data, "filters": [{**data["filters"][0], "kept": 5}]}), "another stack"),
                          (json.dumps({**data, "code": "ffffffff"}), "exported for session ffffffff")):
        shared.write_text(contents, encoding="utf-8")
        with pytest.raises(D.DeliveryError, match=why):
            D.prepare(config, TARGET, CODE)
    shared.write_text(text, encoding="utf-8")
    shutil.copytree(zip_path.parent, zip_path.parent.with_name("20200101_recent"))
    with pytest.raises(D.DeliveryError, match="Several recent exports"):
        D.prepare(config, TARGET)
    shutil.rmtree(zip_path.parent.with_name("20200101_recent"))
    zip_path.unlink()
    with pytest.raises(D.DeliveryError, match="not found"):
        D.prepare(config, TARGET)
    shared.unlink()
    with pytest.raises(D.DeliveryError, match="No client zip on record"):
        D.prepare(config, TARGET, CODE)


@pytest.mark.parametrize("answers, tries", [([409], 1), ([404], 1), ([500] * 5, 5)])
def test_a_refused_preview_does_not_stop_the_delivery(elsewhere, site, answers, tries):
    site.fail["previews"] = answers
    done = D.deliver(elsewhere[0], D.prepare(elsewhere[0], TARGET), sleep=lambda s: None)
    assert not done["preview"] and _only(site)["state"] == "closed" and len(site.steps("previews")) == tries


def test_an_unreadable_or_missing_preview_does_not_either(elsewhere, site):
    config, zip_path = elsewhere
    jpg = zip_path.with_name(f"{zip_path.stem}_preview.jpg")
    jpg.write_bytes(b"not an image")
    assert not D.deliver(config, D.prepare(config, TARGET), sleep=lambda s: None)["preview"]
    jpg.unlink()
    assert D.prepare(config, TARGET).preview is None and site.steps("previews") == []


def test_a_heavy_preview_is_reduced_until_it_fits(tmp_path, monkeypatch):
    path = _jpeg(tmp_path / "x.jpg", noise=True)
    before = path.read_bytes()
    assert len(D.small_jpeg(path)) <= D.MAX_PREVIEW_BYTES
    monkeypatch.setattr(D, "MAX_PREVIEW_BYTES", 400_000)
    assert len(D.small_jpeg(path)) <= 400_000 and path.read_bytes() == before
    monkeypatch.setattr(D, "MAX_PREVIEW_BYTES", 100)
    with pytest.raises(D.DeliveryError, match="still over"):
        D.small_jpeg(path)
