"""Tests for SmartHQ application credentials and OAuth implementation setup."""

import json
import pathlib
import string

from homeassistant import config_entries
from homeassistant.components.application_credentials import (
    ClientCredential,
    _async_integration_config,
    async_import_client_credential,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers.config_entry_oauth2_flow import (
    AUTH_CALLBACK_PATH,
    MY_AUTH_CALLBACK_PATH,
)
from homeassistant.setup import async_setup_component

from custom_components.smarthq.application_credentials import (
    DEVELOPER_PORTAL_URL,
    async_get_authorization_server,
    async_get_description_placeholders,
)
from custom_components.smarthq.const import DOMAIN, OAUTH2_AUTHORIZE, OAUTH2_TOKEN

COMPONENT_DIR = pathlib.Path(__file__).resolve().parent.parent


async def test_authorization_server(hass: HomeAssistant) -> None:
    """SmartHQ exposes its SmartHQ OAuth2 authorize and token endpoints."""
    server = await async_get_authorization_server(hass)
    assert server.authorize_url == OAUTH2_AUTHORIZE
    assert server.token_url == OAUTH2_TOKEN


async def test_description_placeholders_with_my_component(hass: HomeAssistant) -> None:
    """When My Home Assistant is loaded, redirect_url uses my.home-assistant.io."""
    hass.config.components.add("my")
    placeholders = await async_get_description_placeholders(hass)
    assert placeholders == {
        "developer_portal_url": DEVELOPER_PORTAL_URL,
        "redirect_url": MY_AUTH_CALLBACK_PATH,
    }


async def test_description_placeholders_without_my_uses_external_url(
    hass: HomeAssistant,
) -> None:
    """Without `my`, redirect_url builds from external_url without duplicate slashes."""
    assert "my" not in hass.config.components
    hass.config.external_url = "https://ha.example.com/"
    placeholders = await async_get_description_placeholders(hass)
    assert placeholders == {
        "developer_portal_url": DEVELOPER_PORTAL_URL,
        "redirect_url": f"https://ha.example.com{AUTH_CALLBACK_PATH}",
    }


async def test_description_placeholders_without_my_or_external_url(
    hass: HomeAssistant,
) -> None:
    """Without `my` or `external_url`, redirect_url falls back to a clear placeholder."""
    assert "my" not in hass.config.components
    hass.config.external_url = None
    placeholders = await async_get_description_placeholders(hass)
    assert placeholders == {
        "developer_portal_url": DEVELOPER_PORTAL_URL,
        "redirect_url": f"https://YOUR_DOMAIN:PORT{AUTH_CALLBACK_PATH}",
    }


async def test_application_credentials_description_matches_placeholders(
    hass: HomeAssistant,
) -> None:
    """HA loads SmartHQ's placeholders and every translation placeholder resolves cleanly."""
    hass.config.components.add("my")
    config = await _async_integration_config(hass, DOMAIN)
    placeholders = config["description_placeholders"]
    assert placeholders == {
        "developer_portal_url": DEVELOPER_PORTAL_URL,
        "redirect_url": MY_AUTH_CALLBACK_PATH,
    }

    formatter = string.Formatter()
    for rel_path in ("strings.json", "translations/en.json"):
        data = json.loads((COMPONENT_DIR / rel_path).read_text(encoding="utf-8"))
        desc = data["application_credentials"]["description"]
        field_names = {
            field_name
            for _, field_name, _, _ in formatter.parse(desc)
            if field_name is not None
        }
        assert field_names == set(placeholders)
        rendered = desc.format(**placeholders)
        assert DEVELOPER_PORTAL_URL in rendered
        assert MY_AUTH_CALLBACK_PATH in rendered


async def test_no_placeholder_oauth_implementation_registered(
    hass: HomeAssistant,
) -> None:
    """Setting up smarthq must not register a dummy YOUR_CLIENT_ID implementation.

    With zero application credentials, starting the config flow must abort with
    missing_credentials so HA opens the Add Application Credentials dialog.
    With one credential, HA skips pick_implementation and goes straight to OAuth.
    """
    assert await async_setup_component(hass, "application_credentials", {})
    assert await async_setup_component(hass, DOMAIN, {})

    assert await config_entry_oauth2_flow.async_get_implementations(hass, DOMAIN) == {}

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "missing_credentials"

    await async_import_client_credential(
        hass, DOMAIN, ClientCredential("real-client-id", "real-client-secret"), "my-app"
    )
    implementations = await config_entry_oauth2_flow.async_get_implementations(
        hass, DOMAIN
    )
    assert list(implementations) == ["my-app"]
