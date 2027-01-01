"""Tests for the assistant conveniences: exposure, agent setup and Telegram replies."""

from unittest.mock import patch

import pytest
import voluptuous as vol
from homeassistant.components.homeassistant.exposed_entities import (
    async_expose_entity,
    async_get_entity_settings,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service

from custom_components.smarthq.const import DOMAIN, LLM_API_ID
from custom_components.smarthq.llm_messaging import (
    SmartHQTelegramBridge,
    async_enable_smarthq_api_on_agent,
    async_expose_entry_entities,
)


def _exposed(hass: HomeAssistant, entity_id: str) -> bool | None:
    return async_get_entity_settings(hass, entity_id).get("conversation", {}).get("should_expose")


async def test_expose_keeps_explicit_choices_and_skips_disabled(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "homeassistant", {})
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)

    def add(object_id: str, **kwargs) -> str:
        return registry.async_get_or_create(
            "sensor", DOMAIN, object_id, config_entry=entry, suggested_object_id=object_id, **kwargs
        ).entity_id

    new = add("new")
    hidden = add("hidden")
    shown = add("shown")
    disabled = add("disabled", disabled_by=er.RegistryEntryDisabler.USER)
    async_expose_entity(hass, "conversation", hidden, False)
    async_expose_entity(hass, "conversation", shown, True)

    assert async_expose_entry_entities(hass, entry.entry_id) == 1
    assert _exposed(hass, new) is True
    assert _exposed(hass, hidden) is False
    assert _exposed(hass, shown) is True
    assert _exposed(hass, disabled) is None

    # A second setup (restart or reload) changes nothing.
    assert async_expose_entry_entities(hass, entry.entry_id) == 0
    assert _exposed(hass, hidden) is False


async def test_telegram_reply_uses_chat_id(hass: HomeAssistant) -> None:
    """Replies address the chat the way Home Assistant 2026.12 requires."""
    schema = vol.Schema(
        {vol.Required("chat_id"): int, vol.Required("message"): str, vol.Optional("parse_mode"): str}
    )
    calls = async_mock_service(hass, "telegram_bot", "send_message", schema=schema)
    bridge = SmartHQTelegramBridge(hass, "conversation.agent", {42})
    bridge.async_start()
    with patch.object(bridge, "_async_converse", return_value="Hello"):
        hass.bus.async_fire("telegram_text", {"chat_id": 42, "text": "hi"})
        hass.bus.async_fire("telegram_text", {"chat_id": 7, "text": "hi"})
        await hass.async_block_till_done()
    bridge.async_stop()
    assert [dict(call.data) for call in calls] == [{"chat_id": 42, "message": "Hello", "parse_mode": "plain_text"}]


@pytest.mark.parametrize("configured", ["assist", ["assist"]])
async def test_enable_api_keeps_configured_apis(hass: HomeAssistant, configured) -> None:
    entry = MockConfigEntry(
        domain="test_agent",
        subentries_data=[
            {"data": {"llm_hass_api": configured}, "subentry_type": "conversation", "title": "A", "unique_id": None}
        ],
    )
    entry.add_to_hass(hass)
    sub_id = next(iter(entry.subentries))
    agent = er.async_get(hass).async_get_or_create(
        "conversation", "test_agent", "a", config_entry=entry, config_subentry_id=sub_id
    )
    assert async_enable_smarthq_api_on_agent(hass, agent.entity_id) is True
    assert entry.subentries[sub_id].data["llm_hass_api"] == ["assist", LLM_API_ID]
    assert async_enable_smarthq_api_on_agent(hass, agent.entity_id) is False
