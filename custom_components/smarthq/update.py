"""Firmware updates for the Sourdough Sidekick."""

from __future__ import annotations

from homeassistant.components.update import UpdateDeviceClass, UpdateEntity, UpdateEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DEFAULT_NAME, DOMAIN, MANUFACTURER
from .dispatcher import SIGNAL_DEVICE_UPDATED
from .service_registry import CMD_FIRMWARE_UPGRADE, FIRMWARE_SERVICE, make_unique_id


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback,
) -> None:
    """Discover the Sidekick's appliance firmware, excluding Wi-Fi firmware."""
    bucket = hass.data[DOMAIN][entry.entry_id]
    coordinator = bucket.get("coordinator")
    entities: list[SmartHQFirmwareUpdate] = []
    for device_id, device in (coordinator.data or {}).items() if coordinator else ():
        item = device.get("item") or {}
        if (item.get("deviceType") or (device.get("info") or {}).get("deviceType")) != (
            "cloud.smarthq.device.sourdoughstarter"
        ):
            continue
        for service in item.get("services") or []:
            if (
                service.get("serviceType") == FIRMWARE_SERVICE
                and service.get("serviceDeviceType") == "cloud.smarthq.device.appliance"
                and (service_id := service.get("serviceId") or service.get("id"))
            ):
                entities.append(SmartHQFirmwareUpdate(hass, entry, device_id, service_id, service))
    if entities:
        async_add_entities(entities)


class SmartHQFirmwareUpdate(UpdateEntity):
    """Report only firmware versions actually supplied by SmartHQ."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_name = "Appliance Firmware"
    _attr_device_class = UpdateDeviceClass.FIRMWARE

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, device_id: str, service_id: str, service: dict,
    ) -> None:
        self.hass = hass
        self._entry = entry
        self._device_id = device_id
        self._service_id = service_id
        self._service = service
        self._attr_unique_id = make_unique_id(device_id, service_id, "firmware_update")

    def _device(self) -> dict:
        return (self.hass.data[DOMAIN][self._entry.entry_id].get("store") or {}).get(self._device_id) or {}

    def _state(self) -> dict:
        return ((self._device().get("snapshot") or {}).get("services") or {}).get(self._service_id) or {}

    @property
    def installed_version(self) -> str | None:
        return self._state().get("versionCurrent") or None

    @property
    def latest_version(self) -> str | None:
        return self._state().get("versionAvailable") or None

    @property
    def available(self) -> bool:
        return bool(self._state())

    def _can_install(self) -> bool:
        presence = (self._device().get("presence") or {}).get("presence")
        return (
            CMD_FIRMWARE_UPGRADE in (self._service.get("supportedCommands") or [])
            and self._state().get("disabled") is False
            and presence != "OFFLINE"
        )

    @property
    def supported_features(self) -> UpdateEntityFeature:
        return UpdateEntityFeature.INSTALL if self._can_install() else UpdateEntityFeature(0)

    async def async_install(self, version: str | None, backup: bool, **kwargs) -> None:
        if not self._can_install():
            raise HomeAssistantError("Firmware upgrade is unavailable")
        if backup:
            raise HomeAssistantError("Firmware backups are not supported")
        if version is not None and version != self.latest_version:
            raise HomeAssistantError("Installing a specific firmware version is not supported")
        client = self.hass.data[DOMAIN][self._entry.entry_id].get("client")
        if not client:
            raise HomeAssistantError("SmartHQ client is not available")
        await client.async_send_service_command(
            device_id=self._device_id,
            service=self._service,
            command_type=CMD_FIRMWARE_UPGRADE,
            command_params={},
        )

    @property
    def extra_state_attributes(self) -> dict:
        return {"upgrade_status": self._state().get("upgradeStatus")}

    @property
    def device_info(self) -> dict:
        info = self._device().get("info") or {}
        return {
            "identifiers": {(DOMAIN, self._device_id)},
            "manufacturer": MANUFACTURER,
            "name": info.get("nickname") or info.get("name") or DEFAULT_NAME,
            "model": info.get("model") or info.get("deviceType") or "",
            "sw_version": self.installed_version or info.get("firmwareRevision") or None,
        }

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id), self._signal_update,
            )
        )
        self._signal_update()

    @callback
    def _signal_update(self) -> None:
        version = self.installed_version
        if version:
            info = self._device().get("info")
            if info is not None:
                info["firmwareRevision"] = version
            if self.device_entry and self.device_entry.sw_version != version:
                dr.async_get(self.hass).async_update_device(self.device_entry.id, sw_version=version)
        self.async_write_ha_state()
