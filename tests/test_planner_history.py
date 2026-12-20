"""Append-only planner and estimator history."""

from datetime import date

from evse_controller.planner.history import PlannerHistory


DAY = date(2026, 11, 7)


def test_runs_and_samples_round_trip(tmp_path):
    history = PlannerHistory(tmp_path)

    history.record_run(
        DAY,
        {
            "ts": "2026-11-07T12:00:00",
            "slot": 24,
            "soc": 60.0,
            "actions": [{"slot": 24, "kind": "idle"}],
        },
    )
    history.record_soc_sample(
        DAY,
        {
            "ts": "2026-11-07T12:00:00",
            "estimate": 59.8,
            "variance": 1.2,
            "reported": 60,
        },
    )
    history.record_decision(
        DAY,
        {
            "ts": "2026-11-07T12:00:00",
            "slot": 24,
            "mode": "Idle — battery protection",
        },
    )

    runs = history.runs_for_day(DAY)
    samples = history.soc_samples_for_day(DAY)
    decisions = history.decisions_for_day(DAY)

    assert len(runs) == 1
    assert runs[0]["slot"] == 24
    assert runs[0]["actions"][0]["kind"] == "idle"
    assert len(samples) == 1
    assert samples[0]["estimate"] == 59.8
    assert decisions == [
        {
            "ts": "2026-11-07T12:00:00",
            "slot": 24,
            "mode": "Idle — battery protection",
        }
    ]


def test_bad_lines_are_ignored(tmp_path):
    history = PlannerHistory(tmp_path)
    history.record_run(DAY, {"slot": 1})
    path = tmp_path / f"{DAY.isoformat()}.runs.jsonl"
    with path.open("a", encoding="utf-8") as handle:
        handle.write("not json\n\n")

    runs = history.runs_for_day(DAY)

    assert runs == [{"slot": 1}]


def test_available_days_are_newest_first(tmp_path):
    history = PlannerHistory(tmp_path)
    history.record_run(DAY, {"slot": 1})
    history.record_run(date(2026, 11, 6), {"slot": 1})

    assert history.available_days() == [DAY, date(2026, 11, 6)]


def test_set_directory_redirects_the_store(tmp_path):
    history = PlannerHistory()
    history.set_directory(tmp_path)
    history.record_run(DAY, {"slot": 2})

    assert (tmp_path / f"{DAY.isoformat()}.runs.jsonl").exists()


def test_vehicle_events_round_trip(tmp_path):
    history = PlannerHistory(tmp_path)

    history.record_vehicle_event(
        DAY,
        {
            "ts": "2026-11-07T01:00:00",
            "event": "disconnect",
            "slot": 2,
            "soc": 60.0,
        },
    )
    history.record_vehicle_event(
        DAY,
        {
            "ts": "2026-11-07T02:30:00",
            "event": "reconnect",
            "slot": 5,
            "soc_before": 60.0,
            "soc": 54.0,
            "soc_delta": -6.0,
        },
    )

    events = history.vehicle_events_for_day(DAY)

    assert [event["event"] for event in events] == [
        "disconnect",
        "reconnect",
    ]
    assert events[1]["soc_delta"] == -6.0


def test_archive_compresses_through_day_before_yesterday(tmp_path):
    from datetime import date

    history = PlannerHistory(tmp_path)
    days = [
        date(2026, 12, 15),
        date(2026, 12, 16),
        date(2026, 12, 17),
        date(2026, 12, 18),
    ]
    for day in days:
        history.record_run(
            day, {"ts": f"{day.isoformat()}T12:00:00", "slot": 1}
        )

    summary = history.archive_completed(today=date(2026, 12, 18))

    archived = [
        tmp_path / "2026-12-15.runs.jsonl",
        tmp_path / "2026-12-16.runs.jsonl",
    ]
    assert summary.compressed == tuple(archived)
    assert summary.failed == ()
    assert summary.bytes_before > 0
    assert summary.bytes_after > 0
    for path in archived:
        assert not path.exists()
        assert path.with_name(path.name + ".xz").exists()
    assert (tmp_path / "2026-12-17.runs.jsonl").exists()
    assert (tmp_path / "2026-12-18.runs.jsonl").exists()
    assert history.available_days() == list(reversed(days))
    for day in days:
        assert history.runs_for_day(day) == [
            {"ts": f"{day.isoformat()}T12:00:00", "slot": 1}
        ]


def test_archived_kinds_remain_readable_and_merge_late_appends(tmp_path):
    from datetime import date

    day = date(2026, 12, 15)
    history = PlannerHistory(tmp_path)
    history.record_run(day, {"slot": 1})
    history.record_soc_sample(day, {"slot": 1, "estimate": 50.0})
    history.record_decision(day, {"slot": 1, "mode": "Idle"})
    history.record_vehicle_event(day, {"slot": 1, "event": "disconnect"})
    history.record_live_action(
        day, {"slot": 1, "kind": "charge", "current_a": 5.0}
    )

    summary = history.archive_completed(today=date(2026, 12, 18))

    assert summary.failed == ()
    assert not any(tmp_path.glob("*.jsonl"))
    history.record_run(day, {"slot": 2})

    assert history.runs_for_day(day) == [{"slot": 1}, {"slot": 2}]
    assert history.soc_samples_for_day(day) == [
        {"slot": 1, "estimate": 50.0}
    ]
    assert history.decisions_for_day(day) == [{"slot": 1, "mode": "Idle"}]
    assert history.vehicle_events_for_day(day) == [
        {"slot": 1, "event": "disconnect"}
    ]
    assert history.live_actions_for_day(day) == [
        {"slot": 1, "kind": "charge", "current_a": 5.0}
    ]
    assert history.available_days() == [day]


def test_failed_archive_keeps_plain_file_and_removes_temporary(
    tmp_path, monkeypatch
):
    from datetime import date
    import evse_controller.planner.history as history_module

    day = date(2026, 12, 15)
    history = PlannerHistory(tmp_path)
    history.record_run(day, {"slot": 1})
    plain = tmp_path / "2026-12-15.runs.jsonl"

    def fail_replace(source, target):
        raise OSError("disk full")

    monkeypatch.setattr(history_module.os, "replace", fail_replace)
    summary = history.archive_completed(today=date(2026, 12, 18))

    assert summary.compressed == ()
    assert summary.failed == (plain,)
    assert plain.exists()
    assert not (tmp_path / "2026-12-15.runs.jsonl.xz").exists()
    assert not list(tmp_path.glob("*.tmp"))
    assert history.runs_for_day(day) == [{"slot": 1}]


def test_archiver_runs_at_most_once_per_day():
    from datetime import date, datetime
    from evse_controller.planner.history import (
        ArchiveSummary,
        PlannerHistoryArchiver,
    )

    class RecordingHistory:
        def __init__(self):
            self.calls = []

        def archive_completed(self, today=None):
            self.calls.append(today)
            return ArchiveSummary()

    history = RecordingHistory()
    archiver = PlannerHistoryArchiver(history)
    now = datetime(2026, 12, 18, 10, 0)

    assert archiver.maybe_start(now) is True
    archiver._thread.join(2)
    assert history.calls == [date(2026, 12, 18)]
    assert archiver.maybe_start(now) is False
    assert archiver.maybe_start(now.replace(hour=23)) is False
    assert history.calls == [date(2026, 12, 18)]


def test_archive_tool_compresses_through_requested_date(
    tmp_path, capsys
):
    from datetime import date
    from evse_controller.tools.archive_planner_history import main

    history = PlannerHistory(tmp_path)
    for day in (
        date(2026, 12, 14),
        date(2026, 12, 15),
        date(2026, 12, 16),
    ):
        history.record_run(day, {"slot": 1})

    code = main(
        ["--directory", str(tmp_path), "--through", "2026-12-15"]
    )

    assert code == 0
    assert (tmp_path / "2026-12-14.runs.jsonl.xz").exists()
    assert (tmp_path / "2026-12-15.runs.jsonl.xz").exists()
    assert (tmp_path / "2026-12-16.runs.jsonl").exists()
    assert "2 compressed" in capsys.readouterr().out


def test_live_actions_round_trip(tmp_path):
    history = PlannerHistory(tmp_path)

    history.record_live_action(
        DAY,
        {
            "ts": "2026-11-07T12:00:00",
            "day": DAY.isoformat(),
            "slot": 24,
            "kind": "follow_bidirectional_conservative",
            "current_a": -2.0,
            "soc": 71.8,
        },
    )

    actions = history.live_actions_for_day(DAY)

    assert actions == [
        {
            "ts": "2026-11-07T12:00:00",
            "day": DAY.isoformat(),
            "slot": 24,
            "kind": "follow_bidirectional_conservative",
            "current_a": -2.0,
            "soc": 71.8,
        }
    ]
    assert (tmp_path / f"{DAY.isoformat()}.live.jsonl").exists()
