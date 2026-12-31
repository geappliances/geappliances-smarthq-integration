"""Tests for the Sourdough Sidekick's writable services."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.smarthq.const import DOMAIN
from custom_components.smarthq.select import async_setup_entry
from custom_components.smarthq.service_registry import (
    CMD_MODE_SET,
    CMD_TEMPERATURE_SET,
    MODE_SERVICE,
    TEMPERATURE_SERVICE,
)


@pytest.mark.parametrize(
    ("fahrenheit", "option", "expected"),
    [(True, "-5°F", -5), (False, "-5°C", -9), (False, "0°C", 0), (False, "5°C", 9)],
)
def test_sourdough_offset_is_converted_as_a_difference(fahrenheit, option, expected):
    service = {
        "serviceId": "offset",
        "serviceType": TEMPERATURE_SERVICE,
        "domainType": "cloud.smarthq.domain.offset",
        "serviceDeviceType": "cloud.smarthq.device.sourdoughstarter",
        "supportedCommands": [CMD_TEMPERATURE_SET],
        "state": {"fahrenheit": 0, "celsius": 0},
        "config": {"fahrenheitMinimum": -10, "fahrenheitMaximum": 10, "celsiusMinimum": -5, "celsiusMaximum": 5},
    }
    entry = MagicMock(entry_id="test-entry")
    client = AsyncMock()
    hass = MagicMock()
    hass.data = {DOMAIN: {"test-entry": {
        "client": client,
        "temp_unit_cache": {"device": fahrenheit},
        "coordinator": MagicMock(data={"device": {"item": {"services": [service]}}}),
        "store": {"device": {"snapshot": {"services": {"offset": {**service, **service["state"]}}}}},
    }}}
    entities = []
    asyncio.run(async_setup_entry(hass, entry, lambda added, **kwargs: entities.extend(added)))
    assert len(entities) == 1
    select = entities[0]
    assert select.options[0] == ("-10°F" if fahrenheit else "-5°C")
    assert select.options[-1] == ("10°F" if fahrenheit else "5°C")
    assert select.current_option == ("0°F" if fahrenheit else "0°C")
    select.schedule_update_ha_state = MagicMock()
    asyncio.run(select.async_select_option(option))
    client.async_send_service_command.assert_awaited_once()
    assert client.async_send_service_command.await_args.kwargs["command_params"] == {"fahrenheit": expected}


def test_sourdough_modes_use_reported_options():
    services = [
        {
            "serviceId": domain,
            "serviceType": MODE_SERVICE,
            "domainType": f"cloud.smarthq.domain.{domain}",
            "supportedCommands": [CMD_MODE_SET],
            "config": {"supportedModes": [f"cloud.smarthq.type.mode.{mode}" for mode in modes]},
        }
        for domain, modes in (
            ("temperatureunits", ("fahrenheit", "celsius")),
            ("volume", ("off", "low", "medium", "high")),
            ("brightness", ("low", "medium", "high")),
        )
    ]
    entry = MagicMock(entry_id="test-entry")
    hass = MagicMock()
    hass.data = {DOMAIN: {"test-entry": {
        "client": AsyncMock(),
        "coordinator": MagicMock(data={"device": {"item": {"services": services}}}),
        "store": {},
    }}}
    entities = []
    asyncio.run(async_setup_entry(hass, entry, lambda added, **kwargs: entities.extend(added)))
    assert {entity.name: entity.options for entity in entities} == {
        "Temperature Units": ["Fahrenheit", "Celsius"],
        "Volume": ["Off", "Low", "Medium", "High"],
        "Brightness": ["Low", "Medium", "High"],
    }


def test_absolute_temperature_setpoint_still_uses_absolute_conversion():
    service = {
        "serviceId": "target",
        "serviceType": TEMPERATURE_SERVICE,
        "domainType": "cloud.smarthq.domain.target",
        "supportedCommands": [CMD_TEMPERATURE_SET],
        "state": {"fahrenheit": 32},
        "config": {"fahrenheitMinimum": 0, "fahrenheitMaximum": 100},
    }
    entry = MagicMock(entry_id="test-entry")
    client = AsyncMock()
    hass = MagicMock()
    hass.data = {DOMAIN: {"test-entry": {
        "client": client,
        "temp_unit_cache": {"device": False},
        "coordinator": MagicMock(data={"device": {"item": {"services": [service]}}}),
        "store": {"device": {"snapshot": {"services": {"target": {**service, **service["state"]}}}}},
    }}}
    entities = []
    asyncio.run(async_setup_entry(hass, entry, lambda added, **kwargs: entities.extend(added)))
    select = entities[0]
    assert select.options[0] == "-18°C"
    assert select.current_option == "0°C"
    select.schedule_update_ha_state = MagicMock()
    asyncio.run(select.async_select_option("0°C"))
    assert client.async_send_service_command.await_args.kwargs["command_params"] == {"fahrenheit": 32}
