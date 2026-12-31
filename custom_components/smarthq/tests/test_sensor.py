"""Tests for SmartHQ sensor discovery."""

import asyncio
from unittest.mock import MagicMock

import pytest
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import UnitOfMass, UnitOfTemperature

from custom_components.smarthq.const import DOMAIN, OPTION_SHOW_ALT_TEMPS
from custom_components.smarthq.sensor import SmartHQTempSensor, _build_standard_sensors, async_setup_entry
from custom_components.smarthq.service_registry import CYCLETIMER_SERVICE, SOURDOUGHSTARTER_SERVICE, TEMPERATURE_SERVICE


def _discover_temperature_entities(
    device_is_fahrenheit: bool, show_alt_temps: bool, services=None,
) -> tuple[list, MagicMock, MagicMock]:
    device_id = "test-device"
    service_id = "indoor-ambient"
    entry_id = "test-entry"
    hass = MagicMock()
    hass.data = {
        DOMAIN: {
            entry_id: {
                "temp_unit_cache": {device_id: device_is_fahrenheit},
                "coordinator": MagicMock(
                    data={
                        device_id: {
                            "info": {"nickname": "Test HVAC"},
                            "item": {
                                "services": [
                                    {
                                        "serviceId": service_id,
                                        "serviceType": TEMPERATURE_SERVICE,
                                        "domainType": "cloud.smarthq.domain.indoor.ambient",
                                        "serviceDeviceType": "cloud.smarthq.device.appliance",
                                        "state": {
                                            "fahrenheit": 73,
                                            "celsiusConverted": 22.7777777778,
                                        },
                                    }
                                ]
                            },
                        }
                    }
                ),
                "store": {
                    device_id: {
                        "snapshot": {
                            "services": {
                                service_id: {
                                    "serviceType": TEMPERATURE_SERVICE,
                                    "domainType": "cloud.smarthq.domain.indoor.ambient",
                                    "serviceDeviceType": "cloud.smarthq.device.appliance",
                                    "fahrenheit": 73,
                                    "celsiusConverted": 22.7777777778,
                                }
                            }
                        }
                    }
                },
            }
        }
    }
    entry = MagicMock()
    entry.entry_id = entry_id
    entry.options = {OPTION_SHOW_ALT_TEMPS: show_alt_temps}
    if services is not None:
        bucket = hass.data[DOMAIN][entry_id]
        bucket["coordinator"].data[device_id]["item"]["services"] = services
        bucket["store"][device_id]["snapshot"]["services"] = {
            service["serviceId"]: {**service, **service["state"]}
            for service in services
        }
    added_entities = []

    def add_entities(entities, **kwargs):
        added_entities.extend(entities)

    asyncio.run(async_setup_entry(hass, entry, add_entities))
    return added_entities, hass, entry


@pytest.mark.parametrize("device_is_fahrenheit", [False, True])
def test_temperature_service_creates_one_entity_for_both_unit_keys(device_is_fahrenheit) -> None:
    """The unit-following entity replaces dynamic entities for the same unit."""
    added_entities, _, _ = _discover_temperature_entities(device_is_fahrenheit, False)

    assert len(added_entities) == 1
    assert isinstance(added_entities[0], SmartHQTempSensor)


@pytest.mark.parametrize("device_is_fahrenheit", [False, True])
def test_alternate_temperature_entity_is_kept_and_labeled_by_unit(device_is_fahrenheit) -> None:
    added_entities, _, _ = _discover_temperature_entities(device_is_fahrenheit, True)

    assert len(added_entities) == 2
    assert all(isinstance(entity, SmartHQTempSensor) for entity in added_entities)
    assert {entity.entity_description.name for entity in added_entities} == {
        "Indoor Ambient Temperature (°F)",
        "Indoor Ambient Temperature (°C)",
    }
    assert {entity.native_unit_of_measurement for entity in added_entities} == {
        UnitOfTemperature.CELSIUS, UnitOfTemperature.FAHRENHEIT,
    }
    assert {entity.native_value for entity in added_entities} == {22.8, 73}


@pytest.mark.parametrize("device_is_fahrenheit", [False, True])
@pytest.mark.parametrize("show_alt", [False, True])
def test_all_hvac_temperature_services_are_discovered(device_is_fahrenheit, show_alt):
    services = [
        {
            "serviceId": service_id,
            "serviceType": TEMPERATURE_SERVICE,
            "domainType": domain,
            "serviceDeviceType": component,
            "state": {"fahrenheit": value, "celsiusConverted": (value - 32) * 5 / 9},
        }
        for service_id, domain, component, value in (
            ("indoor", "cloud.smarthq.domain.indoor.ambient", "cloud.smarthq.device.appliance", 73),
            ("outdoor", "cloud.smarthq.domain.outdoor.ambient", "cloud.smarthq.device.appliance", 58),
            ("target", "cloud.smarthq.domain.indoor", "cloud.smarthq.device.outlet", 72),
        )
    ]
    entities, _, _ = _discover_temperature_entities(device_is_fahrenheit, show_alt, services)
    assert len(entities) == (6 if show_alt else 3)
    assert len({entity.unique_id for entity in entities}) == len(entities)
    for label, fahrenheit in (
        ("Indoor Ambient Temperature", 73),
        ("Outdoor Ambient Temperature", 58),
        ("Indoor Target Temperature", 72),
    ):
        matching = [entity for entity in entities if label in entity.entity_description.name]
        assert len(matching) == (2 if show_alt else 1)
        for entity in matching:
            reports_fahrenheit = entity.native_unit_of_measurement == UnitOfTemperature.FAHRENHEIT
            expected_value = fahrenheit if reports_fahrenheit else round((fahrenheit - 32) * 5 / 9, 1)
            assert entity.native_value == expected_value


@pytest.mark.parametrize("device_is_fahrenheit", [False, True])
def test_alternate_pair_keeps_both_units_when_appliance_unit_changes(device_is_fahrenheit):
    entities, hass, entry = _discover_temperature_entities(device_is_fahrenheit, True)
    original_ids = {entity.unique_id for entity in entities}
    bucket = hass.data[DOMAIN][entry.entry_id]
    for appliance_fahrenheit in (device_is_fahrenheit, not device_is_fahrenheit):
        bucket["temp_unit_cache"]["test-device"] = appliance_fahrenheit
        assert {entity.native_unit_of_measurement for entity in entities} == {
            UnitOfTemperature.CELSIUS, UnitOfTemperature.FAHRENHEIT,
        }
        assert {entity.native_value for entity in entities} == {22.8, 73}
        assert {entity.unique_id for entity in entities} == original_ids
    reloaded, _, _ = _discover_temperature_entities(not device_is_fahrenheit, True)
    assert {entity.unique_id for entity in reloaded} == original_ids


@pytest.mark.parametrize("device_is_fahrenheit", [False, True])
def test_single_temperature_follows_unit_changes_without_changing_id(device_is_fahrenheit):
    entities, hass, entry = _discover_temperature_entities(device_is_fahrenheit, False)
    sensor = entities[0]
    original_id = sensor.unique_id
    bucket = hass.data[DOMAIN][entry.entry_id]
    for appliance_fahrenheit in (device_is_fahrenheit, not device_is_fahrenheit):
        bucket["temp_unit_cache"]["test-device"] = appliance_fahrenheit
        expected_unit = UnitOfTemperature.FAHRENHEIT if appliance_fahrenheit else UnitOfTemperature.CELSIUS
        assert sensor.native_unit_of_measurement == expected_unit
        assert sensor.native_value == (73 if appliance_fahrenheit else 22.8)
        assert sensor.unique_id == original_id
    reloaded, _, _ = _discover_temperature_entities(not device_is_fahrenheit, False)
    assert [entity.unique_id for entity in reloaded] == [original_id]
    alternate_pair, _, _ = _discover_temperature_entities(not device_is_fahrenheit, True)
    assert original_id in {entity.unique_id for entity in alternate_pair}


@pytest.mark.parametrize("device_is_fahrenheit", [False, True])
@pytest.mark.parametrize("show_alt", [False, True])
def test_temperature_services_fall_back_to_rest_state(device_is_fahrenheit, show_alt):
    entities, hass, entry = _discover_temperature_entities(device_is_fahrenheit, show_alt)
    hass.data[DOMAIN][entry.entry_id]["store"] = {}
    assert all(entity.available for entity in entities)
    for entity in entities:
        reports_fahrenheit = entity.native_unit_of_measurement == UnitOfTemperature.FAHRENHEIT
        assert entity.native_value == (73 if reports_fahrenheit else 22.8)


def test_sourdough_fields_and_timers_follow_snapshot_updates():
    state = {
        "state": "cloud.smarthq.type.runstatus.in.progress",
        "mode": "cloud.smarthq.type.mode.auto",
        "goalDay": "cloud.smarthq.type.weekday.wednesday",
        "goalTimeHours": 19,
        "goalTimeMinutes": 0,
        "goalAmount": 400,
        "starterMass": 45,
        "feedingFrequency": 0,
    }
    starter = {
        "serviceId": "starter",
        "serviceType": SOURDOUGHSTARTER_SERVICE,
        "domainType": "cloud.smarthq.domain.sourdoughstarter",
        "serviceDeviceType": "cloud.smarthq.device.sourdoughstarter",
        "state": state,
        "config": {"weightUnits": "cloud.smarthq.type.weightunits.grams"},
    }
    timers = [
        {
            "serviceId": domain,
            "serviceType": CYCLETIMER_SERVICE,
            "domainType": f"cloud.smarthq.domain.{domain}",
            "serviceDeviceType": "cloud.smarthq.device.sourdoughstarter",
            "state": {"secondsRemaining": seconds, "active": bool(seconds)},
        }
        for domain, seconds in (("feed", 0), ("complete", 3540), ("full", 0))
    ]
    ambient = {
        "serviceId": "ambient",
        "serviceType": TEMPERATURE_SERVICE,
        "domainType": "cloud.smarthq.domain.ambient",
        "serviceDeviceType": "cloud.smarthq.device.sourdoughstarter",
        "state": {"fahrenheit": 70, "celsiusConverted": 21.1111111},
    }
    entities, hass, entry = _discover_temperature_entities(True, False, [starter, *timers, ambient])
    by_name = {entity.entity_description.name: entity for entity in entities}
    for label, expected in {
        "State": "IN PROGRESS", "Mode": "AUTO", "Goal Day": "WEDNESDAY",
        "Goal Time Hours": 19, "Goal Time Minutes": 0, "Goal Amount": 400,
        "Starter Mass": 45, "Feeding Frequency": 0,
        "Feed Time Remaining": 0, "Complete Time Remaining": 3540, "Full Time Remaining": 0,
        "Ambient Temperature": 70,
    }.items():
        assert by_name[label].native_value == expected
        assert by_name[label].available
    for label in ("Goal Amount", "Starter Mass"):
        assert by_name[label].native_unit_of_measurement == UnitOfMass.GRAMS
        assert by_name[label].device_class == SensorDeviceClass.WEIGHT
        assert by_name[label].state_class == SensorStateClass.MEASUREMENT
    assert not by_name["Flour Ratio"].available
    assert not any(name.endswith("Time Elapsed") for name in by_name)
    assert len({entity.unique_id for entity in entities}) == len(entities)
    snapshot = hass.data[DOMAIN][entry.entry_id]["store"]["test-device"]["snapshot"]["services"]
    snapshot["starter"].update({"starterMass": 50, "state": "cloud.smarthq.type.runstatus.complete"})
    assert by_name["Starter Mass"].native_value == 50
    assert by_name["State"].native_value == "COMPLETE"


def test_sourdough_elapsed_timer_is_created_when_reported():
    timer = {
        "serviceId": "feed",
        "serviceType": CYCLETIMER_SERVICE,
        "domainType": "cloud.smarthq.domain.feed",
        "serviceDeviceType": "cloud.smarthq.device.sourdoughstarter",
        "state": {"secondsRemaining": 0, "secondsElapsed": 0},
    }
    entities, _, _ = _discover_temperature_entities(True, False, [timer])
    elapsed = next(entity for entity in entities if entity.entity_description.name == "Feed Time Elapsed")
    assert elapsed.available
    assert elapsed.native_value == 0


def test_sourdough_elapsed_timer_uses_snapshot_when_rest_state_lacks_field():
    hass = MagicMock()
    entry = MagicMock(entry_id="test-entry")
    hass.data = {DOMAIN: {"test-entry": {"store": {
        "device": {"snapshot": {"services": {"feed": {"secondsElapsed": 0}}}},
    }}}}
    entities = _build_standard_sensors(
        hass, entry, "device", "feed", "Sidekick", CYCLETIMER_SERVICE, set(),
        sdev="cloud.smarthq.device.sourdoughstarter",
        dom="cloud.smarthq.domain.feed",
        state={"secondsRemaining": 0},
    )
    assert any(entity.entity_description.name == "Feed Time Elapsed" for entity in entities)


def test_other_appliance_timer_discovery_is_unchanged():
    timer = {
        "serviceId": "timer",
        "serviceType": CYCLETIMER_SERVICE,
        "domainType": "cloud.smarthq.domain.cooking",
        "serviceDeviceType": "cloud.smarthq.device.oven",
        "state": {"secondsRemaining": 60},
    }
    entities, _, _ = _discover_temperature_entities(True, False, [timer])
    assert any(entity.entity_description.name == "Time Elapsed" for entity in entities)


def test_sourdough_weight_does_not_assume_grams_without_config():
    service = {
        "serviceId": "starter",
        "serviceType": SOURDOUGHSTARTER_SERVICE,
        "state": {"starterMass": 45},
        "config": {},
    }
    entities, _, _ = _discover_temperature_entities(True, False, [service])
    mass = next(entity for entity in entities if entity.entity_description.name == "Starter Mass")
    assert mass.native_value == 45
    assert mass.native_unit_of_measurement is None
    assert mass.device_class is None