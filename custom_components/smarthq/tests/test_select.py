"""Tests for SmartHQ select entities, including convertible drawer mode selection."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import setup_test_component_platform

from custom_components.smarthq.const import DOMAIN
from custom_components.smarthq.dispatcher import SIGNAL_DEVICE_UPDATED
from custom_components.smarthq.select import SmartHQModeSelect, async_setup_entry
from custom_components.smarthq.service_registry import (
    CMD_MODE_SET,
    MODE_SERVICE,
    TEMPERATURE_SERVICE,
    make_unique_id,
)

DEVICE_ID = "test-device"
DRAWER_SID = "drawer-selection-svc"
TEMP_UNITS_SID = "temp-units-svc"
FRIDGE = "cloud.smarthq.device.refrigerator"

DRAWER_MODES = [
    "cloud.smarthq.type.mode.convertibledrawer.mode3",
    "cloud.smarthq.type.mode.convertibledrawer.mode4",
    "cloud.smarthq.type.mode.convertibledrawer.mode5",
    "cloud.smarthq.type.mode.convertibledrawer.mode6",
]


def _temp_units_service(unit_mode: str = "cloud.smarthq.type.mode.fahrenheit") -> dict:
    return {
        "serviceId": TEMP_UNITS_SID,
        "serviceType": MODE_SERVICE,
        "domainType": "cloud.smarthq.domain.temperatureunits",
        "serviceDeviceType": FRIDGE,
        "supportedCommands": [CMD_MODE_SET],
        "config": {
            "ordered": False,
            "supportedModes": [
                "cloud.smarthq.type.mode.fahrenheit",
                "cloud.smarthq.type.mode.celsius",
            ],
        },
        "state": {"mode": unit_mode},
    }


def _drawer_selection_service(
    *,
    mode: str = "cloud.smarthq.type.mode.convertibledrawer.mode5",
    supported_modes: list | None = None,
    sdev: str = f"{FRIDGE}.convertibledrawer",
) -> dict:
    return {
        "serviceId": DRAWER_SID,
        "serviceType": MODE_SERVICE,
        "domainType": "cloud.smarthq.domain.mode.selection",
        "serviceDeviceType": sdev,
        "supportedCommands": [CMD_MODE_SET],
        "config": {
            "ordered": False,
            "supportedModes": DRAWER_MODES if supported_modes is None else supported_modes,
        },
        "state": {"mode": mode},
    }


def _drawer_mode_temp_service(
    mode_num: int,
    *,
    fahrenheit: int | None,
    label: str | None = None,
    sdev: str | None = None,
    fahrenheit_default: int | None = None,
) -> dict:
    cfg: dict = {}
    if label is not None:
        cfg["label"] = label
    if fahrenheit_default is not None:
        cfg["fahrenheitDefault"] = fahrenheit_default
    elif fahrenheit is not None:
        cfg["fahrenheitDefault"] = fahrenheit
    state: dict = {}
    if fahrenheit is not None:
        state["fahrenheit"] = fahrenheit
        state["celsiusConverted"] = (fahrenheit - 32) * 5 / 9
    return {
        "serviceId": f"drawer-mode-{mode_num}-temp",
        "serviceType": TEMPERATURE_SERVICE,
        "domainType": "cloud.smarthq.domain.setpoint",
        "serviceDeviceType": sdev or f"{FRIDGE}.convertibledrawer.mode{mode_num}",
        "supportedCommands": [],
        "config": cfg,
        "state": state,
    }


def _pje23bywfs_services(unit_mode: str = "cloud.smarthq.type.mode.fahrenheit") -> list[dict]:
    """Services matching a live GE Profile PJE23BYWFS refrigerator."""
    return [
        _temp_units_service(unit_mode),
        _drawer_selection_service(),
        _drawer_mode_temp_service(1, fahrenheit=100, label="Not Used"),
        _drawer_mode_temp_service(2, fahrenheit=100, label="Not Used"),
        _drawer_mode_temp_service(3, fahrenheit=29, label="Meat"),
        _drawer_mode_temp_service(4, fahrenheit=33, label="Beverages"),
        _drawer_mode_temp_service(5, fahrenheit=37, label="Snacks"),
        _drawer_mode_temp_service(6, fahrenheit=42, label="Wine"),
        _drawer_mode_temp_service(7, fahrenheit=100, label="Not Used"),
    ]


def _setup_data(hass, services: list[dict], *, seed_snapshot: bool = True) -> tuple[MagicMock, MagicMock]:
    entry = MagicMock()
    entry.entry_id = "test-entry"
    entry.options = {}
    client = MagicMock()
    client.async_set_mode = AsyncMock()
    snapshot_services: dict = {}
    if seed_snapshot:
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
            "client": client,
            "coordinator": MagicMock(
                data={
                    DEVICE_ID: {
                        "info": {"nickname": "Refrigerator", "model": "PJE23BYWFS"},
                        "item": {"services": services},
                    }
                }
            ),
            "store": {
                DEVICE_ID: {
                    "info": {"nickname": "Refrigerator", "model": "PJE23BYWFS"},
                    "presence": {"presence": "ONLINE"},
                    "snapshot": {"services": snapshot_services},
                }
            },
        }
    }
    return entry, client


def _discover(services: list[dict], *, seed_snapshot: bool = True) -> tuple[list, MagicMock]:
    hass = MagicMock()
    hass.data = {}
    entry, client = _setup_data(hass, services, seed_snapshot=seed_snapshot)
    added: list = []
    asyncio.run(async_setup_entry(hass, entry, lambda entities, **kwargs: added.extend(entities)))
    return added, client


def _find_drawer_select(entities: list) -> SmartHQModeSelect:
    uid = make_unique_id(DEVICE_ID, DRAWER_SID, "mode_select")
    return next(e for e in entities if isinstance(e, SmartHQModeSelect) and e.unique_id == uid)


def test_convertible_drawer_select_name_options_and_unique_id() -> None:
    """Convertible drawer selection gets a clear component name and preset+temperature options."""
    entities, _ = _discover(_pje23bywfs_services())
    select = _find_drawer_select(entities)

    assert select.unique_id == make_unique_id(DEVICE_ID, DRAWER_SID, "mode_select")
    assert select.name == "Convertible Drawer Selection"
    assert select.options == [
        "Meat (29°F)",
        "Beverages (33°F)",
        "Snacks (37°F)",
        "Wine (42°F)",
    ]
    assert select.current_option == "Snacks (37°F)"

    # Non-convertible-drawer mode selects keep their standard pretty options.
    temp_units = next(
        e for e in entities if e.unique_id == make_unique_id(DEVICE_ID, TEMP_UNITS_SID, "mode_select")
    )
    assert temp_units.name == "Temperature Units"
    assert temp_units.options == ["Fahrenheit", "Celsius"]


def test_convertible_drawer_select_works_before_snapshot_is_seeded() -> None:
    """Options still resolve from coordinator.data when the WS snapshot is empty."""
    entities, _ = _discover(_pje23bywfs_services(), seed_snapshot=False)
    select = _find_drawer_select(entities)

    assert select.name == "Convertible Drawer Selection"
    assert select.options == [
        "Meat (29°F)",
        "Beverages (33°F)",
        "Snacks (37°F)",
        "Wine (42°F)",
    ]


def test_convertible_drawer_select_formats_celsius_when_device_is_celsius() -> None:
    """Option temperatures convert to Celsius when the refrigerator is set to Celsius."""
    entities, _ = _discover(_pje23bywfs_services("cloud.smarthq.type.mode.celsius"))
    select = _find_drawer_select(entities)

    assert select.options == [
        "Meat (-2°C)",
        "Beverages (1°C)",
        "Snacks (3°C)",
        "Wine (6°C)",
    ]
    assert select.current_option == "Snacks (3°C)"


def test_convertible_drawer_select_handles_zero_fahrenheit_and_missing_labels() -> None:
    """Zero-degree setpoints, missing labels, 'Not Used' labels, and missing siblings fall back cleanly."""
    services = [
        _temp_units_service(),
        _drawer_selection_service(
            mode="cloud.smarthq.type.mode.convertibledrawer.mode1",
            supported_modes=[
                "cloud.smarthq.type.mode.convertibledrawer.mode1",
                "cloud.smarthq.type.mode.convertibledrawer.mode2",
                "cloud.smarthq.type.mode.convertibledrawer.mode3",
                "cloud.smarthq.type.mode.convertibledrawer.mode4",
            ],
        ),
        _drawer_mode_temp_service(1, fahrenheit=0, label="Freezer"),
        _drawer_mode_temp_service(2, fahrenheit=35, label="Not Used"),
        _drawer_mode_temp_service(3, fahrenheit=None, label="Wine", fahrenheit_default=42),
        # mode4 intentionally has no sibling temperature service
    ]
    entities, _ = _discover(services)
    select = _find_drawer_select(entities)

    assert select.options == [
        "Freezer (0°F)",
        "Mode2 (35°F)",
        "Wine (42°F)",
        "Mode4",
    ]
    assert select.current_option == "Freezer (0°F)"


def test_convertible_drawer_select_disambiguates_duplicate_labels() -> None:
    """Two drawer modes with identical preset label and temperature stay distinct options."""
    services = [
        _temp_units_service(),
        _drawer_selection_service(
            mode="cloud.smarthq.type.mode.convertibledrawer.mode4",
            supported_modes=[
                "cloud.smarthq.type.mode.convertibledrawer.mode3",
                "cloud.smarthq.type.mode.convertibledrawer.mode4",
                "cloud.smarthq.type.mode.convertibledrawer.mode5",
            ],
        ),
        _drawer_mode_temp_service(3, fahrenheit=37, label="Custom"),
        _drawer_mode_temp_service(4, fahrenheit=37, label="Custom"),
        _drawer_mode_temp_service(5, fahrenheit=42, label="Wine"),
    ]
    entities, _ = _discover(services)
    select = _find_drawer_select(entities)

    assert select.options == [
        "Mode3: Custom (37°F)",
        "Mode4: Custom (37°F)",
        "Wine (42°F)",
    ]
    assert select.current_option == "Mode4: Custom (37°F)"


async def test_convertible_drawer_select_sends_raw_token_and_updates_on_unit_and_ws_changes(hass) -> None:
    """Selecting an option sends the raw SmartHQ token, and live WS/unit updates refresh labels."""
    entry, client = _setup_data(hass, _pje23bywfs_services())
    added: list = []
    await async_setup_entry(hass, entry, lambda entities, **kwargs: added.extend(entities))

    drawer_select = _find_drawer_select(added)
    temp_units_uid = make_unique_id(DEVICE_ID, TEMP_UNITS_SID, "mode_select")
    temp_units_select = next(e for e in added if e.unique_id == temp_units_uid)

    setup_test_component_platform(hass, "select", [drawer_select, temp_units_select])
    assert await async_setup_component(hass, "select", {"select": {"platform": "test"}})
    await hass.async_block_till_done()

    state = hass.states.get(drawer_select.entity_id)
    assert state is not None
    assert state.state == "Snacks (37°F)"
    assert state.attributes["options"] == [
        "Meat (29°F)",
        "Beverages (33°F)",
        "Snacks (37°F)",
        "Wine (42°F)",
    ]

    # Selecting a friendly option must send the original SmartHQ mode token.
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": drawer_select.entity_id, "option": "Beverages (33°F)"},
        blocking=True,
    )
    client.async_set_mode.assert_awaited_once_with(
        DEVICE_ID,
        DRAWER_SID,
        "cloud.smarthq.type.mode.convertibledrawer.mode4",
    )

    # Simulate a WS update that omits config on the selection service and changes mode + setpoint.
    snap_services = hass.data[DOMAIN][entry.entry_id]["store"][DEVICE_ID]["snapshot"]["services"]
    snap_services[DRAWER_SID] = {
        "mode": "cloud.smarthq.type.mode.convertibledrawer.mode4",
        "serviceType": MODE_SERVICE,
        "domainType": "cloud.smarthq.domain.mode.selection",
        "serviceDeviceType": f"{FRIDGE}.convertibledrawer",
    }
    snap_services["drawer-mode-4-temp"]["fahrenheit"] = 34
    async_dispatcher_send(hass, SIGNAL_DEVICE_UPDATED.format(device_id=DEVICE_ID))
    await hass.async_block_till_done()

    state = hass.states.get(drawer_select.entity_id)
    assert state.state == "Beverages (34°F)"
    assert "Beverages (34°F)" in state.attributes["options"]

    # Switching Temperature Units to Celsius immediately updates drawer option temperatures.
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": temp_units_select.entity_id, "option": "Celsius"},
        blocking=True,
    )
    await hass.async_block_till_done()

    state = hass.states.get(drawer_select.entity_id)
    assert state.state == "Beverages (1°C)"
    assert state.attributes["options"] == [
        "Meat (-2°C)",
        "Beverages (1°C)",
        "Snacks (3°C)",
        "Wine (6°C)",
    ]
