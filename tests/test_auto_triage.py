"""Automatic triage: the page's suggested cuts without a review, the run going on to the
colour image without the client export, and a manual triage replacing its results."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

import run_routine
from skystack import auto_triage as A
from skystack import jobs
from skystack import pipeline as P
from tests.backends.fake_backend import FakeBackend
from tests.test_pipeline import TARGET, tree  # noqa: F401  (fixture)


def _row(key, filt="Ha", exp=300.0, **metrics):
    return {"key": key, "filter": filt, "exptime": exp, "metrics": metrics or None}


def test_group_names_match_the_triage_page():
    assert A.group_of("Ha", 300.0) == "Ha · 300s"
    assert A.group_of("L", "0.5") == "L · 0.5s"
    assert A.group_of(None, None) == "no filter"


def test_suggested_cuts_per_group():
    rows = [_row(f"h{i}", fwhm=2.0 + 0.01 * i, stars=500 + 10 * i, eccentricity=0.4) for i in range(10)]
    rows += [_row("h_bad_fwhm", fwhm=5.0, stars=505, eccentricity=0.4),
             _row("h_cloud", fwhm=2.05, stars=50, eccentricity=0.4),
             _row("h_trailed", fwhm=2.05, stars=505, eccentricity=0.8),
             _row("h_unmeasured")]
    rows += [_row(f"o{i}", "O", fwhm=9.0, stars=10, eccentricity=0.3) for i in range(2)]   # too few for sigma
    out = A.decide(rows)
    assert set(out["rejected"]) == {"h_bad_fwhm", "h_cloud", "h_trailed"}
    assert out["cuts"]["Ha · 300s"]["eccentricity"] == 0.65
    assert set(out["cuts"]["Ha · 300s"]) == {"eccentricity", "stars", "fwhm"}
    assert out["cuts"]["O · 300s"] == {"eccentricity": 0.65}
    assert out["groups"]["Ha · 300s"] == {"total": 14, "rejected": 3, "measured": 13}
    assert A.decide(rows, {"eccentricity": 0.9})["rejected"].keys() == {"h_bad_fwhm", "h_cloud"}


def test_client_targets_default_to_auto(tree):
    config, *_ = tree
    assert P.default_triage_mode(config, TARGET) == "auto"
    assert P.default_triage_mode(config, "Someone else's") == "web"
    assert P.default_triage_mode({**config, "auto_triage": {"client_targets": False}}, TARGET) == "web"


def test_job_argv():
    assert jobs.pipeline_argv("triage", "M 31", auto=True, export=False)[:4] == ["triage", "-t", "M 31", "--auto"]
    argv = jobs.pipeline_argv("run", "M 31", triage_mode="auto")
    assert argv[argv.index("--triage") + 1] == "auto"
    run_routine.build_parser().parse_args(argv)
    run_routine.build_parser().parse_args(["triage", "-t", "M 31", "--auto", "--no-continue"])


def _registered(config, paths):
    reference = P.calibrated_frames(paths)[0]
    P.stage_register(config, TARGET, reference=reference, backend=FakeBackend())
    frames = P.pending_registered_frames(paths)
    metrics = {f.name: {"fwhm": 2.0 + 0.01 * i, "stars": 500.0 + i, "eccentricity": 0.4}
               for i, f in enumerate(frames)}
    metrics[frames[3].name]["stars"] = 20.0                # clouds
    return frames, metrics


@pytest.fixture
def auto_env(tree, monkeypatch):
    config, paths, *_ = tree
    config = {**config, "remote_triage": {**config["remote_triage"], "delete_rejected": True},
              "stacking": {"remove_superseded_permanently": True}}
    frames, metrics = _registered(config, paths)
    monkeypatch.setattr(P, "_triage_metrics", lambda target, fs: ({f.name: metrics[f.name] for f in fs
                                                                  if f.name in metrics}, []))
    real_stack = P.stage_stack
    monkeypatch.setattr(P, "stage_stack", lambda c, t, backend=None, options=None:
                        real_stack(c, t, backend=FakeBackend(), options=options))
    monkeypatch.setattr(run_routine, "config", config)
    made = []

    def fake_color(c, t, **kw):   # a colour image, as stage_color would leave it
        d = paths.processed_dir / "color"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{len(made)}_SHO.jpg").write_bytes(b"jpg")
        made.append(kw)
    from skystack import color
    monkeypatch.setattr(color, "stage_color", fake_color)
    exported = []
    monkeypatch.setattr(P, "stage_export", lambda *a, **k: exported.append(a))
    return config, paths, frames, made, exported


def _args(*extra):
    return run_routine.build_parser().parse_args(["triage", "-t", TARGET, "--auto", "--no-postprocess",
                                                  "--no-continuum", "--no-acp", *extra])


def test_auto_triage_runs_on_to_the_colour_image_without_exporting(auto_env):
    config, paths, frames, made, exported = auto_env
    run_routine.triage_auto(_args(), TARGET, None)

    assert len(list(paths.rejected_dir.glob("*.fits"))) == 1          # moved, never deleted
    assert len(list(paths.blinked_dir.glob("*.fits"))) == 7
    state = P.load_state(paths)
    assert state["triage"]["mode"] == "auto" and state["triage"]["applied"]
    decisions = json.loads(Path(state["auto_results"]["decisions"]).read_text())
    assert decisions["reviewer"] == A.REVIEWER and len(decisions["discarded"]) == 1
    assert "L · 300s" in decisions["metric_cuts"]
    assert P.stacked_masters(paths) and len(made) == 1                # stacked, colour image made
    assert exported == []                                             # but no client export
    assert P.decision_files(paths)[0]["path"] == Path(state["auto_results"]["decisions"])


def test_a_manual_triage_replaces_the_auto_results(auto_env, tmp_path):
    config, paths, frames, made, exported = auto_env
    run_routine.triage_auto(_args(), TARGET, None)
    auto_master = P.stacked_masters(paths)[0]
    os.utime(auto_master, (time.time() - 3600,) * 2)   # stacked an hour ago (not in the same second)
    auto_jpg = paths.processed_dir / "color" / "0_SHO.jpg"
    assert auto_jpg.exists()

    # the backup review: all frames, reject two more (clouds the cuts missed)
    candidates = P.triage_candidates(paths, "all")
    manifest = P.stage_triage_send(config, TARGET, deliver=False, scope="all")
    discard = [p.relative_to(paths.root).as_posix() for p in candidates[:3]]
    d = tmp_path / "manual.json"
    d.write_text(json.dumps({"format": "SkyStack triage decisions", "session_id": manifest["session_id"],
                             "reviewer": "me", "discarded": discard}))
    args = run_routine.build_parser().parse_args(["finish", "-t", TARGET, str(d), "--no-postprocess",
                                                  "--no-continuum", "--no-acp", "--color", "--no-export"])
    run_routine.finish_after_triage(args, TARGET, [d])

    state = P.load_state(paths)
    assert "auto_results" not in state and state["auto_results_replaced"]["removed"]["masters"] >= 1
    assert not (paths.master_dir / "superseded").exists() or not any((paths.master_dir / "superseded").iterdir())
    assert P.stacked_masters(paths)[0].name == auto_master.name          # the new master, same name
    assert not auto_jpg.exists()                                          # the auto colour image is gone
    assert (paths.processed_dir / "color" / "1_SHO.jpg").exists()         # the new one
    # a manual review follows delete_rejected (on here); the frame only the cuts rejected is back
    assert len(list(paths.blinked_dir.glob("*.fits"))) == 5 and not list(paths.rejected_dir.glob("*.fits"))


def test_a_later_manual_triage_without_auto_results_keeps_earlier_stacks(auto_env, tmp_path):
    config, paths, frames, made, exported = auto_env
    run_routine.triage_auto(_args(), TARGET, None)
    os.utime(P.stacked_masters(paths)[0], (time.time() - 3600,) * 2)
    state = P.load_state(paths)
    state.pop("auto_results")
    P.save_state(paths, state)
    manifest = P.stage_triage_send(config, TARGET, deliver=False, scope="all")
    d = tmp_path / "manual.json"
    d.write_text(json.dumps({"format": "SkyStack triage decisions", "session_id": manifest["session_id"],
                             "reviewer": "me", "discarded": []}))
    args = run_routine.build_parser().parse_args(["finish", "-t", TARGET, str(d), "--no-postprocess",
                                                  "--no-continuum", "--no-acp", "--no-color", "--no-export"])
    run_routine.finish_after_triage(args, TARGET, [d])
    assert any((paths.master_dir / "superseded").iterdir())               # kept, as for any re-stack
