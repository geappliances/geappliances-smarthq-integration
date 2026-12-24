"""Application credentials platform for SmartHQ."""

from __future__ import annotations

from homeassistant.components.application_credentials import AuthorizationServer
from homeassistant.core import HomeAssistant
from homeassistant.helpers.config_entry_oauth2_flow import (
    AUTH_CALLBACK_PATH,
    MY_AUTH_CALLBACK_PATH,
)

from .const import OAUTH2_AUTHORIZE, OAUTH2_TOKEN

DEVELOPER_PORTAL_URL = "https://developer.smarthq.com"


async def async_get_authorization_server(hass: HomeAssistant) -> AuthorizationServer:
    """Expose SmartHQ OAuth2 endpoints to HA (Application Credentials)."""
    return AuthorizationServer(
        authorize_url=OAUTH2_AUTHORIZE,
        token_url=OAUTH2_TOKEN,
    )


async def async_get_description_placeholders(hass: HomeAssistant) -> dict[str, str]:
    """Return description placeholders for the Application Credentials dialog."""
    if "my" in hass.config.components:
        redirect_url = MY_AUTH_CALLBACK_PATH
    else:
        ha_host = (hass.config.external_url or "https://YOUR_DOMAIN:PORT").rstrip("/")
        redirect_url = f"{ha_host}{AUTH_CALLBACK_PATH}"
    return {
        "developer_portal_url": DEVELOPER_PORTAL_URL,
        "redirect_url": redirect_url,
    }
