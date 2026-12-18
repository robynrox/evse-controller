"""Vehicle profile timeline, capacity scaling and guarded change workflow."""

from datetime import datetime

import pytest

from evse_controller.vehicle_profiles import (
    PROVISIONAL_EFFECTIVE_FRACTION,
    VehicleProfileStore,
    model_for_profile,
    normalize_nominal_capacity,
    provisional_effective_capacity,
)


@pytest.mark.parametrize(
    "entered, expected",
    [
        (30.0, 30.0),
        (39.0, 39.0),
        (40.0, 39.0),
        (59.0, 59.0),
        (60.0, 59.0),
        (62.0, 59.0),
        (45.0, 45.0),
        (75.5, 75.5),
    ],
)
def test_nominal_capacity_mapping_and_custom_sizes(entered, expected):
    assert normalize_nominal_capacity(entered) == pytest.approx(expected)


@pytest.mark.parametrize(
    "entered, effective",
    [
        (30.0, 22.5),
        (39.0, 29.25),
        (40.0, 29.25),
        (59.0, 44.25),
        (62.0, 44.25),
        (50.0, 37.5),
    ],
)
def test_provisional_effective_capacity_is_75_percent_of_reference(
    entered, effective
):
    assert PROVISIONAL_EFFECTIVE_FRACTION == pytest.approx(0.75)
    assert provisional_effective_capacity(entered) == pytest.approx(effective)


def test_legacy_profile_is_created_with_existing_measurement(tmp_path):
    store = VehicleProfileStore(tmp_path / "vehicles.json")

    profile = store.current_profile()

    assert profile["id"] == "legacy"
    assert profile["label"] == "Vehicle 1"
    assert profile["nominal_capacity_kwh"] == pytest.approx(59.0)
    assert profile["normalized_capacity_kwh"] == pytest.approx(59.0)
    assert profile["effective_soc_capacity_kwh"] == pytest.approx(48.292)
    assert profile["calibration_status"] == "measured"
    assert model_for_profile(profile).capacity_kwh == pytest.approx(48.292)
    assert store.pending_change() is None


def test_change_request_is_guarded_and_persisted(tmp_path):
    path = tmp_path / "vehicles.json"
    store = VehicleProfileStore(path)
    requested = datetime(2026, 12, 23, 10, 0)

    pending = store.request_change(
        label="Replacement Leaf",
        nominal_capacity_kwh=62,
        notes="same physical pack size",
        requested_at=requested,
    )

    assert pending["label"] == "Replacement Leaf"
    assert pending["nominal_capacity_kwh"] == pytest.approx(62.0)
    assert pending["normalized_capacity_kwh"] == pytest.approx(59.0)
    assert pending["effective_soc_capacity_kwh"] == pytest.approx(44.25)
    assert pending["calibration_status"] == "provisional"
    assert store.current_profile()["id"] == "legacy"
    assert VehicleProfileStore(path).pending_change()["id"] == pending["id"]

    with pytest.raises(ValueError, match="already pending"):
        store.request_change(label="Another", nominal_capacity_kwh=40)

    with pytest.raises(ValueError, match="label"):
        VehicleProfileStore(tmp_path / "other.json").request_change(
            label=" ", nominal_capacity_kwh=40
        )


def test_completing_change_archives_old_profile_and_ledger(tmp_path):
    store = VehicleProfileStore(tmp_path / "vehicles.json")
    store.request_change(
        label="40 kWh Leaf",
        nominal_capacity_kwh=40,
        notes="downsize",
        requested_at=datetime(2026, 12, 20, 9, 0),
    )
    archived = {
        "ledger": {"dc_kwh": 12.3, "cost_gbp": 1.4, "seeded": True},
        "savings": {"saved_today_gbp": 0.2},
    }

    profile = store.complete_pending_change(
        applied_at=datetime(2026, 12, 23, 11, 0),
        archived_ledger=archived,
    )

    assert profile is not None
    assert profile["id"] != "legacy"
    assert profile["nominal_capacity_kwh"] == pytest.approx(40.0)
    assert profile["normalized_capacity_kwh"] == pytest.approx(39.0)
    assert profile["effective_soc_capacity_kwh"] == pytest.approx(29.25)
    assert profile["calibration_status"] == "provisional"
    assert profile["started_at"] == "2026-12-23T11:00:00"
    assert profile["notes"] == "downsize"
    assert model_for_profile(profile).capacity_kwh == pytest.approx(29.25)

    profiles = store.profiles()
    assert [item["id"] for item in profiles] == ["legacy", profile["id"]]
    assert profiles[0]["ended_at"] == "2026-12-23T11:00:00"
    assert profiles[0]["archived_ledger"] == archived
    assert store.current_profile()["id"] == profile["id"]
    assert store.pending_change() is None
    assert store.complete_pending_change() is None


def test_cancel_pending_change_leaves_current_vehicle(tmp_path):
    store = VehicleProfileStore(tmp_path / "vehicles.json")
    store.request_change(label="Maybe", nominal_capacity_kwh=30)

    assert store.cancel_pending_change() is True
    assert store.pending_change() is None
    assert store.current_profile()["id"] == "legacy"
    assert store.cancel_pending_change() is False


def test_unreadable_profile_file_falls_back_to_legacy(tmp_path):
    path = tmp_path / "vehicles.json"
    path.write_text("not json")
    store = VehicleProfileStore(path)

    assert store.current_profile()["id"] == "legacy"
