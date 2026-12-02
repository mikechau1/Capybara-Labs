"""The ingestion schedule (card M4-10)."""

import logging
from pathlib import Path

import pytest

from app.config import Settings
from app.modules.sources import pipeline, scheduler


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def test_runs_every_interval_from_start_to_start():
    clock = FakeClock()
    started: list[float] = []

    def run():
        started.append(clock.now)
        clock.now += 40  # each run takes 40 s

    scheduler.run_forever(300, run=run, sleep=clock.sleep, clock=clock, runs=3)
    assert started == [0, 300, 600]
    assert clock.sleeps == [260, 260]


def test_a_run_longer_than_the_interval_is_followed_straight_away():
    clock = FakeClock()

    def run():
        clock.now += 400

    scheduler.run_forever(300, run=run, sleep=clock.sleep, clock=clock, runs=3)
    assert clock.sleeps == [0, 0]  # never two at once, never a wait


def test_a_failing_source_does_not_stop_the_schedule(caplog):
    reports = [
        pipeline.IngestReport(source="a-broken", error="401: Unauthorized"),
        pipeline.IngestReport(source="b-docs", seen=1, added=1),
        pipeline.IngestReport(source="c-busy", busy=True),
    ]
    with caplog.at_level(logging.INFO, logger=scheduler.__name__):
        scheduler.run_once(lambda: reports)
    lines = [(r.levelname, r.getMessage()) for r in caplog.records]
    assert lines == [
        ("WARNING", "a-broken: failed: 401: Unauthorized"),
        (
            "INFO",
            "b-docs: incremental run, 1 items seen: 1 added, 0 re-chunked, 0 updated, "
            "0 unchanged, 0 removed, 0 skipped",
        ),
        ("INFO", "c-busy: skipped, it is already being synced"),
    ]


def test_a_whole_run_failing_is_logged_and_the_schedule_goes_on(caplog):
    calls = 0

    def run_all():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("database at db:5432 refused the connection")
        return []

    clock = FakeClock()
    with caplog.at_level(logging.INFO, logger=scheduler.__name__):
        scheduler.run_forever(
            60, run=lambda: scheduler.run_once(run_all), sleep=clock.sleep, clock=clock, runs=2
        )
    assert calls == 2
    [record] = [r for r in caplog.records if r.levelname == "ERROR"]
    assert record.error == "ConnectionError (details in the ingest logs)"


def test_the_interval_defaults_to_five_minutes_and_has_a_floor(monkeypatch):
    monkeypatch.delenv("SYNC_INTERVAL_SECONDS", raising=False)
    assert Settings().sync_interval_seconds == 300
    monkeypatch.setenv("SYNC_INTERVAL_SECONDS", "30")
    assert Settings().sync_interval_seconds == 30
    monkeypatch.setenv("SYNC_INTERVAL_SECONDS", "5")
    with pytest.raises(ValueError, match="greater than or equal to 10"):
        Settings()


def test_stopping_the_container_exits_cleanly():
    with pytest.raises(SystemExit) as stopped:
        scheduler._stop(15, None)
    assert stopped.value.code == 0


def test_the_scheduler_service_gets_the_api_s_database_settings():
    # The scheduler runs ingestion with the api's login, so it gets exactly the api's
    # `environment`: no owner credentials (card M3-07, which came after this service was
    # written), and the tickets login with its default (card M4-07).
    import yaml

    compose_file = Path(__file__).resolve().parents[2] / "docker-compose.yml"
    services = yaml.safe_load(compose_file.read_text(encoding="utf-8"))["services"]
    assert services["scheduler"].get("environment") == services["api"]["environment"]
    assert services["scheduler"]["env_file"] == services["api"]["env_file"]
