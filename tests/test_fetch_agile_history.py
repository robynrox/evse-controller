"""Tests for the historical Octopus Agile rate cache tool."""

from datetime import date, datetime, timezone
import json
from pathlib import Path

import pytest

from evse_controller.tools import fetch_agile_history as tool


class FakeClient:
    page_size = 2

    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def fetch_page(
        self,
        product_code,
        region,
        page,
        *,
        start=None,
        end=None,
    ):
        self.calls.append((product_code, region, page, start, end))
        if page <= len(self.pages):
            return {"results": list(self.pages[page - 1]), "next": None}
        return {"results": [], "next": None}


def _row(day, slot, rate):
    start = datetime(
        day.year,
        day.month,
        day.day,
        0,
        0,
        tzinfo=timezone.utc,
    )
    # Simple UTC slots; winter dates keep UK local date the same.
    start = start.replace(hour=(slot // 2), minute=30 * (slot % 2))
    end = start.replace()
    from datetime import timedelta

    end = start + timedelta(minutes=30)
    return {
        "valid_from": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "valid_to": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "value_inc_vat": rate,
    }


def test_region_and_series_parsing():
    assert tool.parse_regions("all") == tool.REGION_CODES
    assert tool.parse_regions("k,a,K") == ("K", "A")
    assert tool.parse_series("both") == ("import", "export")
    with pytest.raises(ValueError):
        tool.parse_regions("Z")
    with pytest.raises(ValueError):
        tool.parse_series("nonsense")


def test_page_url_contains_product_region_paging_and_bounds():
    client = tool.AgileHistoryClient(page_size=100)
    url = client.page_url(
        "AGILE-24-10-01",
        "K",
        page=3,
        start=date(2026, 11, 1),
        end=date(2026, 11, 30),
    )

    assert "AGILE-24-10-01" in url
    assert "E-1R-AGILE-24-10-01-K" in url
    assert "page=3" in url
    assert "page_size=100" in url
    assert "period__started_at__gte=2026-11-01T00%3A00%3A00Z" in url
    assert "period__started_at__lt=2026-12-01T00%3A00%3A00Z" in url


def test_fetch_series_caches_local_rates_and_merges_incrementally(tmp_path):
    day1 = date(2026, 12, 29)
    day2 = date(2026, 12, 30)
    day3 = date(2026, 12, 31)
    client = FakeClient(
        [
            [_row(day2, 0, 4.5), _row(day2, 1, 5.5)],
            [_row(day1, 0, 3.5)],
        ]
    )

    result = tool.fetch_series(
        output_dir=tmp_path,
        series="import",
        region="K",
        product_code="AGILE-24-10-01",
        client=client,
        delay=0,
        quiet=True,
    )

    assert result["pages"] == 2
    assert result["records"] == 3
    assert result["days_updated"] == 2
    assert client.calls == [
        ("AGILE-24-10-01", "K", 1, None, None),
        ("AGILE-24-10-01", "K", 2, None, None),
    ]
    day2_path = tool.day_path(tmp_path, "import", "K", day2)
    day2_payload = json.loads(day2_path.read_text())
    assert day2_payload["series"] == "import"
    assert day2_payload["region"] == "K"
    assert day2_payload["product_code"] == "AGILE-24-10-01"
    assert [row["rate"] for row in day2_payload["rates"]] == [4.5, 5.5]

    # The cache is contiguous through day2, so a later run stops as soon as
    # it reaches day2 instead of walking older pages again.
    client2 = FakeClient(
        [
            [_row(day3, 0, 6.5), _row(day2, 0, 4.25)],
            [_row(day1, 0, 1.0)],
        ]
    )
    result2 = tool.fetch_series(
        output_dir=tmp_path,
        series="import",
        region="K",
        product_code="AGILE-24-10-01",
        client=client2,
        delay=0,
        quiet=True,
    )

    assert result2["pages"] == 1
    assert len(client2.calls) == 1
    day2_after = json.loads(day2_path.read_text())
    assert [row["rate"] for row in day2_after["rates"]] == [4.25, 5.5]
    day3_payload = json.loads(
        tool.day_path(tmp_path, "import", "K", day3).read_text()
    )
    assert day3_payload["rates"][0]["rate"] == 6.5


def test_manifest_reports_region_coverage(tmp_path):
    day1 = date(2026, 12, 29)
    day2 = date(2026, 12, 30)
    client = FakeClient([[_row(day2, 0, 5.0), _row(day1, 1, 4.0)]])

    tool.fetch_series(
        output_dir=tmp_path,
        series="export",
        region="A",
        product_code="AGILE-OUTGOING-19-05-13",
        client=client,
        delay=0,
        quiet=True,
    )
    manifest = tool.build_manifest(tmp_path)
    coverage = manifest["series"]["export"]["regions"]["A"]

    assert coverage["days"] == 2
    assert coverage["earliest"] == "2026-12-29"
    assert coverage["latest"] == "2026-12-30"
    assert coverage["contiguous"] is True


def test_main_resumes_an_interrupted_backfill(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    day1 = date(2026, 12, 29)
    day2 = date(2026, 12, 30)
    day3 = date(2026, 12, 31)
    # Simulate a previous run killed after writing only the newest two days
    # and before it wrote a completion manifest.
    tool.write_day(
        tool.day_path(cache, "export", "K", day3),
        {
            "version": 1,
            "series": "export",
            "region": "K",
            "product_code": "P",
            "date": day3.isoformat(),
            "rates": [],
        },
    )
    tool.write_day(
        tool.day_path(cache, "export", "K", day2),
        {
            "version": 1,
            "series": "export",
            "region": "K",
            "product_code": "P",
            "date": day2.isoformat(),
            "rates": [],
        },
    )
    client = FakeClient(
        [
            [_row(day3, 0, 5.0), _row(day2, 0, 4.0)],
            [_row(day1, 0, 3.0)],
        ]
    )
    monkeypatch.setattr(tool, "AgileHistoryClient", lambda **kwargs: client)

    code = tool.main(
        [
            "--series",
            "export",
            "--regions",
            "K",
            "--output-dir",
            str(cache),
            "--delay",
            "0",
            "--quiet",
        ]
    )

    assert code == 0
    assert len(client.calls) == 2
    assert tool.day_path(cache, "export", "K", day1).exists()
    manifest = tool.read_manifest(cache)
    coverage = manifest["series"]["export"]["regions"]["K"]
    assert coverage["full_history"] is True


def test_main_fetches_requested_series_and_regions(tmp_path, monkeypatch):
    day = date(2026, 12, 30)
    pages = [[_row(day, 0, 5.0)]]

    def fake_client_factory(**kwargs):
        return FakeClient(pages)

    monkeypatch.setattr(
        tool, "AgileHistoryClient", fake_client_factory
    )

    code = tool.main(
        [
            "--series",
            "export",
            "--regions",
            "K",
            "--start",
            "2026-12-30",
            "--end",
            "2026-12-30",
            "--output-dir",
            str(tmp_path / "cache"),
            "--delay",
            "0",
            "--quiet",
        ]
    )

    assert code == 0
    assert (tmp_path / "cache" / "manifest.json").exists()
    assert tool.day_path(
        tmp_path / "cache", "export", "K", day
    ).exists()
    assert not (tmp_path / "cache" / "import").exists()
