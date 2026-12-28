"""Far frames making the union canvas too large: detection, previews, the decision and registration."""
import pytest

from skystack import canvas as CV
from skystack import jobs
from skystack import pipeline as P
from tests.backends.fake_backend import FakeBackend
from tests.test_canvas import make_frame
from tests.test_pipeline import TARGET, tree  # noqa: F401  (fixture)


def _cluster(n=8, far=((600.0, 0.0),)):
    """n frames dithered around the target, plus frames offset by `far` pixels (400x300 frames)."""
    frames = [make_frame(f"f{i}.fits", dx=(i % 3) * 10.0, dy=(i % 2) * 8.0) for i in range(n)]
    frames += [make_frame(f"far{i}.fits", dx=dx, dy=dy) for i, (dx, dy) in enumerate(far)]
    return frames


def test_check_canvas_finds_the_far_frame(tmp_path):
    frames = _cluster()
    check = CV.check_canvas(frames, frames[0], max_area_ratio=1.6, far_offset=0.25)
    assert [f.path.name for f in check["far"]] == ["far0.fits"]
    assert check["too_large"] and check["ratio"] > 2.4            # 600 px off a 400 px frame
    assert check["ratio_without_far"] < 1.2 and check["size_without_far"][0] < check["size"][0]
    for without in (False, True):
        out = CV.plot_footprints(check, tmp_path / f"p{without}.png", without_far=without)
        assert out.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


def test_check_canvas_leaves_dithers_and_mosaics_alone():
    dithered = _cluster(far=())
    check = CV.check_canvas(dithered, dithered[0])
    assert check["far"] == [] and not check["too_large"]
    half = [make_frame(f"a{i}.fits") for i in range(4)] + [make_frame(f"b{i}.fits", dx=600) for i in range(4)]
    check = CV.check_canvas(half, half[0])
    assert check["too_large"] and check["far"] == []              # an even split is a mosaic


@pytest.fixture
def solved_tree(tree, monkeypatch):
    """The tree's 8 calibrated lights, 'plate solved' as 7 dithered frames and one 250 px away (400 px frames)."""
    config, paths, *_ = tree
    frames = P.calibrated_frames(paths)
    fake = {f: make_frame(str(f), dx=(i % 3) * 10.0) for i, f in enumerate(frames[:-1])}
    fake[frames[-1]] = make_frame(str(frames[-1]), dx=250.0)   # far, but still overlapping the others
    for f, s in fake.items():
        s.path = f
    import skystack.platesolve as ps
    monkeypatch.setattr(ps, "solve_frames", lambda images, cfg: {p: fake[p] for p in images})
    monkeypatch.setattr(CV, "render_reference",
                        lambda orientation, canvas, path, extra_keywords=None: path.parent.mkdir(
                            parents=True, exist_ok=True) or path.write_bytes(b"ref"))
    return config, paths, frames


def test_reference_asks_then_remembers_the_decision(solved_tree):
    config, paths, frames = solved_tree
    with pytest.raises(P.CanvasDecisionNeeded, match="far from the others"):
        P.stage_reference(config, TARGET)
    check = P.load_state(paths)["canvas_check"]
    assert check["pending"] and check["frames"] == [str(frames[-1])]
    assert (paths.reference_dir / P.CANVAS_PREVIEW).exists()
    assert (paths.reference_dir / P.CANVAS_PREVIEW_WITHOUT_FAR).exists()

    P.stage_reference(config, TARGET, far_frames="reject")
    state = P.load_state(paths)
    assert not state["canvas_check"]["pending"] and state["canvas_check"]["decision"] == "reject"
    assert state["reference"]["excluded"] == [str(frames[-1])]
    small = state["reference"]["canvas"]["width"]

    P.stage_reference(config, TARGET)   # "ask" again: the same far frame, so the earlier choice applies
    assert P.load_state(paths)["reference"]["excluded"] == [str(frames[-1])]

    reg = P.stage_register(config, TARGET, backend=FakeBackend())
    assert reg["registered"] == 7                                  # the far frame is left out
    assert P.frame_key(frames[-1]) not in {P.frame_key(p) for p in P.pending_registered_frames(paths)}

    P.stage_reference(config, TARGET, far_frames="keep")            # changing your mind: a bigger canvas
    state = P.load_state(paths)
    assert state["reference"]["excluded"] == [] and state["reference"]["canvas"]["width"] > small


def test_far_frames_argv_and_decision_status():
    assert jobs.pipeline_argv("run", "M 31", far_frames="reject")[-2:] == ["--far-frames", "reject"]
    assert "--far-frames" in jobs.pipeline_argv("redo", "M 31", far_frames="keep")


def test_bad_plate_solutions_are_kept_out_of_the_canvas():
    frames = _cluster(far=())
    wrong_sky = make_frame("pole.fits", ra=16.4, dec=89.8)              # the solver matched the pole
    wrong_scale = make_frame("scale.fits")
    wrong_scale.wcs.wcs.cd = wrong_scale.wcs.wcs.cd * 2.0                # 2"/px instead of 1"/px
    good, bad = CV.plausible_solutions(frames + [wrong_sky, wrong_scale])
    assert {f.path.name for f in bad} == {"pole.fits", "scale.fits"} and len(good) == len(frames)


def test_rotated_minority_is_split_off_not_marked_far():
    main = [make_frame(f"m{i}.fits", rot_deg=30.0 + (i % 3)) for i in range(10)]
    flipped = [make_frame(f"flip{i}.fits", rot_deg=210.0) for i in range(3)]     # meridian flip: not rotated
    other = [make_frame(f"o{i}.fits", rot_deg=-5.0) for i in range(2)]          # another camera angle
    frames = main + flipped + other
    assert CV.choose_orientation_frame(other + main).path.name.startswith("m")
    aligned, rotated = CV.split_rotated(frames, 5.0)
    assert sorted(f.path.name for f in rotated) == ["o0.fits", "o1.fits"]
    assert CV.split_rotated(frames, 40.0)[1] == []                              # threshold is user-set
    check = CV.check_canvas(frames, CV.choose_orientation_frame(frames))
    assert check["far"] == [] and "n_rotated" not in check                      # rotation never makes 'far'


def test_rotation_allowance_follows_the_threshold():
    none, five, ten = (CV.rotation_allowance(a, 6248, 4176) for a in (0, 5, 10))
    assert none["canvas_growth"] == 1.0 and none["min_overlap"] == 1.0
    assert none["max_canvas_area"] == CV.DITHER_ALLOWANCE
    assert 1.15 < five["canvas_growth"] < 1.22 and 1.3 < ten["canvas_growth"] < 1.42
    assert five["min_overlap"] > ten["min_overlap"] > 0.8
    assert CV.rotation_allowance(185, 6248, 4176)["canvas_growth"] == five["canvas_growth"]   # modulo 180
    assert P.canvas_limits({"max_canvas_area": 1.3}, make_frame("a"), 10.0)["max_canvas_area"] == 1.3
    assert P.canvas_limits({}, make_frame("a", width=400, height=300), 10.0)["max_canvas_area_auto"]


def test_rotated_frames_are_registered_but_not_in_the_canvas(solved_tree, monkeypatch):
    config, paths, frames = solved_tree
    import skystack.platesolve as ps
    fake = {f: make_frame(str(f), dx=(i % 3) * 10.0) for i, f in enumerate(frames)}
    fake[frames[-1]] = make_frame(str(frames[-1]), rot_deg=30.0)       # turned 30 degrees, same field
    for f, s in fake.items():
        s.path = f
    monkeypatch.setattr(ps, "solve_frames", lambda images, cfg: {p: fake[p] for p in images})
    P.stage_reference(config, TARGET, far_frames="reject")              # even with "reject"
    ref = P.load_state(paths)["reference"]
    assert ref["rotated"] == [str(frames[-1])] and ref["excluded"] == []
    assert ref["canvas"]["width"] < 440 and ref["limits"]["max_rotation"] == 5.0   # no rotated corners
    assert P.stage_register(config, TARGET, backend=FakeBackend())["registered"] == 8

    P.stage_reference(config, TARGET, max_rotation=45.0, rebuild=True)  # a looser threshold: in the canvas
    ref = P.load_state(paths)["reference"]
    assert ref["rotated"] == [] and ref["canvas"]["width"] > 440
    assert jobs.pipeline_argv("run", "M 31", max_rotation=7.5)[-2:] == ["--max-rotation", "7.5"]


def test_frames_with_no_overlap_are_found_but_not_a_mosaic():
    frames = _cluster(far=((250.0, 0.0), (2000.0, 0.0), (0.0, -900.0)))   # partly over, apart, apart
    names = sorted(f.path.name for f in CV.disjoint_frames(frames, frames[0]))
    assert names == ["far1.fits", "far2.fits"]
    mosaic = [make_frame(f"a{i}.fits") for i in range(4)] + [make_frame(f"b{i}.fits", dx=2000) for i in range(4)]
    assert CV.disjoint_frames(mosaic, mosaic[0]) == []


def test_reference_discards_frames_with_no_overlap(solved_tree, monkeypatch):
    config, paths, frames = solved_tree
    import skystack.platesolve as ps
    fake = {f: make_frame(str(f), dx=(i % 3) * 10.0) for i, f in enumerate(frames)}
    fake[frames[-1]] = make_frame(str(frames[-1]), dx=1000.0)          # apart from the others (400 px frames)
    for f, s in fake.items():
        s.path = f
    monkeypatch.setattr(ps, "solve_frames", lambda images, cfg: {p: fake[p] for p in images})
    P.stage_reference(config, TARGET)                                    # no prompt: the rest fit
    state = P.load_state(paths)
    assert state["reference"]["no_overlap"] == [str(frames[-1])]
    assert not state["canvas_check"]["pending"] and state["canvas_check"]["ratio"] < 1.3
    assert state["canvas_check"]["n_frames"] == 7                         # not in the preview either
    reg = P.stage_register(config, TARGET, backend=FakeBackend())
    assert reg["registered"] == 7
