"""Tests for fixed-lead solar forecast model comparison."""

import csv
from datetime import date, timedelta
import gzip
import json
from zoneinfo import ZoneInfo

import pytest

from evse_controller.tools.compare_solar_forecast_models import (
    FIELDS,
    PREVIOUS_RUNS_URL,
    PreviousRunsClient,
    parse_candidates,
    parse_leads,
    run_comparison,
)


DAYS = (
    date(2026, 1, 15),
    date(2026, 1, 16),
    date(2026, 2, 15),
    date(2026, 2, 16),
)


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params, timeout))
        return FakeResponse(self.payload)


def _write_inputs(tmp_path):
    influx = tmp_path / "influx.csv.gz"
    weather = tmp_path / "weather.csv"
    with gzip.open(influx, "wt", encoding="utf-8") as handle:
        handle.write("timestamp,series,value\n")
        for day in DAYS:
            for hour in (11, 12):
                handle.write(
                    f"{day.isoformat()}T{hour:02d}:00:00+00:00,"
                    "solar,-500\n"
                )
    lines = [
        "timestamp,series,value",
    ]
    for day in DAYS:
        for hour in (11, 12):
            stamp = f"{day.isoformat()}T{hour:02d}:00:00"
            lines.extend(
                [
                    f"{stamp},temperature_c,12.0",
                    f"{stamp},tilted_irradiance_wm2,500.0",
                    f"{stamp},dni_wm2,600.0",
                    f"{stamp},ghi_wm2,450.0",
                    f"{stamp},dhi_wm2,100.0",
                ]
            )
    weather.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return influx, weather


class FakePreviousRunsClient:
    def __init__(self, *, values=None, fail=False):
        self.values = values or {
            "model_a": 500.0,
            "model_b": 400.0,
        }
        self.fail = fail
        self.calls = []

    def fetch_range(
        self,
        start,
        end,
        *,
        model,
        leads,
        latitude=None,
        longitude=None,
        panel_azimuth=None,
        panel_tilt=None,
    ):
        if self.fail:
            raise AssertionError("cache should have prevented a fetch")
        self.calls.append(
            (start, end, model, tuple(leads))
        )
        times = []
        cursor = start
        while cursor <= end:
            for hour in (11, 12):
                times.append(f"{cursor.isoformat()}T{hour:02d}:00")
            cursor += timedelta(days=1)
        base = float(self.values[model])
        field_values = {
            "global_tilted_irradiance": base,
            "direct_normal_irradiance": base * 1.2,
            "shortwave_radiation": base * 0.9,
            "diffuse_radiation": base * 0.2,
        }
        hourly = {"time": times}
        for lead in leads:
            for variable in FIELDS.values():
                hourly[f"{variable}_previous_day{lead}"] = [
                    field_values[variable] for _ in times
                ]
        return hourly


def test_parse_leads_and_candidates():
    assert parse_leads("day2, previous_day1, 2") == (1, 2)
    assert parse_candidates(
        ["model_a", "model_a+model_b", "model_c,model_d", "model_a"]
    ) == (
        ("model_a",),
        ("model_a", "model_b"),
        ("model_c", "model_d"),
    )
    with pytest.raises(ValueError):
        parse_leads("0")
    with pytest.raises(ValueError):
        parse_candidates([])


def test_previous_runs_client_requests_expected_variables():
    when = "2026-01-15T11:00"
    hourly = {"time": [when]}
    for lead in (1, 2):
        for variable in FIELDS.values():
            hourly[f"{variable}_previous_day{lead}"] = [12.0]
    session = FakeSession({"hourly": hourly})
    client = PreviousRunsClient(session=session)

    result = client.fetch_range(
        date(2026, 1, 15),
        date(2026, 1, 15),
        model="model_a",
        leads=(1, 2),
        latitude=51.5,
        longitude=-3.2,
        panel_azimuth=180.0,
        panel_tilt=35.0,
    )

    url, params, _ = session.calls[0]
    assert url == PREVIOUS_RUNS_URL
    assert params["models"] == "model_a"
    assert params["latitude"] == pytest.approx(51.5)
    assert params["longitude"] == pytest.approx(-3.2)
    assert params["tilt"] == pytest.approx(35.0)
    assert params["azimuth"] == pytest.approx(0.0)
    assert "global_tilted_irradiance_previous_day2" in params["hourly"]
    assert "diffuse_radiation_previous_day1" in params["hourly"]
    assert result["time"] == [when]


def test_compare_models_end_to_end_and_reuse_cache(
    tmp_path, monkeypatch
):
    influx, weather = _write_inputs(tmp_path)
    output = tmp_path / "comparison"
    cache_dir = tmp_path / "cache"
    client = FakePreviousRunsClient()

    summary = run_comparison(
        influx,
        weather,
        output,
        local_zone=ZoneInfo("Europe/London"),
        candidates=(
            ("model_a",),
            ("model_b",),
            ("model_a", "model_b"),
        ),
        leads=(1, 2),
        cache_dir=cache_dir,
        latitude=51.5,
        longitude=-3.2,
        panel_azimuth=180.0,
        panel_tilt=35.0,
        kwp=4.7,
        inverter_limit_kw=3.6,
        min_samples=1,
        min_gti=100.0,
        pr_min_gti=300.0,
        client=client,
        quiet=True,
    )

    assert len(client.calls) == 4
    assert summary["results"]["model_a"]["day1"]["gti"]["all"][
        "mae_wm2"
    ] == pytest.approx(0.0)
    assert summary["results"]["model_b"]["day1"]["gti"]["all"][
        "mae_wm2"
    ] == pytest.approx(100.0)
    assert summary["results"]["model_a+model_b"]["day1"]["gti"][
        "all"
    ]["mae_wm2"] == pytest.approx(50.0)
    assert summary["results"]["model_a"]["day2"]["solar"]["all"][
        "mae_kw"
    ] == pytest.approx(0.0, abs=0.002)
    assert summary["results"]["model_a"]["day1"]["samples"] == 8
    summary_file = json.loads((output / "summary.json").read_text())
    assert summary_file["settings"]["candidates"] == [
        "model_a",
        "model_b",
        "model_a+model_b",
    ]
    with (output / "evaluation.csv").open() as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 3 * 2 * 8
    assert {row["lead"] for row in rows} == {"day1", "day2"}
    assert {row["candidate"] for row in rows} == {
        "model_a",
        "model_b",
        "model_a+model_b",
    }

    # Second run uses the cached monthly chunks and does not fetch again.
    cached = run_comparison(
        influx,
        weather,
        output,
        local_zone=ZoneInfo("Europe/London"),
        candidates=(("model_a",), ("model_a", "model_b")),
        leads=(1, 2),
        cache_dir=cache_dir,
        latitude=51.5,
        longitude=-3.2,
        panel_azimuth=180.0,
        panel_tilt=35.0,
        kwp=4.7,
        inverter_limit_kw=3.6,
        min_samples=1,
        min_gti=100.0,
        pr_min_gti=300.0,
        client=FakePreviousRunsClient(fail=True),
        quiet=True,
    )
    assert cached["results"]["model_a"]["day1"]["gti"]["all"][
        "mae_wm2"
    ] == pytest.approx(0.0)
