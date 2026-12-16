"""The shared Agile Outgoing fetch used by the tariff and the report."""

import json
import logging
import os
import time as time_module
from datetime import date

import pytest

from evse_controller.tariffs.octopus import agile_rates


def _response(results: list) -> object:
    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"results": results}).encode()

    return FakeResponse()


@pytest.fixture
def london_tz():
    """Run a test with the UK local zone, including its DST rules."""
    previous = os.environ.get("TZ")
    os.environ["TZ"] = "Europe/London"
    time_module.tzset()
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous
        time_module.tzset()


def test_request_window_covers_the_whole_local_day(monkeypatch):
    """A UTC request for one local day drops the first hour in BST."""
    seen = {}

    def fake_urlopen(request, timeout=10):
        seen["url"] = request.full_url
        return _response([])

    monkeypatch.setattr(agile_rates.urllib.request, "urlopen", fake_urlopen)

    agile_rates.fetch_day_rates("K", date(2026, 6, 1))

    assert "period__started_at__gte=2026-05-31T00:00:00Z" in seen["url"]
    assert "period__started_at__lt=2026-06-03T00:00:00Z" in seen["url"]


def test_rates_include_the_first_local_hour_on_a_bst_day(
    london_tz, monkeypatch
):
    results = [
        {
            "valid_from": "2026-05-31T23:00:00Z",
            "valid_to": "2026-05-31T23:30:00Z",
            "value_inc_vat": 5.0,
        },
        {
            "valid_from": "2026-05-31T23:30:00Z",
            "valid_to": "2026-06-01T00:00:00Z",
            "value_inc_vat": 6.0,
        },
        {
            "valid_from": "2026-06-01T00:00:00Z",
            "valid_to": "2026-06-01T00:30:00Z",
            "value_inc_vat": 7.0,
        },
        {
            # 00:00 on 2 June locally, so it belongs to the next day.
            "valid_from": "2026-06-01T23:00:00Z",
            "valid_to": "2026-06-01T23:30:00Z",
            "value_inc_vat": 9.0,
        },
    ]
    monkeypatch.setattr(
        agile_rates.urllib.request,
        "urlopen",
        lambda request, timeout=10: _response(results),
    )

    rates = agile_rates.fetch_day_rates("K", date(2026, 6, 1))

    starts = [(rate["start"].hour, rate["start"].minute) for rate in rates]
    assert starts == [(0, 0), (0, 30), (1, 0)]
    assert all(rate["start"].date() == date(2026, 6, 1) for rate in rates)


def test_fetch_rates_can_return_today_and_tomorrow(
    london_tz, monkeypatch
):
    results = [
        {
            "valid_from": "2026-06-01T10:00:00Z",
            "valid_to": "2026-06-01T10:30:00Z",
            "value_inc_vat": 5.0,
        },
        {
            "valid_from": "2026-06-02T10:00:00Z",
            "valid_to": "2026-06-02T10:30:00Z",
            "value_inc_vat": 6.0,
        },
    ]
    monkeypatch.setattr(
        agile_rates.urllib.request,
        "urlopen",
        lambda request, timeout=10: _response(results),
    )

    rates = agile_rates.fetch_rates(
        "K", [date(2026, 6, 1), date(2026, 6, 2)]
    )

    assert {rate["start"].date() for rate in rates} == {
        date(2026, 6, 1),
        date(2026, 6, 2),
    }


def test_failed_fetch_is_unknown_rather_than_free(monkeypatch):
    def failing_urlopen(request, timeout=10):
        raise OSError("offline")

    monkeypatch.setattr(
        agile_rates.urllib.request, "urlopen", failing_urlopen
    )

    assert agile_rates.fetch_day_rates("K", date(2026, 6, 1)) == []


def test_import_fetch_uses_the_agile_import_product(monkeypatch):
    seen = {}

    def fake_urlopen(request, timeout=10):
        seen["url"] = request.full_url
        return _response([])

    monkeypatch.setattr(agile_rates.urllib.request, "urlopen", fake_urlopen)

    agile_rates.fetch_import_rates("K", [date(2026, 6, 1)])

    assert "AGILE-24-10-01" in seen["url"]
    assert "E-1R-AGILE-24-10-01-K" in seen["url"]



def test_unpublished_day_is_debug_not_warning(monkeypatch, caplog):
    """Tomorrow's zero slots before publication is normal, not a warning."""
    def fake_urlopen(request, timeout=10):
        return _response([])

    monkeypatch.setattr(agile_rates.urllib.request, "urlopen", fake_urlopen)

    with caplog.at_level(logging.WARNING, logger="evse_controller"):
        rates = agile_rates.fetch_rates(
            "K", [date(2026, 6, 1), date(2026, 6, 2)]
        )

    assert rates == []
    assert not any(
        "AGILE_RATES" in record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING
    )


def test_partial_day_still_warns(monkeypatch, caplog):
    """A genuinely incomplete published day should still be surfaced."""
    results = [
        {
            "valid_from": "2026-06-01T10:00:00Z",
            "valid_to": "2026-06-01T10:30:00Z",
            "value_inc_vat": 5.0,
        }
    ]
    monkeypatch.setattr(
        agile_rates.urllib.request,
        "urlopen",
        lambda request, timeout=10: _response(results),
    )

    with caplog.at_level(logging.WARNING, logger="evse_controller"):
        agile_rates.fetch_rates("K", [date(2026, 6, 1)])

    assert any(
        "Expected 46 or 48 slots" in record.getMessage()
        for record in caplog.records
    )
