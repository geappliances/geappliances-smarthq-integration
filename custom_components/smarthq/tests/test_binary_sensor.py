"""Tests for the SmartHQ binary_sensor platform."""

from unittest.mock import MagicMock, patch

from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.const import Platform
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    setup_test_component_platform,
)

import custom_components.smarthq as smarthq
from custom_components.smarthq.binary_sensor import (
    SmartHQAlertBinarySensor,
    SmartHQDoorBinarySensor,
    SmartHQToggleBinarySensor,
    SmartHQToggleProblemBinarySensor,
    _registered_alert_tokens,
    async_setup_entry,
)
from custom_components.smarthq.const import DOMAIN
from custom_components.smarthq.dispatcher import SIGNAL_DEVICE_UPDATED
from custom_components.smarthq.service_registry import (
    CMD_TOGGLE_SET,
    DOOR_DOMAIN,
    FILTER_STATUS_DOMAIN,
    TOGGLE_SERVICE,
    make_unique_id,
)
from custom_components.smarthq.ws_client import SmartHQWebsocket

DEVICE_ID = "test-device"
SERVICE_ID = "test-door"


def _create_door_entity(state: dict) -> SmartHQDoorBinarySensor:
    hass = MagicMock()
    hass.data = {DOMAIN: {"test-entry": {"store": {DEVICE_ID: {"snapshot": {"services": {SERVICE_ID: state}}}}}}}
    entry = MagicMock()
    entry.entry_id = "test-entry"
    return SmartHQDoorBinarySensor(hass, entry, DEVICE_ID, SERVICE_ID, "Door", "test-door-uid")


def test_door_state_string_open():
    """A DOOR_SERVICE reporting doorState="open" is on."""
    assert _create_door_entity({"doorState": "open"}).is_on is True


def test_door_state_string_closed():
    """A DOOR_SERVICE reporting doorState="closed" is off."""
    assert _create_door_entity({"doorState": "closed"}).is_on is False


def test_toggle_shaped_door_open():
    """A read-only toggle door service reporting {"on": True} is on."""
    assert _create_door_entity({"on": True}).is_on is True


def test_toggle_shaped_door_closed():
    """A read-only toggle door service reporting {"on": False} is off.

    Regression guard: `on` must be read explicitly. Falling through to the
    string branch would coerce False to "" and report the door closed for
    both states, which is indistinguishable from a working sensor.
    """
    assert _create_door_entity({"on": False}).is_on is False


def test_door_state_wins_over_normalised_on():
    """An explicit doorState takes precedence over a normalised `on` flag.

    ws_client normalises `enabled`/`mode` into `on` for every service, so `on`
    may be present on a DOOR_SERVICE without describing the door.
    """
    assert _create_door_entity({"doorState": "open", "on": False}).is_on is True


def test_multi_door_open_when_any_door_open():
    """A multi-door service (per-door flags, no doorState) is on while any door is open."""
    entity = _create_door_entity({"topLeftOpen": False, "bottomOpen": True})
    assert entity.is_on is True
    assert entity.extra_state_attributes == {"top_left_open": False, "bottom_open": True}


def test_multi_door_closed_when_all_doors_closed():
    """A multi-door service is off when every per-door flag is false."""
    assert _create_door_entity({"topLeftOpen": False, "bottomOpen": False}).is_on is False


def test_unavailable_when_service_missing():
    """An entity with no service state in the store is unavailable."""
    entity = _create_door_entity({})
    assert entity.available is False


def _create_alert_entity(token: str, alerts: dict) -> SmartHQAlertBinarySensor:
    hass = MagicMock()
    hass.data = {DOMAIN: {"test-entry": {"store": {DEVICE_ID: {"alerts": alerts}}}}}
    entry = MagicMock()
    entry.entry_id = "test-entry"
    return SmartHQAlertBinarySensor(hass, entry, DEVICE_ID, token)


DOOR_ALERT = "cloud.smarthq.alert.door.open.freezer"
COMMON_ALERT = "cloud.smarthq.alert.ota.update"


def test_unseen_dynamic_alert_is_unknown():
    """A restored alert with no message since restart is unknown, not cleared."""
    assert _create_alert_entity(DOOR_ALERT, {}).is_on is None


def test_unseen_common_alert_is_off():
    """Common alerts keep their pre-registered off state."""
    assert _create_alert_entity(COMMON_ALERT, {}).is_on is False


def test_received_alert_follows_active_flag():
    assert _create_alert_entity(DOOR_ALERT, {DOOR_ALERT: {"active": True}}).is_on is True
    assert _create_alert_entity(DOOR_ALERT, {DOOR_ALERT: {"active": False}}).is_on is False


def test_registered_alert_tokens_filters_by_device_and_platform():
    """Only this device's registered alert entities yield tokens."""
    def reg(domain: str, unique_id: str) -> MagicMock:
        return MagicMock(domain=domain, unique_id=unique_id)

    entries = [
        reg("binary_sensor", f"{DOMAIN}:{DEVICE_ID}:alert:{DOOR_ALERT}"),
        reg("binary_sensor", f"{DOMAIN}:other-device:alert:{COMMON_ALERT}"),
        reg("sensor", f"{DOMAIN}:{DEVICE_ID}:alert:{COMMON_ALERT}"),
        reg("binary_sensor", f"{DOMAIN}:{DEVICE_ID}:door"),
    ]
    entry = MagicMock()
    entry.entry_id = "test-entry"
    with patch("custom_components.smarthq.binary_sensor.er") as er:
        er.async_entries_for_config_entry.return_value = entries
        assert list(_registered_alert_tokens(MagicMock(), entry, DEVICE_ID)) == [DOOR_ALERT]


def _toggle_service(
    service_id: str,
    domain: str,
    device_type: str,
    *,
    on: bool | None = False,
    writable: bool = False,
    disabled: bool = False,
    label: str | None = None,
) -> dict:
    state: dict = {}
    if on is not None:
        state["on"] = on
    if disabled:
        state["disabled"] = True
    cfg: dict = {}
    if label is not None:
        cfg["label"] = label
    return {
        "serviceId": service_id,
        "serviceType": TOGGLE_SERVICE,
        "domainType": domain,
        "serviceDeviceType": device_type,
        "supportedCommands": [CMD_TOGGLE_SET] if writable else [],
        "config": cfg,
        "state": state,
    }


async def _discover_binary_sensors(hass, services: list[dict]) -> tuple[list, MagicMock]:
    entry = MagicMock()
    entry.entry_id = "test-entry"
    snapshot_services = {
        svc["serviceId"]: {
            **(svc.get("state") or {}),
            "serviceType": svc["serviceType"],
            "domainType": svc["domainType"],
            "serviceDeviceType": svc["serviceDeviceType"],
            "config": svc.get("config") or {},
        }
        for svc in services
    }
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
            "store": {
                DEVICE_ID: {
                    "info": {"nickname": "Refrigerator"},
                    "snapshot": {"services": snapshot_services},
                }
            },
        }
    }
    added: list = []
    await async_setup_entry(hass, entry, lambda entities, **kwargs: added.extend(entities))
    return [e for e in added if not isinstance(e, SmartHQAlertBinarySensor)], entry


async def test_readonly_toggle_services_exposed_as_binary_sensors(hass) -> None:
    """Read-only toggles (pitcher leak/full/presence, ice maker full) become binary sensors."""
    services = [
        _toggle_service("svc-leak", "cloud.smarthq.domain.leak", "cloud.smarthq.device.autofill.pitcher", on=False),
        _toggle_service("svc-pfull", "cloud.smarthq.domain.full", "cloud.smarthq.device.autofill.pitcher", on=True),
        _toggle_service("svc-pres", "cloud.smarthq.domain.presence", "cloud.smarthq.device.autofill.pitcher", on=True),
        _toggle_service("svc-ifull", "cloud.smarthq.domain.full", "cloud.smarthq.device.icemaker.freezer", on=True),
        _toggle_service(
            "svc-hw", "cloud.smarthq.domain.available", "cloud.smarthq.device.refrigerator.hotwater",
            on=False, disabled=True,
        ),
        _toggle_service(
            "svc-power", "cloud.smarthq.domain.power", "cloud.smarthq.device.autofill.pitcher",
            on=True, writable=True,
        ),
    ]

    entities, _ = await _discover_binary_sensors(hass, services)

    # Disabled read-only toggles (e.g. hardware-absent hot water) and writable toggles
    # are not created at startup.
    assert len(entities) == 4
    assert all(isinstance(e, SmartHQToggleBinarySensor) for e in entities)
    by_uid = {e.unique_id: e for e in entities}

    leak = by_uid[make_unique_id(DEVICE_ID, "svc-leak", "toggle")]
    assert leak._attr_name == "Autofill Pitcher Leak"
    assert leak.device_class == BinarySensorDeviceClass.MOISTURE
    assert leak.is_on is False
    assert leak.available is True

    pitcher_full = by_uid[make_unique_id(DEVICE_ID, "svc-pfull", "toggle")]
    assert pitcher_full._attr_name == "Autofill Pitcher Full"
    assert pitcher_full.device_class is None
    assert pitcher_full.is_on is True

    presence = by_uid[make_unique_id(DEVICE_ID, "svc-pres", "toggle")]
    assert presence._attr_name == "Autofill Pitcher Presence"
    assert presence.device_class is None
    assert presence.is_on is True

    ice_full = by_uid[make_unique_id(DEVICE_ID, "svc-ifull", "toggle")]
    assert ice_full._attr_name == "Freezer Ice Maker Full"
    assert ice_full.device_class is None
    assert ice_full.is_on is True

    # Disabled read-only toggle is skipped at startup rather than registered unavailable.
    assert make_unique_id(DEVICE_ID, "svc-hw", "toggle") not in by_uid

    # Writable toggle stays on switch.py and is not created as a binary_sensor.
    assert make_unique_id(DEVICE_ID, "svc-power", "toggle") not in by_uid


async def test_door_and_filter_status_readonly_toggles_keep_dedicated_classes(hass) -> None:
    """Existing door and filter-status read-only toggles keep their classes and unique IDs."""
    services = [
        _toggle_service("svc-door", DOOR_DOMAIN, "cloud.smarthq.device.dishwasher", on=True),
        _toggle_service("svc-filter", FILTER_STATUS_DOMAIN, "cloud.smarthq.device.ac", on=False),
    ]

    entities, _ = await _discover_binary_sensors(hass, services)

    assert len(entities) == 2
    by_uid = {e.unique_id: e for e in entities}
    door = by_uid[make_unique_id(DEVICE_ID, "svc-door", "door")]
    assert isinstance(door, SmartHQDoorBinarySensor)
    assert door.is_on is True

    filt = by_uid[make_unique_id(DEVICE_ID, "svc-filter", "filter_status")]
    assert isinstance(filt, SmartHQToggleProblemBinarySensor)
    assert filt.is_on is False


async def test_readonly_toggle_binary_sensor_live_updates_in_ha(hass) -> None:
    """A read-only toggle binary sensor registers in HA and follows WS snapshot updates."""
    services = [
        _toggle_service("svc-leak", "cloud.smarthq.domain.leak", "cloud.smarthq.device.autofill.pitcher", on=False),
    ]
    entities, entry = await _discover_binary_sensors(hass, services)
    sensor = entities[0]

    setup_test_component_platform(hass, "binary_sensor", [sensor])
    assert await async_setup_component(hass, "binary_sensor", {"binary_sensor": {"platform": "test"}})
    await hass.async_block_till_done()

    state = hass.states.get(sensor.entity_id)
    assert state is not None
    assert state.state == "off"
    assert state.attributes["device_class"] == "moisture"

    store_svcs = hass.data[DOMAIN][entry.entry_id]["store"][DEVICE_ID]["snapshot"]["services"]
    store_svcs["svc-leak"]["on"] = True
    async_dispatcher_send(hass, SIGNAL_DEVICE_UPDATED.format(device_id=DEVICE_ID))
    await hass.async_block_till_done()
    assert hass.states.get(sensor.entity_id).state == "on"

    store_svcs["svc-leak"]["disabled"] = True
    async_dispatcher_send(hass, SIGNAL_DEVICE_UPDATED.format(device_id=DEVICE_ID))
    await hass.async_block_till_done()
    assert hass.states.get(sensor.entity_id).state == "unavailable"


async def test_disabled_readonly_toggle_skipped_at_startup_and_added_when_enabled(hass) -> None:
    """A read-only toggle disabled at discovery is not registered until WS clears disabled."""
    services = [
        _toggle_service("svc-leak", "cloud.smarthq.domain.leak", "cloud.smarthq.device.autofill.pitcher", on=False),
        _toggle_service(
            "svc-hw",
            "cloud.smarthq.domain.available",
            "cloud.smarthq.device.refrigerator.hotwater",
            on=False,
            disabled=True,
        ),
    ]
    entry = MockConfigEntry(domain=DOMAIN, data={"auth_implementation": DOMAIN})
    entry.add_to_hass(hass)
    snapshot_services = {
        svc["serviceId"]: {
            **(svc.get("state") or {}),
            "serviceType": svc["serviceType"],
            "domainType": svc["domainType"],
            "serviceDeviceType": svc["serviceDeviceType"],
            "config": svc.get("config") or {},
        }
        for svc in services
    }
    store = {
        DEVICE_ID: {
            "info": {"nickname": "Refrigerator"},
            "snapshot": {"services": snapshot_services},
        }
    }

    async def _setup_entry(hass, cfg_entry) -> bool:
        hass.data.setdefault(DOMAIN, {})[cfg_entry.entry_id] = {
            "coordinator": MagicMock(
                data={
                    DEVICE_ID: {
                        "info": {"nickname": "Refrigerator"},
                        "item": {"services": services},
                    }
                }
            ),
            "store": store,
        }
        await hass.config_entries.async_forward_entry_setups(cfg_entry, [Platform.BINARY_SENSOR])
        return True

    with patch.object(smarthq, "async_setup_entry", _setup_entry):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    registry = er.async_get(hass)
    hw_uid = make_unique_id(DEVICE_ID, "svc-hw", "toggle")
    leak_uid = make_unique_id(DEVICE_ID, "svc-leak", "toggle")
    assert registry.async_get_entity_id("binary_sensor", DOMAIN, leak_uid) is not None
    assert registry.async_get_entity_id("binary_sensor", DOMAIN, hw_uid) is None

    websocket = SmartHQWebsocket(hass, api=MagicMock(), device_ids=[DEVICE_ID], store=store)

    # Unrelated WS update does not register the still-disabled hot water sensor.
    await websocket._on_message(
        {
            "kind": "pubsub#service",
            "deviceId": DEVICE_ID,
            "serviceId": "svc-leak",
            "serviceType": TOGGLE_SERVICE,
            "domainType": "cloud.smarthq.domain.leak",
            "serviceDeviceType": "cloud.smarthq.device.autofill.pitcher",
            "state": {"on": True},
        }
    )
    await hass.async_block_till_done()
    assert registry.async_get_entity_id("binary_sensor", DOMAIN, hw_uid) is None

    # A WS update that omits `disabled` clears the stale flag and dynamically registers the entity.
    await websocket._on_message(
        {
            "kind": "pubsub#service",
            "deviceId": DEVICE_ID,
            "serviceId": "svc-hw",
            "serviceType": TOGGLE_SERVICE,
            "domainType": "cloud.smarthq.domain.available",
            "serviceDeviceType": "cloud.smarthq.device.refrigerator.hotwater",
            "state": {"on": True},
        }
    )
    await hass.async_block_till_done()

    hw_entity_id = registry.async_get_entity_id("binary_sensor", DOMAIN, hw_uid)
    assert hw_entity_id is not None
    assert hass.states.get(hw_entity_id).state == "on"

    # Subsequent WS updates update the existing entity without registering duplicates.
    await websocket._on_message(
        {
            "kind": "pubsub#service",
            "deviceId": DEVICE_ID,
            "serviceId": "svc-hw",
            "serviceType": TOGGLE_SERVICE,
            "domainType": "cloud.smarthq.domain.available",
            "serviceDeviceType": "cloud.smarthq.device.refrigerator.hotwater",
            "state": {"on": False},
        }
    )
    await hass.async_block_till_done()
    assert hass.states.get(hw_entity_id).state == "off"

    # If the service later reports disabled again, the already-registered entity goes unavailable.
    await websocket._on_message(
        {
            "kind": "pubsub#service",
            "deviceId": DEVICE_ID,
            "serviceId": "svc-hw",
            "serviceType": TOGGLE_SERVICE,
            "domainType": "cloud.smarthq.domain.available",
            "serviceDeviceType": "cloud.smarthq.device.refrigerator.hotwater",
            "state": {"disabled": True, "on": False},
        }
    )
    await hass.async_block_till_done()
    assert hass.states.get(hw_entity_id).state == "unavailable"


async def test_disabled_readonly_toggle_explicit_disabled_false_waits_for_on_key(hass) -> None:
    """Explicit disabled=False without an `on` key waits until `on` is present before registering."""
    services = [
        _toggle_service(
            "svc-hw",
            "cloud.smarthq.domain.available",
            "cloud.smarthq.device.refrigerator.hotwater",
            on=None,
            disabled=True,
        ),
    ]
    entry = MagicMock()
    entry.entry_id = "test-entry"
    store = {
        DEVICE_ID: {
            "info": {"nickname": "Refrigerator"},
            "snapshot": {
                "services": {
                    "svc-hw": {
                        "disabled": True,
                        "serviceType": TOGGLE_SERVICE,
                        "domainType": "cloud.smarthq.domain.available",
                        "serviceDeviceType": "cloud.smarthq.device.refrigerator.hotwater",
                    }
                }
            },
        }
    }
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
            "store": store,
        }
    }
    added: list = []
    await async_setup_entry(hass, entry, lambda entities, **kwargs: added.extend(entities))
    assert [e for e in added if isinstance(e, SmartHQToggleBinarySensor)] == []

    # disabled=False but no `on` key yet -> still deferred.
    store[DEVICE_ID]["snapshot"]["services"]["svc-hw"]["disabled"] = False
    async_dispatcher_send(hass, SIGNAL_DEVICE_UPDATED.format(device_id=DEVICE_ID))
    assert [e for e in added if isinstance(e, SmartHQToggleBinarySensor)] == []

    # Once `on` arrives, entity is dynamically created.
    store[DEVICE_ID]["snapshot"]["services"]["svc-hw"]["on"] = True
    async_dispatcher_send(hass, SIGNAL_DEVICE_UPDATED.format(device_id=DEVICE_ID))
    toggles = [e for e in added if isinstance(e, SmartHQToggleBinarySensor)]
    assert len(toggles) == 1
    assert toggles[0]._attr_name == "Hot Water Available"
    assert toggles[0].is_on is True
    assert toggles[0].available is True


async def test_readonly_toggle_snapshot_disabled_overrides_coordinator_state(hass) -> None:
    """Snapshot disabled state takes precedence over coordinator initial state at discovery."""
    svc = _toggle_service(
        "svc-hw",
        "cloud.smarthq.domain.available",
        "cloud.smarthq.device.refrigerator.hotwater",
        on=False,
        disabled=True,
    )
    entry = MagicMock()
    entry.entry_id = "test-entry"
    hass.data[DOMAIN] = {
        entry.entry_id: {
            "coordinator": MagicMock(
                data={
                    DEVICE_ID: {
                        "info": {"nickname": "Refrigerator"},
                        "item": {"services": [svc]},
                    }
                }
            ),
            "store": {
                DEVICE_ID: {
                    "info": {"nickname": "Refrigerator"},
                    "snapshot": {
                        "services": {
                            "svc-hw": {
                                "on": True,
                                "disabled": False,
                                "serviceType": TOGGLE_SERVICE,
                                "domainType": "cloud.smarthq.domain.available",
                                "serviceDeviceType": "cloud.smarthq.device.refrigerator.hotwater",
                            }
                        }
                    },
                }
            },
        }
    }
    added: list = []
    await async_setup_entry(hass, entry, lambda entities, **kwargs: added.extend(entities))
    toggles = [e for e in added if isinstance(e, SmartHQToggleBinarySensor)]
    assert len(toggles) == 1
    assert toggles[0].available is True
