"""The daily Dropbox transfer: queued at 07:00, started at 09:00, cancellable, on/off."""
from datetime import datetime
from types import SimpleNamespace

from skystack import jobs, schedule

CONFIG = {"schedule": {"daily_transfer": {"queue_at": "07:00", "run_at": "09:00"}}}


def test_queued_at_seven_started_at_nine_once_a_day(tmp_path, monkeypatch):
    def fake_launch(job, d):   # as if it ran and finished
        job.update(status="succeeded")
        jobs._write_job(d, job)
        return job
    monkeypatch.setattr(jobs, "_launch", fake_launch)
    assert schedule.tick(CONFIG, datetime(2026, 11, 12, 6, 59), tmp_path) is None
    job = schedule.tick(CONFIG, datetime(2026, 11, 12, 7, 0), tmp_path)
    assert job["argv"] == ["daily"] and job["not_before"] == "2026-11-12T09:00:00"
    assert job["scheduled"] == schedule.DAILY and job["requested_by"] is None
    assert schedule.tick(CONFIG, datetime(2026, 11, 12, 7, 5), tmp_path) is None     # once a day
    assert schedule.waiting(tmp_path)["id"] == job["id"]

    class Clock(datetime):   # start_next_queued compares with the time now
        now_value = datetime(2026, 11, 12, 8, 59)

        @classmethod
        def now(cls, tz=None):
            return cls.now_value
    monkeypatch.setattr(jobs, "datetime", Clock)
    assert jobs.start_next_queued(tmp_path) is None                                 # not before 09:00
    Clock.now_value = datetime(2026, 11, 12, 9, 0)
    assert jobs.start_next_queued(tmp_path)["id"] == job["id"]
    assert schedule.tick(CONFIG, datetime(2026, 11, 13, 7, 1), tmp_path)["not_before"] == "2026-11-13T09:00:00"


def test_cancel_for_the_day_and_turning_it_off(tmp_path):
    job = schedule.tick(CONFIG, datetime(2026, 11, 12, 7, 0), tmp_path)
    jobs.cancel_job(job["id"], tmp_path)                                             # cancelled today only
    assert schedule.waiting(tmp_path) is None
    assert schedule.tick(CONFIG, datetime(2026, 11, 12, 8, 0), tmp_path) is None      # not queued again today
    assert schedule.tick(CONFIG, datetime(2026, 11, 13, 7, 0), tmp_path) is not None   # back tomorrow

    s = schedule.set_enabled(CONFIG, False, "ben", tmp_path)                        # off: the waiting one goes
    assert not s["enabled"] and s["changed_by"] == "ben" and schedule.waiting(tmp_path) is None
    assert schedule.tick(CONFIG, datetime(2026, 11, 14, 7, 0), tmp_path) is None
    assert schedule.set_enabled(CONFIG, True, None, tmp_path)["enabled"]
    assert schedule.tick(CONFIG, datetime(2026, 11, 14, 7, 0), tmp_path) is not None
    assert not schedule.settings({"schedule": {"daily_transfer": {"enabled": False}}}, tmp_path / "new")["enabled"]


def test_only_the_owner_or_allowed_accounts_manage_it():
    owner, collab = SimpleNamespace(role="owner"), SimpleNamespace(role="collaborator")
    assert schedule.may_manage(owner, None)
    assert not schedule.may_manage(collab, {"role": "collaborator"})
    assert schedule.may_manage(collab, {"role": "collaborator", "manage_schedule": True})


def test_a_transfer_already_waiting_is_not_doubled(tmp_path):
    jobs.submit_request(["transfer"], tmp_path, requested_by="ben")
    assert schedule.tick(CONFIG, datetime(2026, 11, 12, 7, 0), tmp_path) is None


def test_a_server_started_after_nine_skips_the_day(tmp_path):
    assert schedule.tick(CONFIG, datetime(2026, 11, 12, 17, 0), tmp_path) is None
    assert schedule.waiting(tmp_path) is None


def test_daily_job_calibrates_the_targets_that_got_new_lights(tmp_path, monkeypatch):
    from skystack import layout
    from skystack import pipeline as P

    root = tmp_path / "data"
    config = {"data_root": str(root)}
    for t in ("M 31", "M 45"):
        (root / "Data" / t / "LIGHT" / "s1").mkdir(parents=True)
        (root / "Data" / t / "LIGHT" / "s1" / "old.fits").write_bytes(b"x")
    monkeypatch.setattr(layout, "data_root", lambda cfg: root)
    monkeypatch.setattr(layout, "legacy", lambda cfg: False)

    def transfer(cfg):    # new lights for M 45 and a brand-new target
        (root / "Data" / "M 45" / "LIGHT" / "s2").mkdir()
        (root / "Data" / "M 45" / "LIGHT" / "s2" / "a.fits").write_bytes(b"x")
        (root / "Data" / "M 45" / "LIGHT" / "s2" / "b.fits").write_bytes(b"x")
        (root / "Data" / "NGC 7000" / "LIGHT" / "s1").mkdir(parents=True)
        (root / "Data" / "NGC 7000" / "LIGHT" / "s1" / "c.fits").write_bytes(b"x")

    calibrated = {"M 45": [], "NGC 7000": []}
    monkeypatch.setattr(P, "calibrated_frames", lambda paths, sessions=None: calibrated[paths.target])

    class Incomplete(RuntimeError):
        def __init__(self):
            super().__init__("1 light frame(s) were NOT calibrated")
            self.skipped, self.failed = [{"light": "c"}], []

    def calibrate(cfg, target):
        if target == "NGC 7000":
            raise Incomplete()
        calibrated[target] += ["a_c", "b_c"]

    masters_run = []
    r = schedule.run_daily(config, tmp_path, job_id="j1", transfer=transfer,
                           masters=lambda cfg: masters_run.append(1), calibrate=calibrate)
    assert masters_run == [1]
    by = {t["target"]: t for t in r["targets"]}
    assert set(by) == {"M 45", "NGC 7000"}                                   # not M 31: nothing new
    assert (by["M 45"]["new_lights"], by["M 45"]["calibrated"], by["M 45"]["status"]) == (2, 2, "ok")
    assert by["NGC 7000"]["status"] == "incomplete" and by["NGC 7000"]["skipped"] == 1
    assert [t["target"] for t in schedule.to_continue(tmp_path)] == ["M 45"]   # only targets with calibrated lights
    schedule.mark(tmp_path, target="M 45", by="ben")
    assert schedule.to_continue(tmp_path) == []
    assert schedule.last_result(tmp_path)["job_id"] == "j1"


def test_daily_runs_through_run_routine_and_the_job_queue():
    import run_routine

    run_routine.build_parser().parse_args(["daily"])
    assert "daily" in jobs.STAGES


def test_owner_changes_the_times_and_a_waiting_transfer_moves(tmp_path):
    import pytest

    job = schedule.tick(CONFIG, datetime(2026, 11, 12, 7, 0), tmp_path)
    s = schedule.set_times(CONFIG, "06:30", "10:15", "owner", tmp_path)
    assert (s["queue_at"], s["run_at"]) == ("06:30", "10:15")
    assert jobs.read_job(job["id"], tmp_path)["not_before"] == "2026-11-12T10:15:00"
    with pytest.raises(ValueError):
        schedule.set_times(CONFIG, "10:00", "09:00", "owner", tmp_path)
    with pytest.raises(ValueError):
        schedule.set_times(CONFIG, "7am", "09:00", "owner", tmp_path)
    # the new times are used from the next day
    jobs.cancel_job(job["id"], tmp_path)
    assert schedule.tick(CONFIG, datetime(2026, 11, 13, 6, 29), tmp_path) is None
    assert schedule.tick(CONFIG, datetime(2026, 11, 13, 6, 30), tmp_path)["not_before"] == "2026-11-13T10:15:00"


def test_run_now_when_the_server_missed_the_morning(tmp_path):
    late = datetime(2026, 11, 12, 11, 30)
    assert schedule.tick(CONFIG, late, tmp_path) is None            # missed the window: skipped
    job = schedule.run_now(CONFIG, "owner", tmp_path, now=late)
    assert job["argv"] == ["daily"] and job["not_before"] == "2026-11-12T11:30:00"
    assert job["scheduled"] == schedule.DAILY and job["requested_by"] == "owner"
    assert schedule.tick(CONFIG, datetime(2026, 11, 12, 7, 30), tmp_path) is None   # counts as today's
    # pressed again while it waits: the same job, not a second one
    again = schedule.run_now(CONFIG, "owner", tmp_path, now=datetime(2026, 11, 12, 11, 31))
    assert again["id"] == job["id"] and len(jobs.waiting_jobs(tmp_path)) == 1


def test_run_now_starts_a_waiting_transfer_at_once(tmp_path):
    queued = schedule.tick(CONFIG, datetime(2026, 11, 12, 7, 0), tmp_path)
    job = schedule.run_now(CONFIG, "owner", tmp_path, now=datetime(2026, 11, 12, 7, 10))
    assert job["id"] == queued["id"] and job["not_before"] == "2026-11-12T07:10:00"
