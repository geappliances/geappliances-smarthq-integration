"""Tests for Sidekick firmware installation."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components.update import UpdateEntityFeature
from homeassistant.exceptions import HomeAssistantError

from custom_components.smarthq.const import DOMAIN
from custom_components.smarthq.service_registry import CMD_FIRMWARE_UPGRADE
from custom_components.smarthq.update import SmartHQFirmwareUpdate


def _entity(*, disabled=False, presence="ONLINE", commands=None, client=None):
    service = {"supportedCommands": [CMD_FIRMWARE_UPGRADE] if commands is None else commands}
    entry = MagicMock(entry_id="entry")
    hass = MagicMock()
    state = {"versionCurrent": "1", "versionAvailable": "2"}
    if disabled is not None:
        state["disabled"] = disabled
    hass.data = {DOMAIN: {"entry": {
        "client": client,
        "store": {"device": {
            "presence": {"presence": presence},
            "snapshot": {"services": {"firmware": state}},
        }},
    }}}
    return SmartHQFirmwareUpdate(hass, entry, "device", "firmware", service)


@pytest.mark.parametrize(
    "kwargs",
    [{"disabled": True}, {"disabled": None}, {"presence": "OFFLINE"}, {"commands": []}],
)
def test_install_unavailable_when_not_permitted(kwargs):
    client = AsyncMock()
    entity = _entity(client=client, **kwargs)
    assert entity.supported_features == 0
    with pytest.raises(HomeAssistantError, match="unavailable"):
        asyncio.run(entity.async_install(None, False))
    client.async_send_service_command.assert_not_awaited()


def test_install_rejects_unsupported_backup_and_specific_version():
    client = AsyncMock()
    entity = _entity(client=client)
    assert entity.supported_features == UpdateEntityFeature.INSTALL
    with pytest.raises(HomeAssistantError, match="backup"):
        asyncio.run(entity.async_install(None, True))
    with pytest.raises(HomeAssistantError, match="specific"):
        asyncio.run(entity.async_install("3", False))
    client.async_send_service_command.assert_not_awaited()


def test_install_reports_missing_client_and_command_failure():
    with pytest.raises(HomeAssistantError, match="client"):
        asyncio.run(_entity().async_install(None, False))
    client = AsyncMock()
    client.async_send_service_command.side_effect = RuntimeError("upgrade failed")
    with pytest.raises(RuntimeError, match="upgrade failed"):
        asyncio.run(_entity(client=client).async_install(None, False))
