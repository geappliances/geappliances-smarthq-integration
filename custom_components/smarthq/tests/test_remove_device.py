"""Tests for removing devices that left the SmartHQ account."""

from unittest.mock import MagicMock

from custom_components.smarthq import async_remove_config_entry_device
from custom_components.smarthq.const import DOMAIN


def _hass(store_ids: list[str], coordinator_ids: list[str]) -> MagicMock:
    hass = MagicMock()
    coordinator = MagicMock()
    coordinator.data = {did: {} for did in coordinator_ids}
    hass.data = {DOMAIN: {"entry": {
        "store": {did: {} for did in store_ids},
        "coordinator": coordinator,
    }}}
    return hass


def _entry(entry_id: str = "entry") -> MagicMock:
    entry = MagicMock()
    entry.entry_id = entry_id
    return entry


def _device(device_id: str) -> MagicMock:
    device = MagicMock()
    device.identifiers = {(DOMAIN, device_id)}
    return device


async def test_reported_device_cannot_be_removed() -> None:
    hass = _hass(["fridge"], ["fridge"])
    assert await async_remove_config_entry_device(hass, _entry(), _device("fridge")) is False


async def test_device_reported_only_by_coordinator_cannot_be_removed() -> None:
    hass = _hass([], ["fridge"])
    assert await async_remove_config_entry_device(hass, _entry(), _device("fridge")) is False


async def test_device_gone_from_account_can_be_removed() -> None:
    hass = _hass(["opal"], ["opal"])
    assert await async_remove_config_entry_device(hass, _entry(), _device("old-icemaker")) is True


async def test_nothing_removable_without_a_device_list() -> None:
    assert await async_remove_config_entry_device(_hass([], []), _entry(), _device("x")) is False
    assert await async_remove_config_entry_device(_hass(["a"], ["a"]), _entry("other"), _device("x")) is False
