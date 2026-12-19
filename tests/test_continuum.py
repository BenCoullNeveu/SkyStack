"""Continuum subtraction: job plan, the generated PCS driver, and the stage with PixInsight faked."""
import json

import pytest

from skystack import continuum as CS
from tests.test_color import _master
from tests.test_pipeline import TARGET, tree  # noqa: F401  (fixture)

PCS_LIKE = '''#engine v8
var ToolParameters = { nbStarView: undefined };
function continuumSubtract() {
    let optResult = optimizeWeights(validBB, validNB);
    let weights   = optResult.weights;
    let scale     = optResult.scale;
}
function main() { showDialog(); }

main();
'''


def test_plan_pairs_narrowband_with_its_broadband(tmp_path):
    m = {ch: tmp_path / f"{ch}.xisf" for ch in ("H", "O", "S", "R", "B")}
    jobs = CS.plan(m, CS.DEFAULT_BROADBAND)
    assert [(j["channel"], j["bb_channels"]) for j in jobs] == [("H", ["R"]), ("O", ["B"])]   # O with B only
    assert CS.plan(m, CS.DEFAULT_BROADBAND, channels=["o"])[0]["channel"] == "O"
    assert CS.plan({"H": m["H"], "O": m["O"]}, CS.DEFAULT_BROADBAND) == []
    assert [j["channel"] for j in CS.plan(m, {"S": ["R"]})] == ["S"]


def test_settings():
    s = CS.settings({})
    assert s["star_removal"] == "starxterminator" and s["broadband"] == {"H": ["R"], "O": ["G", "B"]}
    assert CS.settings({"continuum": {"broadband": {"ha": ["r"]}}}, "none")["broadband"] == {"HA": ["R"]}
    with pytest.raises(ValueError, match="star removal"):
        CS.settings({}, "magic")


def test_build_script_removes_main_and_reports_the_fit():
    js = CS.build_script(PCS_LIKE)
    assert js.startswith("#engine v8")
    assert "\nmain();" not in js and "// main(); -- removed by SkyStack" in js
    assert "SKY_LAST = { weights: weights, scale: scale" in js
    assert "continuumSubtract();" in js and "continuum_complete.tmp" in js
    with pytest.raises(RuntimeError, match="main"):
        CS.build_script("function main() {}")


def test_stage_continuum(tree, tmp_path, monkeypatch):
    config, paths, *_ = tree
    ha, r, o, g, b = (_master(paths, f) for f in ("Ha", "R", "OIII", "G", "B"))
    pcs = tmp_path / "PI" / "PhotometricContinuumSubtraction.js"
    pcs.parent.mkdir()
    pcs.write_text(PCS_LIKE)
    monkeypatch.setattr(CS, "pcs_source_path", lambda cfg: pcs)
    import astro_utils.pixinsight_cli as cli
    monkeypatch.setattr(cli, "CONFIG_DIR", tmp_path / "PixStack")

    def fake_pcs(cfg, script, timeout_s):
        params = json.loads((tmp_path / "PixStack" / CS.PARAMS_NAME).read_text())
        assert params["starless"] and params["star_removal_method"] == 1
        out = []
        for job in params["jobs"]:
            open(job["out_stars"], "wb").write(b"cs")
            open(job["out_starless"], "wb").write(b"sl")
            out.append({"channel": job["channel"], "broadband": job["bb_channels"], "status": "ok",
                        "stars": job["out_stars"], "starless": job["out_starless"],
                        "weights": [1.0 / len(job["bb"])] * len(job["bb"]), "scale": 0.12, "n_stars": 300})
        (tmp_path / "PixStack" / CS.RESULT_NAME).write_text(json.dumps(out))

    monkeypatch.setattr(CS, "_run_pcs", fake_pcs)
    info = CS.stage_continuum(config, TARGET)

    assert [(x["channel"], x["broadband"]) for x in info["results"]] == [("H", ["R"]), ("O", ["G", "B"])]
    found = CS.continuum_masters(paths)
    assert found["H"]["stars"].name == ha.stem + "_contsub.xisf"
    assert found["O"]["starless"].name == o.stem + "_contsub_starless.xisf"
    from skystack.triage_server import download_kind, downloadable_files
    assert downloadable_files(config, TARGET)[("continuum", found["H"]["stars"].name)] == found["H"]["stars"]
    assert download_kind(found["H"]["stars"], paths) == "continuum"


def test_stage_continuum_needs_pairs(tree):
    config, paths, *_ = tree
    _master(paths, "Ha")
    with pytest.raises(RuntimeError, match="Nothing to continuum-subtract"):
        CS.stage_continuum(config, TARGET)


def test_continuum_files_starless_first_and_previews(tree, monkeypatch):
    config, paths, *_ = tree
    d = paths.processed_dir / CS.CONTINUUM_DIR
    d.mkdir(parents=True)
    for name in ("a_H_contsub.xisf", "a_H_contsub_starless.xisf", "a_O_contsub.xisf", "a_O_contsub_starless.xisf"):
        (d / name).write_bytes(b"x")
    assert [p.name for p in CS.continuum_files(paths)] == [
        "a_H_contsub_starless.xisf", "a_O_contsub_starless.xisf", "a_H_contsub.xisf", "a_O_contsub.xisf"]
    assert set(CS.continuum_previews(paths).values()) == {None}
    from skystack import target_summary as T
    made = []
    monkeypatch.setattr(T, "make_previews", lambda files, force=False: made.extend(files) or [])
    CS.make_previews(paths)
    assert [p.name for p in made][:2] == ["a_H_contsub_starless.xisf", "a_O_contsub_starless.xisf"]
