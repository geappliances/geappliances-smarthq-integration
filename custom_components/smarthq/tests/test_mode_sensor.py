"""Tests for read-only SmartHQ mode sensors (e.g. refrigerator water filter state)."""

import asyncio
from unittest.mock import MagicMock

import pytest
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import setup_test_component_platform

from custom_components.smarthq.const import DOMAIN
from custom_components.smarthq.dispatcher import SIGNAL_DEVICE_UPDATED
from custom_components.smarthq.sensor import (
    SmartHQModeSensor,
    _mode_token_to_option,
    async_setup_entry,
)
from custom_components.smarthq.service_registry import (
    CMD_MODE_SET,
    MODE_SERVICE,
    make_unique_id,
)

DEVICE_ID = "test-device"
FILTER_SID = "water-filter-state"
DOOR_SID = "fridge-door-mode"
DR_SID = "demand-response-mode"
TEMP_UNITS_SID = "temp-units-mode"

WATER_FILTER_MODES = [
    "cloud.smarthq.type.mode.good",
    "cloud.smarthq.type.mode.bypass",
    "cloud.smarthq.type.mode.leak",
    "cloud.smarthq.type.mode.expiringsoon",
    "cloud.smarthq.type.mode.expired",
    "cloud.smarthq.type.mode.error",
]

DOOR_MODES = [
    "cloud.smarthq.type.mode.closed",
    "cloud.smarthq.type.mode.open.all",
    "cloud.smarthq.type.mode.open.any",
]


def _water_filter_service(
    *,
    mode: str | None = "cloud.smarthq.type.mode.good",
    supported_modes: list | None = None,
    supported_commands: list | None = None,
    disabled: bool = False,
) -> dict:
    state: dict = {}
    if mode is not None:
        state["mode"] = mode
    if disabled:
        state["disabled"] = True
    return {
        "serviceId": FILTER_SID,
        "serviceType": MODE_SERVICE,
        "domainType": "cloud.smarthq.domain.state",
        "serviceDeviceType": "cloud.smarthq.device.waterfilter",
        "supportedCommands": [] if supported_commands is None else supported_commands,
        "config": {
            "ordered": False,
            "supportedModes": WATER_FILTER_MODES if supported_modes is None else supported_modes,
        },
        "state": state,
    }


def _setup_data(hass, services: list[dict]) -> MagicMock:
    entry = MagicMock()
    entry.entry_id = "test-entry"
    entry.options = {}
    snapshot_services = {}
    for svc in services:
        sid = svc.get("serviceId") or svc.get("id")
        full = dict(svc.get("state") or {})
        full["serviceType"] = svc.get("serviceType") or ""
        full["domainType"] = svc.get("domainType") or ""
        if "serviceDeviceType" in svc:
            full["serviceDeviceType"] = svc["serviceDeviceType"]
        if "config" in svc:
            full["config"] = svc["config"]
        snapshot_services[sid] = full
    hass.data[DOMAIN] = {
        entry.entry_id: {
            "coordinator": MagicMock(
                data={
                    DEVICE_ID: {
                        "info": {"nickname": "Refrigerator"},
                        "item": {"services": services},
                    }
                }
            ),
            "store": {DEVICE_ID: {"snapshot": {"services": snapshot_services}}},
        }
    }
    return entry


def _discover(services: list[dict]) -> list:
    hass = MagicMock()
    hass.data = {}
    entry = _setup_data(hass, services)
    added: list = []
    asyncio.run(async_setup_entry(hass, entry, lambda entities, **kwargs: added.extend(entities)))
    return added


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ("cloud.smarthq.type.mode.good", "good"),
        ("cloud.smarthq.type.mode.expiringsoon", "expiringsoon"),
        ("cloud.smarthq.type.mode.open.any", "open_any"),
        ("cloud.smarthq.type.mode.open.all", "open_all"),
        ("cloud.smarthq.type.other.custom", "custom"),
        ("plain-value", "plain_value"),
        ("", None),
        (None, None),
    ],
)
def test_mode_token_to_option(token, expected) -> None:
    """Mode tokens normalize cleanly without losing dotted suffixes like open.any."""
    assert _mode_token_to_option(token) == expected


def test_water_filter_mode_service_discovered_as_enum_sensor() -> None:
    """A read-only water filter mode service becomes a Water Filter State enum sensor."""
    entities = _discover([_water_filter_service()])

    assert len(entities) == 1
    sensor = entities[0]
    assert isinstance(sensor, SmartHQModeSensor)
    assert sensor.unique_id == make_unique_id(DEVICE_ID, FILTER_SID, "mode")
    assert sensor.entity_description.name == "Water Filter State"
    assert sensor.entity_description.translation_key == "water_filter_state"
    assert sensor.device_class == SensorDeviceClass.ENUM
    assert sensor.state_class is None
    assert sensor.native_unit_of_measurement is None
    assert sensor.native_value == "good"
    assert sensor.options == ["good", "bypass", "leak", "expiringsoon", "expired", "error"]
    assert sensor.extra_state_attributes == {"raw": "cloud.smarthq.type.mode.good"}
    assert sensor.available is True


def test_multiple_readonly_mode_services_all_discovered_without_snapshot_duplicates() -> None:
    """Door mode and water filter state both appear; writable and blocked mode domains do not."""
    door_svc = {
        "serviceId": DOOR_SID,
        "serviceType": MODE_SERVICE,
        "domainType": "cloud.smarthq.domain.door",
        "serviceDeviceType": "cloud.smarthq.device.refrigerator",
        "supportedCommands": [],
        "config": {"ordered": False, "supportedModes": DOOR_MODES},
        "state": {"mode": "cloud.smarthq.type.mode.closed", "on": False},
    }
    demand_response_svc = {
        "serviceId": DR_SID,
        "serviceType": MODE_SERVICE,
        "domainType": "cloud.smarthq.domain.demandresponse",
        "serviceDeviceType": "cloud.smarthq.device.refrigerator",
        "supportedCommands": [],
        "config": {"ordered": False, "supportedModes": ["cloud.smarthq.type.mode.off"]},
        "state": {"mode": "cloud.smarthq.type.mode.off"},
    }
    writable_temp_units_svc = {
        "serviceId": TEMP_UNITS_SID,
        "serviceType": MODE_SERVICE,
        "domainType": "cloud.smarthq.domain.temperatureunits",
        "serviceDeviceType": "cloud.smarthq.device.refrigerator",
        "supportedCommands": [CMD_MODE_SET],
        "config": {
            "ordered": False,
            "supportedModes": ["cloud.smarthq.type.mode.fahrenheit", "cloud.smarthq.type.mode.celsius"],
        },
        "state": {"mode": "cloud.smarthq.type.mode.fahrenheit"},
    }

    # Door comes first, as on PJE23BYWFS, so Source 2 would have picked door and dropped water filter.
    entities = _discover([door_svc, demand_response_svc, writable_temp_units_svc, _water_filter_service()])

    mode_sensors = [e for e in entities if isinstance(e, SmartHQModeSensor)]
    assert {s.unique_id for s in mode_sensors} == {
        make_unique_id(DEVICE_ID, DOOR_SID, "mode"),
        make_unique_id(DEVICE_ID, FILTER_SID, "mode"),
    }
    # No duplicate snapshot sensor was created for the door or water filter services.
    assert len(entities) == 2

    by_uid = {s.unique_id: s for s in mode_sensors}
    door = by_uid[make_unique_id(DEVICE_ID, DOOR_SID, "mode")]
    assert door.entity_description.name == "Door"
    assert door.native_value == "closed"
    assert door.options == ["closed", "open_all", "open_any"]

    water_filter = by_uid[make_unique_id(DEVICE_ID, FILTER_SID, "mode")]
    assert water_filter.entity_description.name == "Water Filter State"
    assert water_filter.native_value == "good"


def test_supported_modes_dict_entries_and_empty_config() -> None:
    """Dict-shaped supportedModes entries and empty configs are handled cleanly."""
    dict_modes = [{"token": "cloud.smarthq.type.mode.good"}, {"token": "cloud.smarthq.type.mode.expired"}]
    entities = _discover([_water_filter_service(supported_modes=dict_modes)])
    assert entities[0].options == ["good", "expired"]

    entities_empty = _discover([_water_filter_service(mode=None, supported_modes=[])])
    assert len(entities_empty) == 1
    assert entities_empty[0].native_value is None
    assert entities_empty[0].options is None
    assert entities_empty[0].available is False


def test_disabled_mode_service_is_unavailable() -> None:
    """A disabled read-only mode service reports unavailable."""
    entities = _discover([_water_filter_service(disabled=True)])
    assert len(entities) == 1
    assert entities[0].available is False


async def test_mode_sensor_through_home_assistant_and_live_ws_updates(hass) -> None:
    """The sensor registers in HA as an enum and tolerates WS updates without config or unseen modes."""
    entry = _setup_data(hass, [_water_filter_service()])
    added: list = []
    await async_setup_entry(hass, entry, lambda entities, **kwargs: added.extend(entities))
    assert len(added) == 1
    sensor = added[0]

    setup_test_component_platform(hass, "sensor", [sensor])
    assert await async_setup_component(hass, "sensor", {"sensor": {"platform": "test"}})
    await hass.async_block_till_done()

    state = hass.states.get(sensor.entity_id)
    assert state is not None
    assert state.state == "good"
    assert state.attributes["device_class"] == "enum"
    assert state.attributes["options"] == ["good", "bypass", "leak", "expiringsoon", "expired", "error"]
    assert state.attributes["raw"] == "cloud.smarthq.type.mode.good"

    # Simulate a WS update: ws_client replaces the service dict without re-attaching config.
    services = hass.data[DOMAIN][entry.entry_id]["store"][DEVICE_ID]["snapshot"]["services"]
    services[FILTER_SID] = {
        "mode": "cloud.smarthq.type.mode.expiringsoon",
        "serviceType": MODE_SERVICE,
        "domainType": "cloud.smarthq.domain.state",
        "serviceDeviceType": "cloud.smarthq.device.waterfilter",
    }
    async_dispatcher_send(hass, SIGNAL_DEVICE_UPDATED.format(device_id=DEVICE_ID))
    await hass.async_block_till_done()

    state = hass.states.get(sensor.entity_id)
    assert state.state == "expiringsoon"
    assert state.attributes["options"] == ["good", "bypass", "leak", "expiringsoon", "expired", "error"]
    assert state.attributes["raw"] == "cloud.smarthq.type.mode.expiringsoon"

    # Simulate a newly introduced mode token absent from supportedModes: HA must accept it without raising.
    services[FILTER_SID]["mode"] = "cloud.smarthq.type.mode.replace_now"
    async_dispatcher_send(hass, SIGNAL_DEVICE_UPDATED.format(device_id=DEVICE_ID))
    await hass.async_block_till_done()

    state = hass.states.get(sensor.entity_id)
    assert state.state == "replace_now"
    assert "replace_now" in state.attributes["options"]
