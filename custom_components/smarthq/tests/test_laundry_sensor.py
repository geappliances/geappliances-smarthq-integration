"""Tests for the laundry time-remaining sensor."""

import asyncio
from unittest.mock import MagicMock

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import UnitOfTime

from custom_components.smarthq.const import DOMAIN
from custom_components.smarthq.sensor import async_setup_entry
from custom_components.smarthq.service_registry import CYCLETIMER_SERVICE, LAUNDRY_STATE_SERVICE

DEVICE_ID = "combo"


def _laundry_service(config: dict, state: dict) -> dict:
    return {
        "serviceId": "laundry-state",
        "serviceType": LAUNDRY_STATE_SERVICE,
        "domainType": "cloud.smarthq.domain.laundry",
        "serviceDeviceType": "cloud.smarthq.device.combilaundry",
        "supportedCommands": [],
        "config": config,
        "state": state,
    }


def _setup(services: list, snapshot_state: dict) -> list:
    hass = MagicMock()
    coordinator = MagicMock()
    coordinator.data = {DEVICE_ID: {"info": {"nickname": "Combo"}, "item": {"services": services}}}
    hass.data = {DOMAIN: {"entry": {
        "coordinator": coordinator,
        "store": {DEVICE_ID: {"snapshot": {"services": {"laundry-state": snapshot_state}}}},
    }}}
    entry = MagicMock()
    entry.entry_id = "entry"
    entry.options = {}
    added: list = []
    asyncio.run(async_setup_entry(hass, entry, lambda entities, **kwargs: added.extend(entities)))
    return [e for e in added if e.unique_id and e.unique_id.endswith("laundry_time_remaining")]


def test_combo_reports_time_remaining_in_seconds() -> None:
    sensors = _setup(
        [_laundry_service({"timeRemainingUnits": "cloud.smarthq.type.timeunits.seconds"}, {"timeRemaining": 5400})],
        {"timeRemaining": 5400},
    )
    assert len(sensors) == 1
    sensor = sensors[0]
    assert sensor.device_class == SensorDeviceClass.DURATION
    assert sensor.native_unit_of_measurement == UnitOfTime.SECONDS
    assert sensor.native_value == 5400
    assert sensor.available


def test_minutes_unit_is_respected() -> None:
    sensors = _setup(
        [_laundry_service({"timeRemainingUnits": "cloud.smarthq.type.timeunits.minutes"}, {})],
        {"timeRemaining": 90},
    )
    assert sensors[0].native_unit_of_measurement == UnitOfTime.MINUTES


def test_not_created_without_time_remaining_support() -> None:
    assert _setup([_laundry_service({}, {})], {}) == []


def test_not_created_when_device_has_a_cycletimer() -> None:
    cycletimer = {
        "serviceId": "timer",
        "serviceType": CYCLETIMER_SERVICE,
        "domainType": "cloud.smarthq.domain.cycle",
        "supportedCommands": [],
        "config": {},
        "state": {"secondsRemaining": 600},
    }
    services = [_laundry_service({"timeRemainingUnits": "cloud.smarthq.type.timeunits.seconds"}, {}), cycletimer]
    assert _setup(services, {"timeRemaining": 600}) == []
