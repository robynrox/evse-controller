"""Vehicle profile timeline, capacity scaling and guarded change workflow."""

from datetime import datetime

import pytest

from evse_controller.vehicle_profiles import (
    PROVISIONAL_EFFECTIVE_FRACTION,
    SOH_EFFECTIVE_CAPACITY_FRACTION,
    VehicleProfileStore,
    model_for_profile,
    normalize_nominal_capacity,
    provisional_effective_capacity,
    soh_effective_capacity,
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
        (30.0, 24.0),
        (39.0, 31.2),
        (40.0, 31.2),
        (59.0, 47.2),
        (62.0, 47.2),
        (50.0, 40.0),
    ],
)
def test_provisional_effective_capacity_is_80_percent_of_reference(
    entered, effective
):
    assert PROVISIONAL_EFFECTIVE_FRACTION == pytest.approx(0.80)
    assert provisional_effective_capacity(entered) == pytest.approx(effective)


@pytest.mark.parametrize(
    "entered, soh, effective",
    [
        (30.0, 90.56, 24.032),
        (39.0, 90.56, 31.242),
        (62.0, 90.56, 47.264),
        (62.0, 92.53, 48.292),
    ],
)
def test_soh_effective_capacity_scales_the_normalised_class(
    entered, soh, effective
):
    assert SOH_EFFECTIVE_CAPACITY_FRACTION == pytest.approx(0.8846)
    assert soh_effective_capacity(entered, soh) == pytest.approx(
        effective, abs=0.002
    )


def test_invalid_soh_is_rejected(tmp_path):
    store = VehicleProfileStore(tmp_path / "vehicles.json")
    with pytest.raises(ValueError, match="SOH"):
        store.request_change(
            label="Bad SOH", nominal_capacity_kwh=62, soh_percent=101
        )
    with pytest.raises(ValueError, match="SOH"):
        store.request_change(
            label="Bad SOH", nominal_capacity_kwh=62, soh_percent=0
        )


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
    assert store.first_vehicle_configured() is False


def test_configure_first_vehicle_updates_the_legacy_profile_in_place(tmp_path):
    store = VehicleProfileStore(tmp_path / "vehicles.json")

    profile = store.configure_first_vehicle(
        label="Delivery Leaf",
        nominal_capacity_kwh=62,
        soh_percent=90.56,
        notes="delivery check",
        configured_at=datetime(2026, 12, 24, 16, 0),
    )

    assert profile["id"] == "legacy"
    assert profile["label"] == "Delivery Leaf"
    assert profile["nominal_capacity_kwh"] == pytest.approx(62.0)
    assert profile["normalized_capacity_kwh"] == pytest.approx(59.0)
    assert profile["effective_soc_capacity_kwh"] == pytest.approx(
        47.264, abs=0.002
    )
    assert profile["soh_percent"] == pytest.approx(90.56)
    assert profile["calibration_status"] == "provisional"
    assert profile["notes"] == "delivery check"
    assert profile["configured_at"] == "2026-12-24T16:00:00"
    assert model_for_profile(profile).capacity_kwh == pytest.approx(
        47.264, abs=0.002
    )
    assert store.first_vehicle_configured() is True
    assert [item["id"] for item in store.profiles()] == ["legacy"]

    with pytest.raises(ValueError, match="already configured"):
        store.configure_first_vehicle(label="Again", nominal_capacity_kwh=40)


def test_configure_first_vehicle_without_soh_uses_the_80_percent_prior(
    tmp_path,
):
    store = VehicleProfileStore(tmp_path / "vehicles.json")

    profile = store.configure_first_vehicle(
        label="", nominal_capacity_kwh=40, notes=""
    )

    assert profile["label"] == "Vehicle 1"
    assert profile["normalized_capacity_kwh"] == pytest.approx(39.0)
    assert profile["effective_soc_capacity_kwh"] == pytest.approx(31.2)
    assert profile["soh_percent"] is None
    assert store.first_vehicle_configured() is True


def test_configure_first_vehicle_rejects_bad_answers(tmp_path):
    store = VehicleProfileStore(tmp_path / "vehicles.json")

    with pytest.raises(ValueError, match="positive"):
        store.configure_first_vehicle(nominal_capacity_kwh=0)
    with pytest.raises(ValueError, match="SOH"):
        store.configure_first_vehicle(
            nominal_capacity_kwh=59, soh_percent=101
        )
    with pytest.raises(ValueError, match="label"):
        store.configure_first_vehicle(
            label="x" * 81, nominal_capacity_kwh=59
        )
    with pytest.raises(ValueError, match="notes"):
        store.configure_first_vehicle(
            nominal_capacity_kwh=59, notes="x" * 501
        )
    assert store.first_vehicle_configured() is False


def test_existing_named_or_calibrated_profile_counts_as_configured(tmp_path):
    named = VehicleProfileStore(tmp_path / "named.json")
    named.request_change(label="Replacement", nominal_capacity_kwh=40)
    named.complete_pending_change()
    assert named.first_vehicle_configured() is True

    calibrated = VehicleProfileStore(tmp_path / "calibrated.json")
    calibrated.update_current_capacity(soh_percent=90.56)
    assert calibrated.first_vehicle_configured() is True


def test_change_request_is_guarded_and_persisted(tmp_path):
    path = tmp_path / "vehicles.json"
    store = VehicleProfileStore(path)
    requested = datetime(2026, 12, 23, 10, 0)

    pending = store.request_change(
        label="Replacement Leaf",
        nominal_capacity_kwh=62,
        notes="same physical pack size",
        soh_percent=90.56,
        requested_at=requested,
    )

    assert pending["label"] == "Replacement Leaf"
    assert pending["nominal_capacity_kwh"] == pytest.approx(62.0)
    assert pending["normalized_capacity_kwh"] == pytest.approx(59.0)
    assert pending["soh_percent"] == pytest.approx(90.56)
    assert pending["effective_soc_capacity_kwh"] == pytest.approx(
        47.264, abs=0.002
    )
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
    assert profile["effective_soc_capacity_kwh"] == pytest.approx(31.2)
    assert profile["soh_percent"] is None
    assert profile["calibration_status"] == "provisional"
    assert profile["started_at"] == "2026-12-23T11:00:00"
    assert profile["notes"] == "downsize"
    assert model_for_profile(profile).capacity_kwh == pytest.approx(31.2)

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


def test_update_current_capacity_from_soh_preserves_ledger(tmp_path):
    store = VehicleProfileStore(tmp_path / "vehicles.json")
    store.request_change(
        label="Replacement Leaf",
        nominal_capacity_kwh=62,
        notes="at delivery",
        soh_percent=None,
        requested_at=datetime(2026, 12, 23, 10, 0),
    )
    profile = store.complete_pending_change(
        applied_at=datetime(2026, 12, 23, 11, 0),
        archived_ledger={"ledger": {"dc_kwh": 1.0}},
    )
    assert profile["effective_soc_capacity_kwh"] == pytest.approx(47.2)

    updated = store.update_current_capacity(
        soh_percent=90.56,
        updated_at=datetime(2026, 12, 24, 12, 0),
    )

    assert updated["soh_percent"] == pytest.approx(90.56)
    assert updated["effective_soc_capacity_kwh"] == pytest.approx(
        47.264, abs=0.002
    )
    assert updated["capacity_updated_at"] == "2026-12-24T12:00:00"
    assert model_for_profile(updated).capacity_kwh == pytest.approx(
        47.264, abs=0.002
    )
    assert updated.get("archived_ledger") is None
    assert store.profiles()[0]["archived_ledger"] == {
        "ledger": {"dc_kwh": 1.0}
    }


def test_unreadable_profile_file_falls_back_to_legacy(tmp_path):
    path = tmp_path / "vehicles.json"
    path.write_text("not json")
    store = VehicleProfileStore(path)

    assert store.current_profile()["id"] == "legacy"
