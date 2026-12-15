"""Climate and water heater temperatures through the native_* members."""

import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from homeassistant.setup import async_setup_component
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from pytest_homeassistant_custom_component.common import setup_test_component_platform

from custom_components.smarthq.climate import SmartHQThermostatClimate
from custom_components.smarthq.const import DOMAIN
from custom_components.smarthq.service_registry import TEMPERATURE_SERVICE
from custom_components.smarthq.water_heater import SmartHQWaterHeater

REPO_ROOT = Path(__file__).resolve().parents[3]


def _entry() -> MagicMock:
    entry = MagicMock()
    entry.entry_id = "test-entry"
    return entry


def test_import_reports_no_deprecated_temperature_members() -> None:
    code = (
        "import logging; logging.basicConfig(level=logging.WARNING); "
        "import custom_components.smarthq.climate, custom_components.smarthq.water_heater"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=REPO_ROOT, capture_output=True, text=True, check=True
    )
    assert "deprecated" not in result.stderr


async def test_climate_state_reports_current_and_target_temperature(hass) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM
    hass.data[DOMAIN] = {"test-entry": {"store": {"test-device": {"snapshot": {"services": {
        "test-thermostat": {"on": True, "mode": "cloud.smarthq.type.thermostatmode.cool", "coolFahrenheit": 72},
        "indoor": {
            "serviceType": TEMPERATURE_SERVICE,
            "domainType": "cloud.smarthq.domain.indoor.ambient",
            "fahrenheit": 73,
        },
    }}}}}}
    entity = SmartHQThermostatClimate(
        hass=hass,
        entry=_entry(),
        client=AsyncMock(),
        device_id="test-device",
        service_id="test-thermostat",
        dev_name="Test AC",
        svc_config={"supportedModes": ["cloud.smarthq.type.thermostatmode.cool"]},
        unique_id="test-climate",
    )
    setup_test_component_platform(hass, "climate", [entity])
    assert await async_setup_component(hass, "climate", {"climate": {"platform": "test"}})
    await hass.async_block_till_done()

    state = hass.states.get(entity.entity_id)
    assert state.attributes["current_temperature"] == 73
    assert state.attributes["temperature"] == 72


async def test_water_heater_state_reports_target_temperature(hass) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM
    hass.data[DOMAIN] = {"test-entry": {"store": {"test-device": {"snapshot": {"services": {
        "heater": {"mode": "cloud.smarthq.type.waterheatermode.hybrid", "setpointFahrenheit": 120},
    }}}}}}
    entity = SmartHQWaterHeater(
        hass=hass,
        entry=_entry(),
        client=AsyncMock(),
        device_id="test-device",
        service_id="heater",
        dev_name="Test",
        svc_config={},
        unique_id="test-water-heater",
    )
    setup_test_component_platform(hass, "water_heater", [entity])
    assert await async_setup_component(hass, "water_heater", {"water_heater": {"platform": "test"}})
    await hass.async_block_till_done()

    state = hass.states.get(entity.entity_id)
    assert state.attributes["temperature"] == 120
    assert state.attributes["current_temperature"] is None
