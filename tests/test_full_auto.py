"""Full automatique: the two extra triage cuts, and client targets running on alone (or
waiting for a review) after the daily transfer."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import run_routine
from skystack import auto_triage as A
from skystack import color, continuum, delivery, full_auto as FA, jobs, schedule
from skystack import pipeline as P
from tests.backends.fake_backend import FakeBackend
from tests.test_pipeline import TARGET, tree  # noqa: F401  (fixture)


# ---------------------------------------------------------------------------
# The cuts
# ---------------------------------------------------------------------------

def _row(key, night="2026-11-26", filt="H", **metrics):
    return {"key": key, "filter": filt, "exptime": 600.0, "night": night, "metrics": metrics or None}


def _night(n=10, night="2026-11-26", median=0.0010, psf_snr=0.60, filt="H", tag=""):
    """A normal night: a few % of scatter around its medians."""
    return [_row(f"{tag}{night}_{i}", night, filt, median=median * (1 + 0.01 * (i - n // 2)),
                 psf_snr=psf_snr * (1 + 0.01 * (i - n // 2)), snr=1.0 + 0.01 * i) for i in range(n)]


def test_high_background_and_low_snr_are_rejected_normal_and_unmeasured_kept():
    rows = _night() + [_row("bright", median=0.0014, psf_snr=0.6), _row("cloud", median=0.0010, psf_snr=0.35),
                       _row("unmeasured"), _row("no_snr", median=0.0010), _row("dark_and_clear", median=0.0004,
                                                                              psf_snr=1.5)]
    out = A.decide(rows, night_cuts=True)
    assert set(out["rejected"]) == {"bright", "cloud"}
    assert "background" in out["rejected"]["bright"][0] and "PSF SNR" in out["rejected"]["cloud"][0]
    assert set(out["night_cuts"]["H · 600s"]["2026-11-26"]) == {"median", "psf_snr"}   # snr: off by default


def test_the_new_cuts_only_apply_in_full_auto():
    rows = _night() + [_row("bright", median=0.0014, psf_snr=0.6), _row("cloud", median=0.0010, psf_snr=0.1)]
    out = A.decide(rows)
    assert out["rejected"] == {} and out["night_cuts"] == {} and out["cuts"] == {}


def test_a_small_group_gets_no_sigma():
    rows = [_row("a", median=0.001, psf_snr=0.6), _row("b", median=0.009, psf_snr=0.01)]
    out = A.decide(rows, night_cuts=True)
    assert out["rejected"] == {} and out["night_cuts"] == {}


def test_a_steady_night_keeps_frames_under_the_minimum_deviation():
    rows = [_row(f"s{i}", median=0.001, psf_snr=0.6) for i in range(9)] + [_row("bit", median=0.00125, psf_snr=0.45)]
    assert A.decide(rows, night_cuts=True)["rejected"] == {}                       # sigma is 0, 25 % away
    assert set(A.decide(rows, {"min_deviation": 0.1}, True)["rejected"]) == {"bit"}


def test_a_moonlit_night_is_not_judged_against_a_dark_one():
    rows = _night(12, "2026-11-30", median=0.0004, psf_snr=1.25) + _night(5, "2026-11-26", median=0.0012, psf_snr=0.34)
    out = A.decide(rows, night_cuts=True)
    assert out["rejected"] == {}
    assert [(n["night"], n["frames"]) for n in out["nights"]] == [("2026-11-26", 5), ("2026-11-30", 12)]
    assert out["nights"][0]["psf_snr"] < out["nights"][1]["psf_snr"]


def test_thresholds_come_from_the_config():
    rows = _night() + [_row("bright", median=0.0014, psf_snr=0.6), _row("low_snr", median=0.001, psf_snr=0.6, snr=0.2)]
    rules = A.settings({"auto_triage": {"rules": {"median_sigma": None, "snr_sigma": 4}}})["rules"]
    assert set(A.decide(rows, rules, True)["rejected"]) == {"low_snr"}


# ---------------------------------------------------------------------------
# The switch and the queue
# ---------------------------------------------------------------------------

@pytest.fixture
def no_discord(monkeypatch):
    monkeypatch.delenv(delivery.WEBHOOK_ENV_VAR, raising=False)
    sent = []
    monkeypatch.setattr(FA, "_notify", lambda config, message: sent.append(message))
    return sent


CODED = "M 42 [0a1b2c3d] for Someone"


def _daily(config, d, monkeypatch, calibrate=None, transfer=None, names=(CODED, "Own target")):
    """run_daily with one new light for each of names."""
    lights = iter([{n: set() for n in names}, {n: {"new"} for n in names}])
    monkeypatch.setattr(schedule, "_light_files", lambda c: next(lights))
    count = {}

    def calibrated(paths, sessions=None):
        count[paths.target] = count.get(paths.target, -1) + 1
        return ["f"] * count[paths.target]
    monkeypatch.setattr(P, "calibrated_frames", calibrated)
    return schedule.run_daily(config, d, transfer=transfer or (lambda c: None), masters=lambda c: None,
                              calibrate=calibrate or (lambda c, t: None))


CONFIG = {"registered_output_dir": "R", "light_base_dir": "L", "calibrated_output_dir": "C"}


def test_off_by_default_the_daily_job_stops_after_calibration(tmp_path, monkeypatch, no_discord):
    assert not FA.is_on(tmp_path)
    _daily(CONFIG, tmp_path, monkeypatch)
    assert jobs.waiting_jobs(tmp_path) == [] and FA.targets(tmp_path) == {}
    assert {t["target"] for t in schedule.to_continue(tmp_path)} == {CODED, "Own target"}


def test_on_only_client_targets_are_queued(tmp_path, monkeypatch, no_discord):
    FA.set_enabled(True, "me", tmp_path)
    _daily(CONFIG, tmp_path, monkeypatch)
    (job,) = jobs.waiting_jobs(tmp_path)
    assert job["target"] == CODED and job["scheduled"] == FA.SCHEDULED and job["requested_by"] is None
    args = run_routine.build_parser().parse_args(job["argv"])
    assert args.full_auto and args.skip_transfer and args.skip_masters and args.skip_calibrate
    assert [t["target"] for t in schedule.to_continue(tmp_path)] == ["Own target"]   # still a click
    assert FA.targets(tmp_path)[CODED]["status"] == FA.QUEUED


def test_targets_run_one_at_a_time(tmp_path, monkeypatch, no_discord):
    FA.set_enabled(True, "me", tmp_path)
    _daily(CONFIG, tmp_path, monkeypatch, names=("A for X", "B for Y"))
    assert len(jobs.waiting_jobs(tmp_path)) == 2
    launched = []

    def launch(job, d):
        job.update(status="running", started="2999-01-01T00:00:00")
        jobs._write_job(d, job)
        launched.append(job)
        return job
    monkeypatch.setattr(jobs, "_launch", launch)
    monkeypatch.setattr(jobs, "running_job", lambda d: launched[-1] if launched and not done else None)
    done = []
    assert jobs.start_next_queued(tmp_path)["target"] == "A for X"
    assert jobs.start_next_queued(tmp_path) is None               # the first still runs
    done.append(1)
    assert jobs.start_next_queued(tmp_path)["target"] == "B for Y"


@pytest.mark.parametrize("kind", ["transfer", "calibration"])
def test_an_incomplete_daily_job_holds_the_target(tmp_path, monkeypatch, no_discord, kind):
    def fail(*a):
        raise RuntimeError("no master dark")
    FA.set_enabled(True, "me", tmp_path)
    _daily(CONFIG, tmp_path, monkeypatch, **{"transfer" if kind == "transfer" else "calibrate": fail})
    assert jobs.waiting_jobs(tmp_path) == []
    entry = FA.targets(tmp_path)[CODED]
    assert entry["status"] == FA.HELD and "no master dark" in entry["reason"]
    assert len(no_discord) == 1


def test_a_target_to_review_is_not_started_again_until_reviewed(tmp_path, monkeypatch, no_discord):
    FA.set_enabled(True, "me", tmp_path)
    FA.hold(CONFIG, CODED, "H: 9 of 10 frames rejected", tmp_path)
    for _ in range(2):
        _daily(CONFIG, tmp_path, monkeypatch)
        entry = FA.targets(tmp_path)[CODED]
        assert jobs.waiting_jobs(tmp_path) == [] and entry["status"] == FA.HELD
        assert entry["reason"] == FA.STILL + "H: 9 of 10 frames rejected"
    FA.dismiss(CODED, tmp_path)
    _daily(CONFIG, tmp_path, monkeypatch)
    assert len(jobs.waiting_jobs(tmp_path)) == 1


def test_turning_it_off_cancels_the_waiting_ones(tmp_path, monkeypatch, no_discord):
    FA.set_enabled(True, "me", tmp_path)
    _daily(CONFIG, tmp_path, monkeypatch)
    jobs.submit_request(["stack", "-t", "other"], tmp_path)
    FA.set_enabled(False, "me", tmp_path)
    assert [j["target"] for j in jobs.waiting_jobs(tmp_path)] == ["other"]
    assert FA.targets(tmp_path)[CODED]["status"] == FA.STOPPED


def test_a_job_that_died_shows_as_to_review(tmp_path, no_discord):
    job = jobs.submit_request(["run", "-t", CODED], tmp_path)
    FA.set_target(CODED, FA.QUEUED, "", tmp_path, job_id=job["id"])
    assert FA.targets(tmp_path)[CODED]["status"] == FA.QUEUED
    jobs.cancel_job(job["id"], tmp_path)
    assert FA.targets(tmp_path)[CODED]["status"] == FA.HELD


# ---------------------------------------------------------------------------
# One target
# ---------------------------------------------------------------------------

@pytest.fixture
def env(tree, tmp_path, monkeypatch, no_discord):
    """A client target with 8 calibrated frames; PixInsight replaced by the fake backend."""
    config, paths, *_ = tree
    d = tmp_path / "jobs"
    FA.set_enabled(True, "me", d)
    ran = []
    metrics = {f"{P.raw_stem(f)}": {"fwhm": 2.0, "stars": 500.0 + i, "eccentricity": 0.4, "median": 0.001,
                                    "psf_snr": 0.6} for i, f in enumerate(P.calibrated_frames(paths))}

    def looked_up(target, frames):
        return {f.name: metrics[P.raw_stem(f)] for f in frames if P.raw_stem(f) in metrics}, []

    def wrap(name, fn):
        def stage(*a, **k):
            ran.append(name)
            return fn(*a, **k)
        return stage
    real = {n: getattr(P, n) for n in ("stage_register", "stage_stack")}
    ref = P.calibrated_frames(paths)[0]
    monkeypatch.setattr(P, "_triage_metrics", looked_up)
    monkeypatch.setattr(P, "stage_measure", wrap("measure", lambda *a, **k: {}))
    monkeypatch.setattr(run_routine, "reference_stage", wrap("reference", lambda *a, **k: ref))
    monkeypatch.setattr(P, "stage_register", wrap("register", lambda c, t, s=None:
                        real["stage_register"](c, t, s, reference=ref, backend=FakeBackend())))
    monkeypatch.setattr(P, "stage_stack", wrap("stack", lambda c, t, options=None:
                        real["stage_stack"](c, t, backend=FakeBackend(), options=options)))
    monkeypatch.setattr(P, "stage_postprocess", wrap("postprocess", lambda *a, **k: [{"input": "m", "status": "ok"}]))
    monkeypatch.setattr(continuum, "available", lambda *a: [])
    monkeypatch.setattr(color, "stage_color", wrap("colour", lambda *a, **k: {"results": [{"status": "ok"}]}))
    monkeypatch.setattr(run_routine, "push_to_acp", lambda *a: None)
    monkeypatch.setattr(P, "stage_export", wrap("export", lambda *a, **k: tmp_path / "client.zip"))
    monkeypatch.setattr(run_routine, "config", config)

    def go():
        args = run_routine.build_parser().parse_args(
            jobs.pipeline_argv("run", TARGET, skip_transfer=True, skip_masters=True, skip_calibrate=True,
                               triage_mode="auto", full_auto=True))
        FA.run(config, TARGET, args, None, d)
        return FA.targets(d)[TARGET]
    return SimpleNamespace(config=config, paths=paths, ran=ran, metrics=metrics, go=go, d=d, sent=no_discord,
                           stems=list(metrics))


ALL = ["measure", "reference", "register", "stack", "postprocess", "colour", "export"]
code = pytest.fixture(lambda monkeypatch: monkeypatch.setattr(FA, "_CODE_IN_NAME", FA.re.compile("")))


def test_on_a_good_target_runs_to_the_zip_and_waits_for_its_delivery(env, code, monkeypatch):
    monkeypatch.setattr(FA, "prepare_delivery", lambda *a: None)      # deliver-to-site not merged
    env.metrics[env.stems[0]]["median"] = 0.002                         # one bright frame
    entry = env.go()
    assert env.ran == ALL
    assert entry["status"] == FA.WAITING_DELIVERY and entry["zip"].endswith("client.zip")
    assert len(list(env.paths.rejected_dir.glob("*.fits"))) == 1       # kept, in REJECTED/
    assert len(list(env.paths.blinked_dir.glob("*.fits"))) == 7
    (saved,) = (env.paths.triage_dir / "decisions").glob("*_auto.json")
    saved = json.loads(saved.read_text(encoding="utf-8"))
    assert len(saved["discarded"]) == 1 and saved["night_cuts"] and saved["nights"]
    assert P.load_state(env.paths)["auto_results"]                      # a manual triage can replace it


def test_the_prepared_delivery_is_never_closed(env, code, monkeypatch):
    calls = []
    fake = SimpleNamespace(prepare_on_site=lambda c, t, z: calls.append(t) or {"id": "d1"},
                           deliver=lambda *a, **k: pytest.fail("a delivery was closed"))
    monkeypatch.setitem(sys.modules, "skystack.site_delivery", fake)
    import skystack
    monkeypatch.setattr(skystack, "site_delivery", fake, raising=False)
    entry = env.go()
    assert calls == [TARGET] and entry["status"] == FA.PREPARED and entry["delivery"] == "d1"


def test_off_nothing_runs(env):
    FA.set_enabled(False, "me", env.d)
    assert env.go()["status"] == FA.STOPPED and env.ran == []


def test_turned_off_meanwhile_it_stops_before_the_next_step(env, monkeypatch):
    monkeypatch.setattr(P, "stage_measure", lambda *a, **k: FA.set_enabled(False, "me", env.d))
    entry = env.go()
    assert entry["status"] == FA.STOPPED and "reference" in entry["reason"] and env.ran == []


def test_too_many_rejected_frames_wait_for_a_review_untouched(env):
    for s in env.stems[:2] + env.stems[4:6]:       # 2 of 4 on each night... trailed
        env.metrics[s]["eccentricity"] = 0.9
    entry = env.go()
    assert entry["status"] == FA.HELD and "4 of 8 frames rejected" in entry["reason"]
    assert env.ran == ["measure", "reference", "register"]
    assert len(P.pending_registered_frames(env.paths)) == 8            # the manual triage opens on them all
    assert not list(env.paths.rejected_dir.glob("*.fits")) and env.sent


def test_unmeasured_frames_wait_for_a_review(env):
    for s in env.stems[:3]:
        del env.metrics[s]
    entry = env.go()
    assert entry["status"] == FA.HELD and "3 of 8 frames have no metrics" in entry["reason"]


def test_a_filter_with_too_few_frames_waits():
    groups = {"H · 600s": {"total": 10, "rejected": 1, "measured": 10}}
    check = lambda expected, kept: FA.check_triage({}, {"groups": groups}, expected, kept)  # noqa: E731
    assert check({"H · 600s": 10}, {}) == []
    assert check({"H · 600s": 10, "O · 600s": 8}, {}) == ["O · 600s: only 0 frame(s) left to stack"]
    assert check({"H · 600s": 10, "O · 600s": 8}, {"O · 600s": 8}) == []      # kept by an earlier triage


@pytest.mark.parametrize("stage, result, word", [
    ("postprocess", [{"input": "m.xisf", "status": "error"}], "Post-processing failed"),
    ("colour", {"results": [{"combination": "SHO", "status": "error", "error": "x"}]}, "Colour image failed")])
def test_a_failed_finishing_step_waits_and_exports_nothing(env, monkeypatch, stage, result, word):
    module, name = (P, "stage_postprocess") if stage == "postprocess" else (color, "stage_color")
    monkeypatch.setattr(module, name, lambda *a, **k: result)
    entry = env.go()
    assert entry["status"] == FA.HELD and word in entry["reason"] and "export" not in env.ran


def test_a_step_that_crashes_waits_and_fails_the_job(env, monkeypatch):
    def crash(*a, **k):
        raise RuntimeError("PixInsight closed")
    monkeypatch.setattr(P, "stage_stack", crash)
    with pytest.raises(RuntimeError):
        env.go()
    entry = FA.targets(env.d)[TARGET]
    assert entry["status"] == FA.HELD and "PixInsight closed" in entry["reason"]


def test_a_framing_choice_waits(env, monkeypatch):
    def choose(*a, **k):
        raise SystemExit(run_routine.DECISION_EXIT)
    monkeypatch.setattr(run_routine, "reference_stage", choose)
    with pytest.raises(SystemExit):
        env.go()
    assert FA.targets(env.d)[TARGET]["status"] == FA.HELD


def test_no_session_code_or_a_refused_delivery_waits(env, monkeypatch):
    entry = env.go()
    assert env.ran == ALL and entry["status"] == FA.HELD and "session code" in entry["reason"]


def test_a_refused_delivery_waits(env, code, monkeypatch):
    def refused(*a):
        raise RuntimeError("The site answered 409: Already delivered.")
    monkeypatch.setattr(FA, "prepare_delivery", refused)
    entry = env.go()
    assert entry["status"] == FA.HELD and "Already delivered" in entry["reason"]
