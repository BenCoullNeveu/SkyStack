"""Stacking options: subframe weighting presets (WBPP's formula over the
measured metrics), local normalization on/off, drizzle (data made at
registration, carried through triage, regenerated when missing), and
downloading masters through the web server."""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from urllib.parse import quote
from pathlib import Path

import pytest

from skystack import pipeline as P
from skystack.remote_access import AccessConfig
from skystack.triage_server import TriageServer, download_path
from skystack.weighting import formula_weights, preset, presets, write_weights_csv
from tests.backends.fake_backend import FakeBackend
from tests.test_frame_metrics import _measured_and_registered, _with_fake_star_metrics
from tests.test_pipeline import TARGET, _decide, tree  # noqa: F401  (fixture)


# ---- weighting ----------------------------------------------------------------------

def test_galaxy_preset_favours_sharp_frames_more_than_nebula():
    sharp_dim = {"fwhm": 2.0, "eccentricity": 0.4, "snr": 10, "stars": 500, "psf_signal_weight": 1.0, "psf_snr": 10}
    soft_bright = {"fwhm": 4.0, "eccentricity": 0.4, "snr": 20, "stars": 500, "psf_signal_weight": 2.0, "psf_snr": 20}
    galaxy = formula_weights([sharp_dim, soft_bright], preset({}, "galaxy"))
    nebula = formula_weights([sharp_dim, soft_bright], preset({}, "nebula"))
    assert galaxy[0] > galaxy[1] and nebula[1] > nebula[0]
    assert max(galaxy) == 1.0 and all(0 < w <= 1 for w in galaxy + nebula)


def test_frames_without_metrics_get_the_median_and_config_overrides():
    w = formula_weights([{"fwhm": 2.0}, {"fwhm": 3.0}, None, {"fwhm": 4.0}],
                        {"weights": {"fwhm": 10}, "pedestal": 0})
    assert w[0] == 1.0 and w[3] == 0.0 and w[2] == w[1]
    assert formula_weights([None, None], preset({}, "galaxy")) == [1.0, 1.0]
    cfg = {"stacking": {"weighting": "mine", "weighting_presets": {
        "mine": {"label": "Mine", "weights": {"fwhm": 1}}, "galaxy": {"weights": {"fwhm": 99}}}}}
    assert preset(cfg, None)["name"] == "mine"
    assert presets(cfg)["galaxy"]["weights"]["fwhm"] == 99 and presets(cfg)["galaxy"]["weights"]["eccentricity"] == 20
    with pytest.raises(ValueError, match="Unknown weighting"):
        preset({}, "fancy")


def test_weights_csv(tmp_path):
    out = write_weights_csv(tmp_path / "w.csv", [tmp_path / "a.xisf", tmp_path / "b.xisf"], [1.0, 0.25])
    assert out.read_text().splitlines() == [f"{(tmp_path / 'a.xisf').as_posix()}, 1.000000",
                                            f"{(tmp_path / 'b.xisf').as_posix()}, 0.250000"]


# ---- stacking with options --------------------------------------------------------------

def _triaged(config, paths, tmp_path, reject_n=0):
    _measured_and_registered(config, paths)
    tri = P.stage_triage_send(config, TARGET, deliver=False)
    pending = P.pending_registered_frames(paths)
    rejects = [p.relative_to(paths.root).as_posix() for p in pending[:reject_n]]
    P.stage_apply_triage(config, TARGET, [_decide(tmp_path, tri["session_id"], rejects)])


def test_drizzle_data_is_made_at_registration_and_follows_triage(tree, tmp_path):
    config, paths, *_ = tree
    _triaged(config, paths, tmp_path, reject_n=1)
    kept, rejected = sorted(paths.blinked_dir.glob("*.fits")), sorted(paths.rejected_dir.glob("*.fits"))
    assert len(kept) == 7 and all(f.with_suffix(".xdrz").exists() for f in kept + rejected)
    assert not list(paths.registered_dir.glob("*.xdrz"))


def test_stack_with_formula_weights_no_ln_and_drizzle(tree, tmp_path):
    config, paths, *_ = tree
    _triaged(config, paths, tmp_path)
    backend = FakeBackend()
    opts = P.stack_options(config, weighting="galaxy", local_normalization=False, drizzle=True,
                           drizzle_scale=2, drizzle_kernel="gaussian")

    (result,) = P.stage_stack(config, TARGET, backend=backend, options=opts)

    (group,) = backend.integrations
    assert group["weighting"] == "csv" and group["local_normalization"] is False
    weights = {Path(f).name: w for f, w in group["weights"].items()}
    sharp = [w for n, w in weights.items() if "_0003" not in n]
    soft = [w for n, w in weights.items() if "_0003" in n]   # FWHM 4.5 vs 2.0 (see _with_fake_star_metrics)
    assert min(sharp) > max(soft) and max(weights.values()) == 1.0
    assert group["drizzle"]["scale"] == 2 and group["drizzle"]["kernel"] == "gaussian"
    drizzled = paths.master_dir / "masterLight_BIN-1_EXPOSURE-300.00s_FILTER-L_drizzle2x.xisf"
    assert Path(result["drizzle_path"]) == drizzled and drizzled.exists()
    assert result["weighting"] == "galaxy" and result["drizzle"]["kernel"] == "gaussian"

    from skystack.target_summary import master_integrations
    assert {m["master"].name: m["n_frames"] for m in master_integrations(paths)} == {
        "masterLight_BIN-1_EXPOSURE-300.00s_FILTER-L.xisf": 8, drizzled.name: 8}


def test_missing_drizzle_data_is_regenerated_before_stacking(tree, tmp_path):
    config, paths, *_ = tree
    _triaged(config, paths, tmp_path)
    for x in paths.blinked_dir.glob("*.xdrz"):   # as if registered before drizzle data was kept
        x.unlink()

    (result,) = P.stage_stack(config, TARGET, backend=FakeBackend(),
                              options=P.stack_options(config, drizzle=True))

    assert result.get("drizzle_path") and all(f.with_suffix(".xdrz").exists() for f in paths.blinked_dir.glob("*.fits"))
    assert not (paths.root / "drizzle_data_tmp").exists()


def test_default_stack_keeps_psf_signal_weight_and_ln(tree, tmp_path):
    config, paths, *_ = tree
    _triaged(config, paths, tmp_path)
    backend = FakeBackend()
    P.stage_stack(config, TARGET, backend=backend)
    (group,) = backend.integrations
    assert (group["weighting"], group["local_normalization"], group.get("drizzle")) == ("psf_signal", True, None)
    with pytest.raises(ValueError, match="kernel"):
        P.stack_options(config, drizzle_kernel="lanczos")


# ---- downloads ------------------------------------------------------------------------------

def test_masters_download_through_the_web_server(tree, tmp_path, monkeypatch):
    from skystack import jobs

    config, paths, *_ = tree
    paths.master_dir.mkdir(parents=True)
    master = paths.master_dir / "masterLight_BIN-1_EXPOSURE-300.00s_FILTER-L.xisf"
    master.write_bytes(b"x" * 1000)
    paths.processed_dir.mkdir(parents=True)
    (paths.processed_dir / master.name).write_bytes(b"corrected")   # same name as the master
    (paths.root / "secret.txt").write_text("no")
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(json.dumps(config))          # JSON is valid YAML
    monkeypatch.setattr(jobs, "REPO_ROOT", tmp_path)
    access = AccessConfig.from_config({"remote_access": {"enabled": True, "collaborators": {"pal@x.com": {}}}},
                                      state_file=tmp_path / "ra.json")
    server = TriageServer(access, port=0, jobs_dir=tmp_path / "jobs").start()
    base = f"http://127.0.0.1:{server.port}"
    try:
        with urllib.request.urlopen(base + download_path(TARGET, master.name), timeout=10) as r:
            assert r.read() == b"x" * 1000 and "attachment" in r.headers["Content-Disposition"]
        with urllib.request.urlopen(base + download_path(TARGET, master.name, "processed"), timeout=10) as r:
            assert r.read() == b"corrected"
        for bad in (download_path(TARGET, "secret.txt"), download_path("Other", master.name),
                    f"/triage/files/{quote(TARGET)}/{quote(master.name)}",          # no kind
                    download_path(TARGET, master.name, "elsewhere"),
                    f"/triage/files/{quote(TARGET)}/..%2Fsecret.txt"):
            with pytest.raises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(base + bad, timeout=10)
            assert e.value.code == 404
        stranger = urllib.request.Request(base + download_path(TARGET, master.name),
                                          headers={"X-Forwarded-For": "100.64.0.9", "Tailscale-User-Login": "eve@x.com"})
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(stranger, timeout=10)
        assert e.value.code == 403
    finally:
        server.stop()


# ---- rejection --------------------------------------------------------------------------------

def test_rejection_auto_by_count_or_chosen_with_thresholds(tree, tmp_path):
    from skystack import jobs

    config, paths, *_ = tree
    _triaged(config, paths, tmp_path)

    backend = FakeBackend()
    P.stage_stack(config, TARGET, backend=backend)                       # auto: 8 frames -> winsorized
    assert backend.integrations[0]["rejection"] == "WinsorizedSigmaClip"
    assert backend.integrations[0]["rejection_params"] == {"sigmaLow": 4.0, "sigmaHigh": 3.0}

    backend = FakeBackend()
    cfg = {**config, "stacking": {"rejection_params": {"linearFitHigh": 3.0, "sigmaLow": 9}}}
    (result,) = P.stage_stack(cfg, TARGET, backend=backend, options=P.stack_options(
        cfg, rejection="linear_fit", rejection_overrides={"linearFitLow": 6.0, "bogus": 1}))
    assert backend.integrations[0]["rejection"] == "LinearFit"
    assert backend.integrations[0]["rejection_params"] == {"linearFitLow": 6.0, "linearFitHigh": 3.0}
    assert result["rejection_params"] == {"linearFitLow": 6.0, "linearFitHigh": 3.0}

    backend = FakeBackend()
    P.stage_stack(config, TARGET, backend=backend, options=P.stack_options(config, rejection="none"))
    assert (backend.integrations[0]["rejection"], backend.integrations[0]["rejection_params"]) == ("NoRejection", {})
    with pytest.raises(ValueError, match="Unknown rejection"):
        P.stack_options(config, rejection="magic")

    argv = jobs.pipeline_argv("stack", "M 31", rejection="esd", rejection_params={"esdAlpha": 0.1})
    assert argv[-4:] == ["--rejection", "esd", "--rejection-param", "esdAlpha=0.1"]


def test_dsc_weighting_is_the_dsc_formula_and_not_the_default():
    from skystack import weighting as W

    assert W.DEFAULT_PRESET == "psf_signal" and W.preset({}, None)["name"] == "psf_signal"
    m = [{"psf_signal_weight": 1.0, "eccentricity": 0.4, "fwhm": 3.0, "snr": 10.0},
         {"psf_signal_weight": 3.0, "eccentricity": 0.6, "fwhm": 2.0, "snr": 30.0},
         {"psf_signal_weight": 2.0, "eccentricity": 0.5, "fwhm": 4.0, "snr": 20.0}]

    def dsc(x):
        n = lambda k, lo, hi: (x[k] - lo) / (hi - lo)
        return (33 * n("psf_signal_weight", 1, 3) + 18 * (1 - n("eccentricity", 0.4, 0.6))
                + 18 * (1 - n("fwhm", 2, 4)) + 21 * n("snr", 10, 30) + 10)

    expected = [dsc(x) for x in m]
    got = W.formula_weights(m, W.preset({}, "dsc"))
    assert got == pytest.approx([e / max(expected) for e in expected], abs=1e-6)
    assert "DSC" in W.preset({}, "dsc")["label"]
