"""AutoIntegrate colour images: combinations, setup file, patch, and the stage with PixInsight faked."""
import json
from pathlib import Path

import pytest

from skystack import color as C
from skystack import continuum as CS
from skystack import jobs
from skystack.triage_server import download_kind, downloadable_files
from tests.test_pipeline import TARGET, tree  # noqa: F401  (fixture)


def _master(paths, filt, exptime=300, drizzle=False):
    paths.master_dir.mkdir(parents=True, exist_ok=True)
    name = f"masterLight_BIN-1_EXPOSURE-{exptime:.2f}s_FILTER-{filt}" + ("_drizzle_2x" if drizzle else "") + ".xisf"
    (paths.master_dir / name).write_bytes(b"m")
    return paths.master_dir / name


def _install_fake(tmp_path, monkeypatch, fail_first=False):
    """AutoIntegrate 'installed', and a fake run that writes the JPEG. Returns the setups it saw."""
    script = tmp_path / "AutoIntegrate.js"
    script.write_text("")
    monkeypatch.setattr(C, "SCRIPT", script)
    seen = []

    def fake_run(cfg, setup, log_path, timeout_s):
        s = json.loads(setup.read_text())
        seen.append(s)
        if not (fail_first and len(seen) == 1):
            (setup.parent / "out" / "AutoProcessed" / "AutoRGB_enh.jpg").write_bytes(b"jpg")
        return 0

    monkeypatch.setattr(C, "_run_pixinsight", fake_run)
    monkeypatch.setattr(C, "prepare_inputs", lambda cfg, paths, sources, opts: ({x: x for x in sources}, {}))
    return seen


def test_combinations():
    assert C.available_combinations("SHO") == ["SHO", "Enhanced SHO", "HOS", "HSO", "OHS", "HOO", "Foraxx"]
    assert C.available_combinations("RGBHO") == ["HOO", "Foraxx", "RGB", "HaRGB", "HaOIII-RGB"]
    assert "HaOIII-LRGB" in C.available_combinations("LRGBHO")
    assert C.default_combinations("SHO") == ["Enhanced SHO"]
    assert C.default_combinations("HO") == ["HOO"]
    assert C.default_combinations("RGBHO") == ["RGB", "HaOIII-RGB"]
    assert C.default_combinations("LRGBH") == ["LRGB", "HaLRGB"]
    assert C.default_combinations("LRGBSHO") == ["LRGB", "HaOIII-LRGB"]
    assert C.default_combinations("LRGB") == ["LRGB"]
    assert C.default_combinations("H") == [] and C.pick_scheme("H") is None
    assert C.pick_scheme({"L", "R", "G", "B"})["channels"] == ["B", "G", "L", "R"]
    assert C.resolve_combinations({"color_image": {"combinations": ["OHS", "SHO", "OHS"]}}, "SHO") == ["OHS", "SHO"]
    assert C.resolve_combinations({}, "SHO", ["HOO"]) == ["HOO"]
    with pytest.raises(ValueError, match="Unknown combination"):
        C.resolve_combinations({}, "SHO", ["XYZ"])


def test_build_setup_narrowband(tmp_path):
    combo = C.combination("SHO")
    setup = C.build_setup({"H": tmp_path / "Master_H.xisf"}, combo, tmp_path / "out", rc_astro=True)
    assert setup["autocontinue"] and setup["output_dir"] == str(tmp_path / "out")
    assert setup["params"]["Narrowband mapping"] == "SHO" and setup["params"]["Use BlurXTerminator"]
    assert setup["params"]["Enh narrowband fix star colors"]
    assert setup["files"][0] == [str(tmp_path / "Master_H.xisf")] and setup["files"][1:] == [None] * 4
    ohs = C.build_setup({}, C.combination("OHS"), tmp_path)["params"]
    assert (ohs["Narrowband R mapping"], ohs["Narrowband G mapping"], ohs["Narrowband B mapping"]) == ("O", "H", "S")
    extra = {"narrowband": {"Enh narrowband remove green": True}, "all": {"Save final image as JPG": False}}
    tuned = C.build_setup({}, combo, tmp_path, extra=extra)["params"]
    assert tuned["Enh narrowband remove green"] and tuned["Save final image as JPG"] is False
    rgb = C.build_setup({}, C.combination("RGB"), tmp_path, extra=extra)["params"]
    assert "Enh narrowband remove green" not in rgb and "Narrowband mapping" not in rgb
    assert "Use BlurXTerminator" not in rgb


def test_narrowband_into_broadband_expressions(tmp_path):
    assert C.mapping_expressions(C.combination("HaRGB")) == {"R": "R + 1*(H - med(H))", "G": "G", "B": "B"}
    cfg = {"nb_boost": {"H": 0.8, "O": 1.2}, "oiii_green": 0.5, "luminance_boost": {"H": 0.6}}
    assert C.mapping_expressions(C.combination("HaOIII-LRGB"), cfg) == {
        "R": "R + 0.8*(H - med(H))", "G": "G + 0.6*(O - med(O))", "B": "B + 1.2*(O - med(O))",
        "L": "L + 0.6*(H - med(H))"}
    assert C.mapping_expressions(C.combination("HaLRGB"), {"luminance_boost": {"H": 0}})["L"] == "L"
    assert C._with_ids("L + 1*(H - med(H))", {"L": "SKY_C_L", "H": "SKY_C_H"}) == "SKY_C_L + 1*(SKY_C_H - med(SKY_C_H))"
    with pytest.raises(ValueError, match="combine_channels"):
        C.build_setup({}, C.combination("HaRGB"), tmp_path)


def test_foraxx_is_dynamic_sho_or_hoo(tmp_path):
    sho = C.build_setup({}, C.combination("Foraxx", "SHO"), tmp_path)["params"]
    assert sho["Narrowband mapping"] == "Dynamic SHO" and sho["Narrowband R mapping"] == "(O^~O)*S + ~(O^~O)*H"
    hoo = C.build_setup({}, C.combination("Foraxx", "HO"), tmp_path)["params"]
    assert hoo["Narrowband mapping"] == "Dynamic HOO" and hoo["Narrowband R mapping"] == "H"
    assert C.combination("Foraxx", "SHOR")["channels"] == ["H", "O", "S"]


def test_patch_needs_both_points():
    src = "x\n" + C._OLD_LOAD + "y\n" + C._OLD_RUN + "\n"
    out = C.patch_autointegrate(src)
    assert "skyshare_autocontinue" in out and "autoContinueButton" in out
    with pytest.raises(RuntimeError, match="patch point"):
        C.patch_autointegrate("nothing here")


def test_color_masters_skip_drizzle_and_map_filters(tree):
    config, paths, *_ = tree
    _master(paths, "Ha")
    _master(paths, "OIII")
    _master(paths, "OIII", drizzle=True)
    _master(paths, "L")
    masters = C.color_masters(paths)
    assert set(masters) == {"H", "O", "L"}
    assert "drizzle" not in masters["O"].name


def test_stage_color_retries_without_rc_astro(tree, tmp_path, monkeypatch):
    config, paths, *_ = tree
    for f in ("H", "O", "S"):
        _master(paths, f)
    seen = _install_fake(tmp_path, monkeypatch, fail_first=True)
    info = C.stage_color(config, TARGET, combos=["SHO"])

    assert [s["params"].get("Use BlurXTerminator", False) for s in seen] == [True, False]
    assert sorted(p.split("Master_")[1] for p in seen[0]["files"][0]) == ["H.xisf", "O.xisf", "S.xisf"]
    (r,) = info["results"]
    assert r["combination"] == "SHO" and r["status"] == "ok" and r["rc_astro"] is False
    jpg = paths.processed_dir / "color" / f"{TARGET}_SHO.jpg"
    assert jpg.read_bytes() == b"jpg" and C.color_images(paths) == [jpg]
    assert not (paths.root / "color_work").exists()
    assert downloadable_files(config, TARGET)[("color", jpg.name)] == jpg
    assert download_kind(jpg, paths) == "color"
    assert jpg not in __import__("skystack.pipeline", fromlist=["x"]).processed_masters(paths)


def test_stage_color_several_combinations_and_continuum_first(tree, tmp_path, monkeypatch):
    config, paths, *_ = tree
    masters = {f: _master(paths, f) for f in ("R", "G", "B", "Ha", "OIII")}
    seen = _install_fake(tmp_path, monkeypatch)
    made = []

    def fake_continuum(cfg, target, star_removal=None, channels=None):
        made.append(sorted(channels))
        for ch, f in (("H", "Ha"), ("O", "OIII")):
            if ch in channels:
                CS.output_paths(paths, masters[f])["stars"].parent.mkdir(parents=True, exist_ok=True)
                CS.output_paths(paths, masters[f])["stars"].write_bytes(b"cs")

    monkeypatch.setattr(CS, "stage_continuum", fake_continuum)
    combined = []

    def fake_combine(cfg, paths_, combo, inputs, ccfg):
        combined.append((combo["name"], dict(inputs)))
        out = paths_.root / "color_work" / "_combined" / combo["name"]
        out.mkdir(parents=True, exist_ok=True)
        files = {ch: out / f"Master_{ch}.xisf" for ch in "RGB"}
        for f in files.values():
            f.write_bytes(b"c")
        return files, C.mapping_expressions(combo, ccfg)

    monkeypatch.setattr(C, "combine_channels", fake_combine)
    info = C.stage_color(config, TARGET, combos=["HOO", "HaRGB", "SHO"], rc_astro=False)

    assert made == [["H"]]   # only what HaRGB needs
    by = {r["combination"]: r for r in info["results"]}
    assert by["HOO"]["status"] == "ok" and not by["HOO"]["continuum_subtracted"]
    assert by["HaRGB"]["status"] == "ok" and by["HaRGB"]["continuum_subtracted"]
    assert by["HaRGB"]["inputs"]["H"].endswith("_contsub.xisf") and by["HaRGB"]["inputs"]["R"] == str(masters["R"])
    assert by["SHO"]["status"] == "skipped"
    assert combined[0][0] == "HaRGB" and combined[0][1]["H"].name.endswith("_contsub.xisf")
    hargb = seen[-1]                                                   # HaRGB, after HOO
    assert "Narrowband mapping" not in hargb["params"]                 # plain RGB for AutoIntegrate
    assert sorted(Path(f).name for f in hargb["files"][0]) == ["Master_B.xisf", "Master_G.xisf", "Master_R.xisf"]
    assert by["HaRGB"]["expressions"]["R"] == "R + 1*(H - med(H))"
    assert {p.name for p in C.color_images(paths)} == {f"{TARGET}_HOO.jpg", f"{TARGET}_HaRGB.jpg"}

    # second run: the continuum-subtracted Ha is fresh, so it isn't remade
    C.stage_color(config, TARGET, combos=["HaRGB"], rc_astro=False)
    assert made == [["H"]]


def test_stage_color_without_continuum_combines_the_plain_narrowband(tree, tmp_path, monkeypatch):
    config, paths, *_ = tree
    masters = {f: _master(paths, f) for f in ("R", "G", "B", "Ha")}
    _install_fake(tmp_path, monkeypatch)

    def broken(*a, **k):
        raise RuntimeError("PCS not found")

    used = []

    def fake_combine(cfg, paths_, combo, inputs, ccfg):
        used.append(inputs["H"])
        out = paths_.root / "color_work" / "_combined" / combo["name"]
        out.mkdir(parents=True, exist_ok=True)
        files = {ch: out / f"Master_{ch}.xisf" for ch in "RGB"}
        for f in files.values():
            f.write_bytes(b"c")
        return files, {}

    monkeypatch.setattr(CS, "stage_continuum", broken)
    monkeypatch.setattr(C, "combine_channels", fake_combine)
    info = C.stage_color(config, TARGET, combos=["HaRGB"], rc_astro=False)
    assert info["results"][0]["status"] == "ok" and not info["results"][0]["continuum_subtracted"]
    assert used == [masters["Ha"]]


def test_stage_color_errors(tree, tmp_path, monkeypatch):
    config, paths, *_ = tree
    monkeypatch.setattr(C, "SCRIPT", tmp_path / "missing.js")
    with pytest.raises(RuntimeError, match="install-autointegrate"):
        C.stage_color(config, TARGET)
    (tmp_path / "missing.js").write_text("")
    _master(paths, "H")
    with pytest.raises(RuntimeError, match="No colour combination"):
        C.stage_color(config, TARGET)


def test_color_job_argv():
    assert jobs.pipeline_argv("color", "M 31", sessions=["2025-01-01"]) == ["color", "-t", "M 31"]
    assert jobs.pipeline_argv("color", "M 31", combos=["SHO", "HaRGB"], rc_astro=False, continuum=True,
                              star_removal="none") == [
        "color", "-t", "M 31", "--continuum", "--no-rc-astro", "--combo", "SHO", "--combo", "HaRGB",
        "--star-removal", "none"]
    assert jobs.pipeline_argv("continuum", "M 31", star_removal="starnet2") == [
        "continuum", "-t", "M 31", "--star-removal", "starnet2"]
    finish = jobs.pipeline_argv("finish", "M 31", decisions=["d.json"], continuum=False, color=True, combos=["HOO"])
    assert finish[-1] == "d.json"
    assert "--no-continuum" in finish and "--color" in finish and finish[finish.index("--combo") + 1] == "HOO"


def test_enhanced_sho_setup(tmp_path):
    combo = C.combination("Enhanced SHO")
    params = C.build_setup({}, combo, tmp_path)["params"]
    assert params["Narrowband mapping"] == "User defined"
    assert (params["Narrowband R mapping"], params["Narrowband G mapping"], params["Narrowband B mapping"]) == (
        "S", "0.8*H", "O")
    assert C.build_setup({}, combo, tmp_path, enhanced={"green": 0.7})["params"]["Narrowband G mapping"] == "0.7*H"
    assert params["Enh narrowband fix star colors"] and params["Enh narrowband more orange"]
    assert "Enh narrowband more orange" not in C.build_setup({}, C.combination("SHO"), tmp_path)["params"]


def test_enhanced_sho_is_finished_after_autointegrate(tree, tmp_path, monkeypatch):
    config, paths, *_ = tree
    for f in ("H", "O", "S"):
        _master(paths, f)
    script = tmp_path / "AutoIntegrate.js"
    script.write_text("")
    monkeypatch.setattr(C, "SCRIPT", script)

    def fake_run(cfg, setup, log_path, timeout_s):
        out = setup.parent / "out" / "AutoProcessed"
        (out / "AutoRGB_enh.jpg").write_bytes(b"ai-jpg")
        (out / "AutoRGB_enh.xisf").write_bytes(b"ai-xisf")
        return 0

    finished = []

    def fake_finish(cfg, src, out_xisf, out_jpg, opts):
        finished.append((src.name, opts["saturation"], opts["green"]))
        out_xisf.write_bytes(b"fin-xisf")
        out_jpg.write_bytes(b"fin-jpg")

    monkeypatch.setattr(C, "_run_pixinsight", fake_run)
    monkeypatch.setattr(C, "finish_image", fake_finish)
    monkeypatch.setattr(C, "prepare_inputs", lambda cfg, paths, sources, opts: ({x: x for x in sources}, {}))
    info = C.stage_color(config, TARGET, combos=["Enhanced SHO", "SHO"], rc_astro=False)
    by = {r["combination"]: r for r in info["results"]}
    assert by["Enhanced SHO"]["finished"] and not by["SHO"]["finished"]
    assert finished == [("AutoRGB_enh.xisf", 0.25, 0.8)]
    jpg = paths.processed_dir / "color" / f"{TARGET}_Enhanced_SHO.jpg"
    assert jpg.read_bytes() == b"fin-jpg"
    assert (paths.processed_dir / "color" / f"{TARGET}_SHO.jpg").read_bytes() == b"ai-jpg"
    assert not list((paths.processed_dir / "color").glob("*.xisf"))   # JPEG only unless asked
    assert [Path(f).suffix for f in C.color_files(paths)] == [".jpg", ".jpg"]

    info = C.stage_color(config, TARGET, combos=["Enhanced SHO", "SHO"], rc_astro=False, keep_xisf=True)
    assert info["keep_xisf"]
    assert (paths.processed_dir / "color" / f"{TARGET}_Enhanced_SHO.xisf").read_bytes() == b"fin-xisf"
    assert (paths.processed_dir / "color" / f"{TARGET}_SHO.xisf").read_bytes() == b"ai-xisf"

    C.stage_color(config, TARGET, combos=["SHO"], rc_astro=False)   # a rerun without: the old XISF goes
    assert not (paths.processed_dir / "color" / f"{TARGET}_SHO.xisf").exists()


def test_prepare_inputs_crops_copies_once_for_all_combinations(tree, tmp_path, monkeypatch):
    config, paths, *_ = tree
    masters = [_master(paths, f) for f in ("H", "O", "S")]
    import astro_utils.pixinsight_cli as cli
    monkeypatch.setattr(cli, "CONFIG_DIR", tmp_path / "PixStack")
    runs = []

    def fake_script(cfg, script, done, timeout_s, what):
        runs.append(script.name)
        params = json.loads((tmp_path / "PixStack" / "color_prep_params.json").read_text())
        assert params["crop"]["enabled"] and params["gradient"]["method"] == "gradient_correction"
        items = []
        for it in params["items"]:
            open(it["output"], "wb").write(b"prepared")
            items.append({**it, "gradient": "ok"})
        (tmp_path / "PixStack" / "color_prep_result.json").write_text(json.dumps(
            {"crop": [10, 12, 90, 70], "size": [100, 80], "items": items}))

    monkeypatch.setattr(C, "run_pixscript", fake_script)
    opts = C.prepare_settings(config)
    prepared, info = C.prepare_inputs(config, paths, masters + masters[:1], opts)
    assert runs == ["color_prep_script.js"] and len(prepared) == 3
    assert all(v.read_bytes() == b"prepared" and v.parent.name == "_prepared" for v in prepared.values())
    assert all(m.read_bytes() == b"m" for m in masters)   # the masters themselves are untouched
    assert info["autocrop"] == [10, 12, 90, 70] and info["gradient"] == "gradient_correction"

    off = C.prepare_settings(config, autocrop=False, gradient="none")
    same, info = C.prepare_inputs(config, paths, masters, off)
    assert same == {m: m for m in masters} and runs == ["color_prep_script.js"]

    def broken(*a, **k):
        raise RuntimeError("GraXpert not installed")

    monkeypatch.setattr(C, "run_pixscript", broken)
    fallback, info = C.prepare_inputs(config, paths, masters, opts)
    assert fallback == {m: m for m in masters} and "GraXpert" in info["error"]
    with pytest.raises(ValueError, match="gradient"):
        C.prepare_settings(config, gradient="magic")


def test_color_argv_prepare_options():
    argv = jobs.pipeline_argv("color", "M 31", autocrop=False, gradient="graxpert_sample_free")
    assert argv[-3:] == ["--no-autocrop", "--gradient", "graxpert_sample_free"]


def test_lrgb_results_are_found(tmp_path):
    out = tmp_path / "AutoProcessed"
    out.mkdir()
    assert C._result(tmp_path) is None
    (out / "AutoLRGB.jpg").write_bytes(b"x")
    assert C._result(tmp_path).name == "AutoLRGB.jpg"                # AutoIntegrate's name for LRGB
    (out / "AutoLRGB_enh.jpg").write_bytes(b"x")
    assert C._result(tmp_path).name == "AutoLRGB_enh.jpg"


def test_remove_images_deletes_jpeg_and_xisf_only_in_the_colour_folder(tree):
    config, paths, *_ = tree
    d = paths.processed_dir / C.COLOR_DIR
    d.mkdir(parents=True)
    for stem in ("a_SHO", "a_HOO"):
        (d / f"{stem}.jpg").write_bytes(b"j")
        (d / f"{stem}.xisf").write_bytes(b"x")
    outside = paths.processed_dir / "keep.jpg"
    outside.write_bytes(b"k")
    assert C.remove_images(paths, ["a_HOO.jpg", "../keep.jpg", "missing.jpg", "a_SHO.xisf"]) == ["a_HOO.jpg"]
    assert sorted(p.name for p in d.iterdir()) == ["a_SHO.jpg", "a_SHO.xisf"]
    assert outside.exists()
