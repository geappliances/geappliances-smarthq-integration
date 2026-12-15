"""Tests for exposing SmartHQ entities to Assist without overriding user choices."""

from homeassistant.components.homeassistant.exposed_entities import (
    async_expose_entity,
    async_get_entity_settings,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.smarthq.const import DOMAIN
from custom_components.smarthq.llm_messaging import async_expose_entry_entities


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
