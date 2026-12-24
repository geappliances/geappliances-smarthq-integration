"""Select platform for SmartHQ integration.

Entity registration is driven entirely by coordinator.data[device_id]["item"]["services"].
Live state is read from the WebSocket snapshot store.

Service → entity mapping:
  mode + CMD_MODE_SET + domain NOT in SWITCH_MODE_DOMAINS  → SmartHQModeSelect
  cooking.mode.v1                                           → SmartHQCookingModeSelect
  coffeebrewer.v1 / .v2                                     → SmartHQCoffeeBrewerSelect (×3)
"""
from __future__ import annotations

import logging
import math
from typing import Any, Dict, List, Optional

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, MANUFACTURER, DEFAULT_NAME, sdev_prefix, strip_device_name, domain_words
from .dispatcher import SIGNAL_DEVICE_UPDATED, SIGNAL_COOK_MODE_CHANGED
from .service_registry import (
    MODE_SERVICE,
    COOKING_MODE_SERVICE,
    COFFEEBREWER_V1_SERVICE,
    COFFEEBREWER_V2_SERVICE,
    LAUNDRY_MODE_SERVICE,
    TEMPERATURE_SERVICE,
    INTEGER_SERVICE,
    CMD_TEMPERATURE_SET,
    CMD_INTEGER_SET,
    DISHWASHER_MODE_V1_SERVICE,
    FLEXDISPENSE_SERVICE,
    STAINREMOVAL_SERVICE,
    REMOTECYCLESELECTION_SERVICE,
    DISHDRAWER_MODE_LEGACY_SERVICE,
    DISHWASHER_CUSTOM_CYCLE_SERVICE,
    DISHWASHER_FAVORITES_V1_SERVICE,
    WATERHEATER_SERVICE,
    CMD_WATERHEATER_SET,
    CMD_MODE_SET,
    CMD_LAUNDRY_MODE_SET,
    CMD_DISHWASHER_MODE_SET,
    CMD_FLEXDISPENSE_MODE_SET,
    CMD_STAINREMOVAL_MODE_SET,
    CMD_REMOTECYCLESELECTION_SET,
    CMD_DISHDRAWER_MODE_LEGACY_SET,
    CMD_DISHWASHER_CUSTOM_CYCLE_SET,
    CMD_DISHWASHER_FAVORITES_V1_SET,
    SWITCH_MODE_DOMAINS,
    READONLY_MODE_DOMAINS,
    COOKING_PARAM_SUPPORTED,
    make_unique_id,
    is_cooking_mode_domain,
    get_service_mapping,
    is_platform_mapped,
)

_LOGGER = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data-driven generic mode select specs
# (serviceType, required_command, label, uid_suffix)
# All create SmartHQGenericModeSelect with the given command_type.
# ---------------------------------------------------------------------------
from dataclasses import dataclass as _dc

@_dc
class _GMS:
    stype: str
    cmd: str
    label: str
    uid: str


_GENERIC_MODE_SELECT_SPECS: list[_GMS] = [
    _GMS(FLEXDISPENSE_SERVICE,          CMD_FLEXDISPENSE_MODE_SET,    "",             "flexdispense_mode"),
    _GMS(STAINREMOVAL_SERVICE,          CMD_STAINREMOVAL_MODE_SET,    "Stain Removal","stain_removal_mode"),
    _GMS(REMOTECYCLESELECTION_SERVICE,  CMD_REMOTECYCLESELECTION_SET, "Remote Cycle", "remote_cycle_select"),
    _GMS(DISHWASHER_CUSTOM_CYCLE_SERVICE, CMD_DISHWASHER_CUSTOM_CYCLE_SET, "Custom Cycle", "dw_custom_cycle"),
]
# label="" means: derive from domainType at runtime
_GENERIC_MODE_SELECT_BY_STYPE: dict[str, _GMS] = {s.stype: s for s in _GENERIC_MODE_SELECT_SPECS}


# ---------------------------------------------------------------------------
# Store helpers
# ---------------------------------------------------------------------------

def _bucket(hass, entry):
    return hass.data.get(DOMAIN, {}).get(entry.entry_id) or {}

def _store(hass, entry):
    return _bucket(hass, entry).get("store") or {}


# ---------------------------------------------------------------------------
# Coffee Brewer live-state reconciliation (#61)
#
# Pending selections made via the coffee_* selects are stored locally and only
# sent on the next Brew Start (#52). If the user changes a value directly on
# the machine afterwards, that local copy goes stale and would silently
# override the machine's new value when Start is pressed. Each pending key
# records the live value it was set against ("<key>_baseline"); if the live
# value has since moved on, the stale pending entry is dropped so the button
# falls back to the device's current value instead.
# ---------------------------------------------------------------------------

_COFFEE_LIVE_KEYS: dict[str, tuple[str, ...]] = {
    "strength": ("strength",),
    "temperature_f": ("temperatureFahrenheit",),
    "bloom": ("bloomDwellTimeSeconds", "bloomPumpRunTimeSeconds"),
    "grind": ("grindTimeDelta",),
}


def _coffee_live_value(settings: dict, live: dict, key: str) -> Any:
    """Return the live device value corresponding to a pending settings key."""
    if key == "size_value":
        mode = settings.get("size_mode", "carafe")
        live_key = "volumeCarafe" if mode == "carafe" else "volumeSingle"
        return live.get(live_key)
    for live_key in _COFFEE_LIVE_KEYS.get(key, ()):
        if live_key in live:
            return live.get(live_key)
    return None


def _reconcile_coffee_settings(settings: dict, live: dict) -> None:
    """Drop pending coffee-brewer selections superseded by a live device change."""
    for key in (*_COFFEE_LIVE_KEYS, "size_value"):
        if key not in settings:
            continue
        live_value = _coffee_live_value(settings, live, key)
        baseline = settings.get(f"{key}_baseline")
        if live_value is not None and live_value != baseline:
            settings.pop(key, None)
            settings.pop(f"{key}_baseline", None)
            if key == "size_value":
                settings.pop("size_kind", None)
                settings.pop("size_units", None)


def _dev_payload(hass, entry, device_id):
    return _store(hass, entry).get(device_id) or {}

def _snapshot_for(hass, entry, device_id):
    return _dev_payload(hass, entry, device_id).get("snapshot") or {}

def _device_info_for(hass, entry, device_id):
    info = _dev_payload(hass, entry, device_id).get("info") or {}
    name = info.get("nickname") or info.get("name") or DEFAULT_NAME
    model = info.get("model") or info.get("deviceType") or ""
    sw_version = info.get("firmwareRevision") or ""
    return {
        "identifiers": {(DOMAIN, device_id)},
        "manufacturer": MANUFACTURER,
        "name": name,
        "model": model,
        "sw_version": sw_version,
    }


def _pretty(tok: str) -> str:
    """Convert a SmartHQ token tail to a human-readable name."""
    return tok.split(".")[-1].replace("_", " ").replace("-", " ").title()


# ---------------------------------------------------------------------------
# Platform setup
# ---------------------------------------------------------------------------

async def async_setup_entry(hass, entry, async_add_entities):
    """Set up SmartHQ select entities from coordinator service definitions."""
    bucket = _bucket(hass, entry)
    coordinator = bucket.get("coordinator")
    client = bucket.get("client")

    if not coordinator or not coordinator.data:
        _LOGGER.warning("[SELECT] Coordinator data not available yet")
        return

    entities: List[SelectEntity] = []

    for device_id, device_item in coordinator.data.items():
        item = device_item.get("item") or {}
        services_list = item.get("services") or []
        if not isinstance(services_list, list):
            continue

        info = device_item.get("info") or {}
        dev_name = info.get("nickname") or info.get("name") or DEFAULT_NAME

        # Track cooking.mode.v1 services grouped by device for virtual aggregation
        cooking_mode_svcs: List[dict] = []
        # Track laundry.mode.v1 services for aggregation into one select per device
        laundry_mode_svcs: List[dict] = []
        # Track dishwasher.mode.v1 services for aggregation into one cycle select
        dishwasher_mode_svcs: List[dict] = []
        # Track dishdrawer.mode.legacy services for aggregation
        dishdrawer_mode_legacy_svcs: List[dict] = []

        # Pre-scan: find the Keep Warm (Auto Warm) integer service for this device.
        # This is the integer service with domain cooking.warm.auto on device.smoker;
        # it stores the total keep-warm duration in minutes.
        warm_auto_svc: dict | None = next(
            (
                s for s in services_list
                if isinstance(s, dict)
                and s.get("serviceType") == INTEGER_SERVICE
                and "warm.auto" in (s.get("domainType") or "")
                and "device.smoker" in (s.get("serviceDeviceType") or "")
                and CMD_INTEGER_SET in (s.get("supportedCommands") or [])
            ),
            None,
        )

        for svc in services_list:
            if not isinstance(svc, dict):
                continue

            stype = svc.get("serviceType") or ""
            dom = svc.get("domainType") or ""
            service_id = svc.get("id") or svc.get("serviceId") or ""
            cmds = svc.get("supportedCommands") or []
            cfg = svc.get("config") or {}

            # ── Allowlist check ──
            if get_service_mapping(stype) is None:
                _LOGGER.debug("[SELECT] Skipping unmapped serviceType=%s", stype)
                continue
            if not is_platform_mapped(stype, "select"):
                continue

            # ── temperature setpoint select (small integer range) ─────────────
            # When fahrenheitMaximum - fahrenheitMinimum <= 30, expose as a
            # stepped select instead of a free-form number input.
            # (Fresh Food: 34-42°F, Freezer: -6-5°F  →  select)
            # (Hot Water: 90-185°F, Oven: 150-500°F  →  number in number.py)
            if stype == TEMPERATURE_SERVICE and CMD_TEMPERATURE_SET in cmds:
                # All writable temperature services are exposed as select entities.
                # The app UI always uses a stepped integer list (API min/max);
                # a free-form number input is never shown regardless of range.
                min_f = float(cfg.get("fahrenheitMinimum") or cfg.get("fahrenheitMin") or 32)
                max_f = float(cfg.get("fahrenheitMaximum") or cfg.get("fahrenheitMax") or 500)
                _sdev = svc.get("serviceDeviceType") or ""
                _base = cfg.get("label") or dom.split(".")[-1].replace("_", " ").title()
                _prefix = sdev_prefix(_sdev)
                label = f"{_prefix} {_base}".strip() if _prefix else _base
                # warm.auto temperature → fixed label + only active in Warm mode
                warm_mode_only = "warm.auto" in dom
                if warm_mode_only:
                    label = "Keep Warm Temperature"
                # early.temperature (Early Alert threshold) → diagnostic, disabled by default
                _disabled_by_default = "early.temperature" in dom
                if _disabled_by_default:
                    label = "Early Alert Temperature"
                entities.append(SmartHQTemperatureSetpointSelect(
                    hass=hass, entry=entry, client=client,
                    device_id=device_id, service_id=service_id,
                    dev_name=dev_name, label=label,
                    min_f=min_f, max_f=max_f,
                    unique_id=make_unique_id(device_id, service_id, "temp_setpoint_select"),
                    warm_mode_only=warm_mode_only,
                    disabled_by_default=_disabled_by_default,
                ))

            # ── standard mode select ────────────────────────────────────────
            elif stype == MODE_SERVICE and CMD_MODE_SET in cmds:
                if dom in SWITCH_MODE_DOMAINS:
                    continue  # handled by switch.py
                if dom in READONLY_MODE_DOMAINS:
                    continue  # read-only, skip
                entities.append(SmartHQModeSelect(
                    hass=hass, entry=entry, client=client,
                    device_id=device_id, service_id=service_id,
                    dev_name=dev_name, dom=dom, cfg=cfg,
                    unique_id=make_unique_id(device_id, service_id, "mode_select"),
                    sdev=svc.get("serviceDeviceType") or "",
                ))

            # ── integer time selects ────────────────────────────────────────
            # Any writable integer measured in hours or minutes → stepped select.
            # warm.auto + device.smoker is pre-handled in the cooking_mode
            # aggregation block below (AutoWarmHoursSelect + MinutesSelect).
            elif stype == INTEGER_SERVICE and CMD_INTEGER_SET in cmds:
                int_units = cfg.get("integerUnits") or ""
                if "minute" not in int_units and "hour" not in int_units:
                    continue  # non-time integers stay in number.py
                # Skip warm.auto+smoker: handled by cooking-mode aggregation
                if "warm.auto" in dom and "device.smoker" in (svc.get("serviceDeviceType") or ""):
                    continue
                _sdev = svc.get("serviceDeviceType") or ""
                _base = cfg.get("label") or dom.split(".")[-1].replace("_", " ").title()
                if "early" in dom and "time" in dom:
                    _base = "Early Alert Time"
                elif "warm.auto" in dom:
                    _base = "Keep Warm Notification"
                _prefix = sdev_prefix(_sdev)
                label = f"{_prefix} {_base}".strip() if _prefix else _base
                svc_min = int(cfg.get("minimum") or 0)
                svc_max = int(cfg.get("maximum") or 60)
                # disabled by default if not shown in the app
                _dis = "early" in dom or "warm.auto" in dom
                if "hour" in int_units:
                    # Single hours-only select (e.g. warm.auto device.notice: 0–3 h)
                    entities.append(SmartHQIntegerTimeSingleSelect(
                        hass=hass, entry=entry, client=client,
                        device_id=device_id, service_id=service_id,
                        dev_name=dev_name, label=label,
                        svc_min=svc_min, svc_max=svc_max,
                        unit="h", step=1,
                        unique_id=make_unique_id(device_id, service_id, "int_time_h"),
                        disabled_by_default=_dis,
                    ))
                elif svc_max <= 60:
                    # Single minutes-only select (range fits in one hour)
                    entities.append(SmartHQIntegerTimeSingleSelect(
                        hass=hass, entry=entry, client=client,
                        device_id=device_id, service_id=service_id,
                        dev_name=dev_name, label=label,
                        svc_min=svc_min, svc_max=svc_max,
                        unit="min", step=5,
                        unique_id=make_unique_id(device_id, service_id, "int_time_min"),
                        disabled_by_default=_dis,
                    ))
                else:
                    # Hours + minutes pair (total minutes, range > 60 min)
                    entities.append(SmartHQIntegerTimeSplitHoursSelect(
                        hass=hass, entry=entry, client=client,
                        device_id=device_id, service_id=service_id,
                        dev_name=dev_name, label=f"{label} Hours",
                        svc_min=svc_min, svc_max=svc_max,
                        unique_id=make_unique_id(device_id, service_id, "int_time_split_h"),
                        disabled_by_default=_dis,
                    ))
                    entities.append(SmartHQIntegerTimeSplitMinutesSelect(
                        hass=hass, entry=entry, client=client,
                        device_id=device_id, service_id=service_id,
                        dev_name=dev_name, label=f"{label} Minutes",
                        svc_min=svc_min, svc_max=svc_max,
                        unique_id=make_unique_id(device_id, service_id, "int_time_split_min"),
                        disabled_by_default=_dis,
                    ))

            # ── cooking mode (collect for aggregation) ──────────────────────
            elif stype == COOKING_MODE_SERVICE:
                cooking_mode_svcs.append(svc)

            # ── coffee brewer selects ───────────────────────────────────────
            # strength/size/temperature always exist; bloom/grind are only
            # added when the device's config declares them supported (#52).
            elif stype in (COFFEEBREWER_V1_SERVICE, COFFEEBREWER_V2_SERVICE):
                select_types = ["strength", "size", "temperature"]
                carafe_supported = cfg.get("volumeCarafeSupported") in COOKING_PARAM_SUPPORTED
                single_supported = cfg.get("volumeSingleSupported") in COOKING_PARAM_SUPPORTED
                if carafe_supported and single_supported:
                    select_types.append("size_mode")
                if cfg.get("bloomDwellTimeSupported") in COOKING_PARAM_SUPPORTED:
                    select_types.append("bloom")
                elif cfg.get("bloomPumpRunTimeSupported") in COOKING_PARAM_SUPPORTED:
                    select_types.append("bloom")
                if cfg.get("grindTimeDeltaSupported") in COOKING_PARAM_SUPPORTED:
                    select_types.append("grind")
                for select_type in select_types:
                    entities.append(SmartHQCoffeeBrewerSelect(
                        hass=hass, entry=entry,
                        device_id=device_id, service_id=service_id,
                        dev_name=dev_name, select_type=select_type, cfg=cfg,
                        unique_id=make_unique_id(device_id, service_id, f"coffee_{select_type}"),
                    ))

            # ── laundry mode select ───────────────────────────────────────
            elif stype == LAUNDRY_MODE_SERVICE and CMD_LAUNDRY_MODE_SET in cmds:
                laundry_mode_svcs.append(svc)

            # ── dishwasher mode select (collect for aggregation) ──────────────
            elif stype == DISHWASHER_MODE_V1_SERVICE and CMD_DISHWASHER_MODE_SET in cmds:
                dishwasher_mode_svcs.append(svc)

            # ── dishdrawer.mode.legacy (collect for aggregation) ──────────────
            elif stype == DISHDRAWER_MODE_LEGACY_SERVICE and CMD_DISHDRAWER_MODE_LEGACY_SET in cmds:
                dishdrawer_mode_legacy_svcs.append(svc)

            # ── water heater capacity select (Normal/High/X-High tank size) ──
            elif stype == WATERHEATER_SERVICE and CMD_WATERHEATER_SET in cmds:
                if cfg.get("supportedCapacities"):
                    entities.append(SmartHQWaterHeaterCapacitySelect(
                        hass=hass, entry=entry, client=client,
                        device_id=device_id, service_id=service_id,
                        dev_name=dev_name, cfg=cfg,
                        unique_id=make_unique_id(device_id, service_id, "waterheater_capacity"),
                    ))

            # ── dishwasher.favorites.v1 select ────────────────────────────────
            elif stype == DISHWASHER_FAVORITES_V1_SERVICE and CMD_DISHWASHER_FAVORITES_V1_SET in cmds:
                entities.append(SmartHQDishwasherFavoritesSelect(
                    hass=hass, entry=entry, client=client,
                    device_id=device_id, service_id=service_id,
                    dev_name=dev_name, cfg=cfg,
                    unique_id=make_unique_id(device_id, service_id, "dw_favorites"),
                ))

            # ── standard generic mode selects (data-driven) ───────────────────
            elif stype in _GENERIC_MODE_SELECT_BY_STYPE:
                spec = _GENERIC_MODE_SELECT_BY_STYPE[stype]
                if spec.cmd in cmds:
                    label = spec.label if spec.label else dom.split(".")[-1].replace("_", " ").title()
                    entities.append(SmartHQGenericModeSelect(
                        hass=hass, entry=entry, client=client,
                        device_id=device_id, service_id=service_id,
                        dev_name=dev_name, label=label,
                        command_type=spec.cmd,
                        cfg=cfg,
                        unique_id=make_unique_id(device_id, service_id, spec.uid),
                    ))

        # ── aggregate cooking.mode.v1 services → single cooking mode select ─
        if cooking_mode_svcs:
            # Use the first service id as the representative; collect all cooking domains
            # Covers Smoker (cooking.food.*), Toaster Oven (cooking.bake, cooking.airfry…),
            # Oven (cooking.bake, cooking.broil…) and Microwave (cooking.bake.auto.*).
            food_svcs = [
                s for s in cooking_mode_svcs
                if is_cooking_mode_domain(s.get("domainType") or "")
            ]
            if food_svcs:
                rep = food_svcs[0]
                rep_id = rep.get("id") or rep.get("serviceId") or ""
                all_domains = [s.get("domainType") or "" for s in food_svcs]
                _LOGGER.info(
                    "[COOK_MODE_DOMAINS] device=%s total_cooking_svcs=%d food_svcs=%d domains=%s",
                    device_id[:8], len(cooking_mode_svcs), len(food_svcs),
                    [d.split(".")[-1] for d in all_domains],
                )
                entities.append(SmartHQCookingModeSelect(
                    hass=hass, entry=entry, client=client,
                    device_id=device_id, service_id=rep_id,
                    dev_name=dev_name, all_domains=all_domains,
                    cooking_svcs=food_svcs,
                    unique_id=make_unique_id(device_id, rep_id, "cooking_mode"),
                ))
                # Cook Target Method select (Probe Temp / Time Based)
                # Only create for devices that support probe temperature (e.g. Smoker).
                # Toaster Oven and Oven only use Time Based — no probe select needed.
                has_probe = any(
                    (s.get("config") or {}).get("probeTemperatureSupported")
                    in ("cloud.smarthq.type.parameter.required",
                        "cloud.smarthq.type.parameter.optional",
                        "cloud.smarthq.type.parameter.defaulted")
                    for s in food_svcs
                )
                if has_probe:
                    entities.append(SmartHQCookTargetMethodSelect(
                        hass=hass, entry=entry,
                        device_id=device_id, dev_name=dev_name,
                        unique_id=make_unique_id(device_id, device_id, "cook_target_method"),
                    ))

                # ── Cooking Temp select (cavity temperature) ──────────────────
                # Created for ANY cooking device that supports cavityTemperature
                # (Smoker, Toaster Oven, Oven, etc.).
                # ProbeTargetSelect is smoker-only (has_probe).
                has_cavity_temp = any(
                    (s.get("config") or {}).get("cavityTemperatureSupported")
                    in ("cloud.smarthq.type.parameter.required",
                        "cloud.smarthq.type.parameter.optional",
                        "cloud.smarthq.type.parameter.defaulted")
                    for s in food_svcs
                )
                if has_cavity_temp:
                    _cavity_min_f = min(
                        (float((s.get("config") or {}).get("cavityTemperatureFahrenheitMinimum", 100))
                         for s in food_svcs
                         if (s.get("config") or {}).get("cavityTemperatureFahrenheitMinimum")),
                        default=100.0,
                    )
                    _cavity_max_f = max(
                        (float((s.get("config") or {}).get("cavityTemperatureFahrenheitMaximum", 300))
                         for s in food_svcs
                         if (s.get("config") or {}).get("cavityTemperatureFahrenheitMaximum")),
                        default=300.0,
                    )
                    entities.append(SmartHQSmokerTempSelect(
                        hass=hass, entry=entry,
                        device_id=device_id, dev_name=dev_name,
                        unique_id=make_unique_id(device_id, device_id, "smoker_temp"),
                        min_f=_cavity_min_f, max_f=_cavity_max_f,
                        is_smoker=has_probe,
                        cooking_svcs=food_svcs,
                    ))
                if has_probe:
                    _probe_min_f = min(
                        (float((s.get("config") or {}).get("probeTemperatureFahrenheitMinimum", 100))
                         for s in food_svcs
                         if (s.get("config") or {}).get("probeTemperatureFahrenheitMinimum")),
                        default=100.0,
                    )
                    _probe_max_f = max(
                        (float((s.get("config") or {}).get("probeTemperatureFahrenheitMaximum", 210))
                         for s in food_svcs
                         if (s.get("config") or {}).get("probeTemperatureFahrenheitMaximum")),
                        default=210.0,
                    )
                    entities.append(SmartHQProbeTargetSelect(
                        hass=hass, entry=entry,
                        device_id=device_id, dev_name=dev_name,
                        unique_id=make_unique_id(device_id, device_id, "probe_target"),
                        min_f=_probe_min_f, max_f=_probe_max_f,
                    ))

                # ── Mode-specific parameter selects ──────────────────────────
                # Doneness Level select: created once per device if ANY mode supports it.
                # The select auto-hides/shows options based on the currently pending mode.
                has_doneness = any(
                    (s.get("config") or {}).get("donenessLevelSupported")
                    in ("cloud.smarthq.type.parameter.required",
                        "cloud.smarthq.type.parameter.optional",
                        "cloud.smarthq.type.parameter.defaulted")
                    for s in food_svcs
                )
                if has_doneness:
                    entities.append(SmartHQCookDonenessSelect(
                        hass=hass, entry=entry,
                        device_id=device_id, dev_name=dev_name,
                        cooking_svcs=food_svcs,
                        unique_id=make_unique_id(device_id, device_id, "cook_doneness"),
                    ))

                # Cook Option select (freshness, pizza type…)
                has_option = any(
                    (s.get("config") or {}).get("optionsSupported")
                    in ("cloud.smarthq.type.parameter.required",
                        "cloud.smarthq.type.parameter.optional",
                        "cloud.smarthq.type.parameter.defaulted")
                    for s in food_svcs
                )
                if has_option:
                    entities.append(SmartHQCookOptionSelect(
                        hass=hass, entry=entry,
                        device_id=device_id, dev_name=dev_name,
                        cooking_svcs=food_svcs,
                        unique_id=make_unique_id(device_id, device_id, "cook_option"),
                    ))

                # Numeric Option select (toast/bagel count, pizza size…)
                has_numeric = any(
                    (s.get("config") or {}).get("numericOptionSupported")
                    in ("cloud.smarthq.type.parameter.required",
                        "cloud.smarthq.type.parameter.optional",
                        "cloud.smarthq.type.parameter.defaulted")
                    and "smoke" not in (s.get("config") or {}).get("numericOptionUnits", "").lower()
                    for s in food_svcs
                )
                if has_numeric:
                    entities.append(SmartHQCookNumericOptionSelect(
                        hass=hass, entry=entry,
                        device_id=device_id, dev_name=dev_name,
                        cooking_svcs=food_svcs,
                        unique_id=make_unique_id(device_id, device_id, "cook_numeric_option"),
                    ))

                # Smoke Level select (0–5 integer, smoke units) — Smoker only
                has_smoke = any(
                    (s.get("config") or {}).get("numericOptionSupported")
                    in ("cloud.smarthq.type.parameter.required",
                        "cloud.smarthq.type.parameter.optional",
                        "cloud.smarthq.type.parameter.defaulted")
                    and "smoke" in (s.get("config") or {}).get("numericOptionUnits", "").lower()
                    for s in food_svcs
                )
                if has_smoke:
                    entities.append(SmartHQSmokeLevelSelect(
                        hass=hass, entry=entry,
                        device_id=device_id, dev_name=dev_name,
                        cooking_svcs=food_svcs,
                        unique_id=make_unique_id(device_id, device_id, "smoke_level_select"),
                    ))

                # ── Cook Time Hours + Minutes selects ─────────────────────────
                # Replaces SmartHQCookTimeNumber. Active only when Cook Target
                # Method = Time Based (not probe-based).
                has_cook_time = any(
                    (s.get("config") or {}).get("cookTimeSupported") in COOKING_PARAM_SUPPORTED
                    for s in food_svcs
                )
                if has_cook_time:
                    entities.append(SmartHQCookTimeHoursSelect(
                        hass=hass, entry=entry,
                        device_id=device_id, dev_name=dev_name,
                        cooking_svcs=food_svcs,
                        unique_id=make_unique_id(device_id, device_id, "cook_time_h"),
                    ))
                    entities.append(SmartHQCookTimeMinutesSelect(
                        hass=hass, entry=entry,
                        device_id=device_id, dev_name=dev_name,
                        cooking_svcs=food_svcs,
                        unique_id=make_unique_id(device_id, device_id, "cook_time_min"),
                    ))

                # ── Keep Warm Time Hours + Minutes selects ────────────────────
                # Replaces SmartHQAutoWarmHoursNumber + SmartHQAutoWarmMinutesNumber.
                # Available only when Cook Mode = Warm.
                if warm_auto_svc:
                    warm_svc_id = warm_auto_svc.get("serviceId") or warm_auto_svc.get("id") or ""
                    warm_cfg = warm_auto_svc.get("config") or {}
                    warm_max_min = int(warm_cfg.get("maximum") or 1440)
                    entities.append(SmartHQAutoWarmHoursSelect(
                        hass=hass, entry=entry,
                        device_id=device_id, service_id=warm_svc_id,
                        dev_name=dev_name, max_minutes=warm_max_min,
                        unique_id=make_unique_id(device_id, warm_svc_id, "auto_warm_h"),
                    ))
                    entities.append(SmartHQAutoWarmMinutesSelect(
                        hass=hass, entry=entry,
                        device_id=device_id, service_id=warm_svc_id,
                        dev_name=dev_name,
                        unique_id=make_unique_id(device_id, warm_svc_id, "auto_warm_min"),
                    ))

        # ── aggregate laundry.mode.v1 → one select per device ───────────────────────
        if laundry_mode_svcs:
            rep = laundry_mode_svcs[0]
            rep_id = rep.get("id") or rep.get("serviceId") or ""
            rep_dom = rep.get("domainType") or ""
            rep_cfg = rep.get("config") or {}
            entities.append(SmartHQLaundryModeSelect(
                hass=hass, entry=entry, client=client,
                device_id=device_id, service_id=rep_id,
                dev_name=dev_name, dom=rep_dom, cfg=rep_cfg,
                unique_id=make_unique_id(device_id, rep_id, "laundry_mode"),
                all_svcs=laundry_mode_svcs,
            ))

        # ── aggregate dishwasher.mode.v1 → one cycle select per device ─────────
        if dishwasher_mode_svcs:
            entities.append(SmartHQDishwasherModeSelect(
                hass=hass, entry=entry, client=client,
                device_id=device_id, dev_name=dev_name,
                all_svcs=dishwasher_mode_svcs,
                unique_id=make_unique_id(device_id, device_id, "dishwasher_mode"),
            ))

        # ── aggregate dishdrawer.mode.legacy → cycle select + option select ──
        if dishdrawer_mode_legacy_svcs:
            rep = dishdrawer_mode_legacy_svcs[0]
            rep_id = rep.get("id") or rep.get("serviceId") or ""
            # Cycle select: domains are the cycle options
            entities.append(SmartHQDishdrawerModeLegacyCycleSelect(
                hass=hass, entry=entry, client=client,
                device_id=device_id, dev_name=dev_name,
                all_svcs=dishdrawer_mode_legacy_svcs,
                unique_id=make_unique_id(device_id, rep_id, "dishdrawer_cycle"),
            ))
            # Option select: per-representative service (option list from config)
            entities.append(SmartHQDishdrawerModeLegacyOptionSelect(
                hass=hass, entry=entry, client=client,
                device_id=device_id, service_id=rep_id,
                dev_name=dev_name,
                all_svcs=dishdrawer_mode_legacy_svcs,
                cfg=rep.get("config") or {},
                unique_id=make_unique_id(device_id, rep_id, "dishdrawer_option"),
            ))

    _LOGGER.info("[SELECT] Registering %d select entities", len(entities))
    if entities:
        async_add_entities(entities, update_before_add=False)


# ---------------------------------------------------------------------------
# Entity classes
# ---------------------------------------------------------------------------

class SmartHQModeSelect(SelectEntity):
    """Select entity for a standard mode service."""

    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(self, hass, entry, client, device_id, service_id,
                 dev_name, dom, cfg, unique_id, sdev: str = "",
                 disabled_by_default: bool = False):
        self.hass = hass
        self._entry = entry
        self._client = client
        self._device_id = device_id
        self._service_id = service_id
        self._attr_unique_id = unique_id
        self._dom = dom  # store for temperatureunits detection
        self._sdev = sdev

        # Label from domain tail, with optional serviceDeviceType prefix
        dom_tail = domain_words(dom.split(".")[-1]) if dom else "Mode"
        _prefix = sdev_prefix(sdev)
        label = f"{_prefix} {dom_tail}".strip() if _prefix else dom_tail
        self._attr_name = strip_device_name(dev_name, label)
        self._attr_icon = None

        if disabled_by_default:
            self._attr_entity_registry_enabled_default = False
            self._attr_entity_category = EntityCategory.DIAGNOSTIC

        # Build initial options from coordinator config
        self._mode_tokens: List[str] = []
        self._token_to_name: Dict[str, str] = {}
        self._name_to_token: Dict[str, str] = {}
        self._build_options_from_cfg(cfg)

    @staticmethod
    def _extract_mode_tokens(cfg: dict) -> List[str]:
        modes = cfg.get("supportedModes") or []
        tokens: List[str] = []
        for m in modes:
            if isinstance(m, str):
                tokens.append(m)
            elif isinstance(m, dict) and "token" in m:
                tokens.append(str(m["token"]))
        return tokens

    def _is_convertible_drawer_selection(self) -> bool:
        """Return True when this select chooses a convertible drawer mode.

        The drawer mode-selection service has serviceDeviceType ending in
        'convertibledrawer' (no '.modeN' suffix), while per-mode preset
        temperature services have '...convertibledrawer.modeN'.
        """
        sdev = (self._sdev or "").lower()
        if "convertibledrawer" not in sdev:
            return False
        return not sdev.split(".")[-1].startswith("mode")

    def _find_convertible_drawer_mode_services(
        self, tail: str
    ) -> tuple[dict, dict]:
        """Find (coordinator_svc, snapshot_svc) for convertibledrawer.<tail>."""
        exact_sdev = f"{self._sdev.lower()}.{tail}" if self._sdev else ""
        snap_services = _snapshot_for(self.hass, self._entry, self._device_id).get("services") or {}

        def _match_rank(svc: dict) -> int:
            if not isinstance(svc, dict) or svc.get("serviceType") != TEMPERATURE_SERVICE:
                return 0
            svc_sdev = (svc.get("serviceDeviceType") or "").lower()
            if exact_sdev and svc_sdev == exact_sdev:
                return 2
            if "convertibledrawer" in svc_sdev and svc_sdev.split(".")[-1] == tail:
                return 1
            return 0

        coord_svc: dict = {}
        best_rank = 0
        bucket = _bucket(self.hass, self._entry)
        coordinator = bucket.get("coordinator")
        if coordinator and coordinator.data:
            dev_data = coordinator.data.get(self._device_id) or {}
            for svc in (dev_data.get("item") or {}).get("services") or []:
                rank = _match_rank(svc)
                if rank > best_rank:
                    best_rank = rank
                    coord_svc = svc
                    if rank == 2:
                        break

        snap_svc: dict = {}
        if coord_svc:
            sid = coord_svc.get("id") or coord_svc.get("serviceId") or ""
            if sid and isinstance(snap_services.get(sid), dict):
                snap_svc = snap_services[sid]

        if not snap_svc:
            best_snap_rank = 0
            for svc in snap_services.values():
                rank = _match_rank(svc)
                if rank > best_snap_rank:
                    best_snap_rank = rank
                    snap_svc = svc
                    if rank == 2:
                        break

        return coord_svc, snap_svc

    def _get_convertible_drawer_mode_info(
        self, mode_token: str
    ) -> tuple[Optional[str], Optional[str]]:
        """Return (preset_label, formatted_temp) from the matching modeN service."""
        tail = mode_token.split(".")[-1].lower()
        if not (tail.startswith("mode") and tail[4:].isdigit()):
            return None, None

        coord_svc, snap_svc = self._find_convertible_drawer_mode_services(tail)
        if not coord_svc and not snap_svc:
            return None, None

        snap_cfg = snap_svc.get("config") or {}
        coord_cfg = coord_svc.get("config") or {}
        raw_label = snap_cfg.get("label") or coord_cfg.get("label")
        preset_label: Optional[str] = None
        if isinstance(raw_label, str):
            cleaned = raw_label.strip()
            if cleaned and cleaned.lower() != "not used":
                preset_label = cleaned

        coord_state = coord_svc.get("state") or {}
        raw_f = next(
            (
                val
                for val in (
                    snap_svc.get("fahrenheit"),
                    coord_state.get("fahrenheit"),
                    snap_cfg.get("fahrenheitDefault"),
                    coord_cfg.get("fahrenheitDefault"),
                )
                if val is not None
            ),
            None,
        )
        raw_c = next(
            (
                val
                for val in (
                    snap_svc.get("celsiusConverted"),
                    snap_svc.get("celsius"),
                    coord_state.get("celsiusConverted"),
                    coord_state.get("celsius"),
                    snap_cfg.get("celsiusDefaultConverted"),
                    coord_cfg.get("celsiusDefaultConverted"),
                )
                if val is not None
            ),
            None,
        )

        from .sensor import _device_temp_is_f

        is_f = _device_temp_is_f(self.hass, self._entry, self._device_id)
        temp_str: Optional[str] = None
        try:
            if is_f:
                if raw_f is not None:
                    temp_str = f"{round(float(raw_f))}°F"
                elif raw_c is not None:
                    temp_str = f"{round(float(raw_c) * 9 / 5 + 32)}°F"
            else:
                if raw_f is not None:
                    temp_str = f"{round((float(raw_f) - 32) * 5 / 9)}°C"
                elif raw_c is not None:
                    temp_str = f"{round(float(raw_c))}°C"
        except (TypeError, ValueError):
            temp_str = None

        return preset_label, temp_str

    def _rebuild_options(self) -> None:
        if not self._is_convertible_drawer_selection():
            self._token_to_name = {t: _pretty(t) for t in self._mode_tokens}
            self._name_to_token = {v: k for k, v in self._token_to_name.items()}
            self._attr_options = list(self._name_to_token.keys())
            return

        raw_names: list[tuple[str, str]] = []
        for token in self._mode_tokens:
            preset_label, temp_str = self._get_convertible_drawer_mode_info(token)
            base = preset_label or _pretty(token)
            display = f"{base} ({temp_str})" if temp_str and temp_str not in base else base
            raw_names.append((token, display))

        counts: Dict[str, int] = {}
        for _, display in raw_names:
            counts[display] = counts.get(display, 0) + 1

        token_to_name: Dict[str, str] = {}
        used_names: set[str] = {display for _, display in raw_names if counts[display] == 1}
        for token, display in raw_names:
            if counts[display] > 1:
                candidate = f"{_pretty(token)}: {display}"
                if candidate in used_names:
                    candidate = token
            else:
                candidate = display
            token_to_name[token] = candidate
            used_names.add(candidate)

        self._token_to_name = token_to_name
        self._name_to_token = {v: k for k, v in self._token_to_name.items()}
        self._attr_options = list(self._name_to_token.keys())

    def _build_options_from_cfg(self, cfg: dict) -> None:
        self._mode_tokens = self._extract_mode_tokens(cfg)
        self._rebuild_options()

    def _refresh_options_from_snapshot(self) -> None:
        """Update options from live WS snapshot (overrides coordinator config)."""
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        svc = (snap.get("services") or {}).get(self._service_id) or {}
        cfg = svc.get("config") or {}
        tokens = self._extract_mode_tokens(cfg)
        if tokens:
            self._mode_tokens = tokens
            self._rebuild_options()
        elif self._is_convertible_drawer_selection():
            self._rebuild_options()

    @property
    def current_option(self) -> Optional[str]:
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        svc = (snap.get("services") or {}).get(self._service_id) or {}
        token = svc.get("mode")
        if token is None:
            return None
        return self._token_to_name.get(str(token)) or _pretty(str(token))

    @property
    def available(self) -> bool:
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        svc = (snap.get("services") or {}).get(self._service_id) or {}
        if svc.get("disabled"):
            return False
        dev_data = _dev_payload(self.hass, self._entry, self._device_id)
        return (dev_data.get("presence") or {}).get("presence") == "ONLINE"

    @property
    def device_info(self):
        return _device_info_for(self.hass, self._entry, self._device_id)

    async def async_select_option(self, option: str) -> None:
        token = self._name_to_token.get(option) or (option if "." in option else None)
        if self._client and token:
            await self._client.async_set_mode(self._device_id, self._service_id, token)
        # If this is the temperatureunits select, update the temp_unit_cache
        # immediately so all temperature entities re-render with the new unit
        # without waiting for the WS confirmation round-trip.
        if "temperatureunits" in (self._dom or "").lower():
            # Must access hass.data directly (not via `or {}`) to actually persist
            domain_data = self.hass.data.setdefault(DOMAIN, {})
            entry_data = domain_data.setdefault(self._entry.entry_id, {})
            cache = entry_data.setdefault("temp_unit_cache", {})
            cache[self._device_id] = "fahrenheit" in (token or "").lower()
            async_dispatcher_send(
                self.hass,
                SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id),
            )
        self.schedule_update_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id),
                self._signal_update,
            )
        )
        self._signal_update()

    @callback
    def _signal_update(self) -> None:
        self._refresh_options_from_snapshot()
        self.async_write_ha_state()


# ---------------------------------------------------------------------------
# Water heater capacity select (Normal / High / X-High tank size)
# ---------------------------------------------------------------------------
_WH_CAPACITY_PRETTY: Dict[str, str] = {
    "cloud.smarthq.type.waterheatercapacity.normal": "Normal",
    "cloud.smarthq.type.waterheatercapacity.high": "High",
    "cloud.smarthq.type.waterheatercapacity.extrahigh": "X-High",
    "cloud.smarthq.type.waterheatercapacity.unknown": "Unknown",
}


class SmartHQWaterHeaterCapacitySelect(SelectEntity):
    """Select entity for waterheater.v1 tank capacity (Normal/High/X-High).

    NOTE: The SmartHQ v2 spec documents this "capacity" state/config on the
    waterheater.v1 service (config.supportedCapacities, state.capacity,
    command.waterheater.v1.set{capacity}), but this entity has not yet been
    verified against a real hybrid water heater. If you have one of these
    appliances, please try it out and let us know (via the GitHub issue)
    whether the options list and the set command behave as expected!
    """

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, hass, entry, client, device_id, service_id,
                 dev_name, cfg, unique_id):
        self.hass = hass
        self._entry = entry
        self._client = client
        self._device_id = device_id
        self._service_id = service_id
        self._attr_unique_id = unique_id
        self._attr_name = f"{dev_name} Capacity"

        self._token_to_name: Dict[str, str] = {}
        self._name_to_token: Dict[str, str] = {}
        self._build_options_from_cfg(cfg)

    def _build_options_from_cfg(self, cfg: dict) -> None:
        capacities = cfg.get("supportedCapacities") or []
        tokens = [c for c in capacities if isinstance(c, str)]
        self._token_to_name = {t: _WH_CAPACITY_PRETTY.get(t, _pretty(t)) for t in tokens}
        self._name_to_token = {v: k for k, v in self._token_to_name.items()}
        self._attr_options = list(self._name_to_token.keys())

    @property
    def current_option(self) -> Optional[str]:
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        svc = (snap.get("services") or {}).get(self._service_id) or {}
        token = svc.get("capacity")
        if token is None:
            return None
        return self._token_to_name.get(str(token)) or _WH_CAPACITY_PRETTY.get(str(token)) or _pretty(str(token))

    @property
    def available(self) -> bool:
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        svc = (snap.get("services") or {}).get(self._service_id) or {}
        if svc.get("disabled"):
            return False
        dev_data = _dev_payload(self.hass, self._entry, self._device_id)
        return (dev_data.get("presence") or {}).get("presence") == "ONLINE"

    @property
    def device_info(self):
        return _device_info_for(self.hass, self._entry, self._device_id)

    async def async_select_option(self, option: str) -> None:
        token = self._name_to_token.get(option)
        if self._client and token:
            await self._client.async_set_waterheater(
                self._device_id, self._service_id, capacity=token
            )
        self.schedule_update_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id),
                self._signal_update,
            )
        )
        self._signal_update()

    @callback
    def _signal_update(self) -> None:
        self.async_write_ha_state()


# ---------------------------------------------------------------------------
# App-level hardcoded defaults for cooking modes where state={} in API.
# Temperatures in °F (API uses Fahrenheit).  Times in minutes.
# ---------------------------------------------------------------------------
_COOKING_MODE_APP_DEFAULTS: Dict[str, Dict] = {
    # domain suffix → defaults
    "cooking.airfry":  {"temp_f": 401, "time_min": 20},   # 205°C / 20 min
    "cooking.bake":    {"temp_f": 347, "time_min": 10},   # 175°C / 10 min
    "cooking.roast":   {"temp_f": 347, "time_min": 50},   # 175°C / 50 min
    "cooking.reheat":  {"temp_f": 311, "time_min": 61},   # 155°C / 61 min
    "cooking.warm":    {"temp_f": 176, "time_min": 58},   # 80°C  / 58 min
    "cooking.cake":    {"temp_f": 347, "time_min": 20},   # 175°C / 20 min (app default)
    # Cookie: API temp (360°F/180°C) is kept; option=frozen, time=16 min (frozen default)
    "cooking.cookie":  {"time_min": 16, "cook_option": "frozen"},
    # Pizza: API option/doneness kept; size=1 (Small/6-inch) since API returns 0 (invalid)
    "cooking.pizza":   {"numeric_option": 1},
    # Toast / Bagel: API returns numericOptionValue=0 (invalid); use app defaults
    "cooking.toast":   {"numeric_option": 6},
    "cooking.bagel":   {"numeric_option": 2},
}


def _app_defaults_for_domain(domain_token: str) -> Dict:
    """Return app-level hardcoded defaults for a cooking domain token."""
    for suffix, defaults in _COOKING_MODE_APP_DEFAULTS.items():
        if domain_token.endswith(suffix):
            return defaults
    return {}


class SmartHQCookingModeSelect(SelectEntity):
    """Cooking Mode select entity (Brisket, Chicken, etc.).

    Aggregates multiple cooking.mode.v1 food-domain services into a single select.
    """

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_icon = "mdi:chef-hat"

    def __init__(self, hass, entry, client, device_id, service_id,
                 dev_name, all_domains, cooking_svcs, unique_id):
        self.hass = hass
        self._entry = entry
        self._client = client
        self._device_id = device_id
        self._service_id = service_id  # representative service id
        self._cooking_svcs = cooking_svcs  # list of svc dicts for all food domains
        self._attr_unique_id = unique_id
        self._attr_name = f"{dev_name} Cook Mode"

        # Build options from all_domains
        self._domain_to_name: Dict[str, str] = {d: _pretty(d) for d in all_domains if d}
        # Smoker-specific label overrides: cooking.warm → "Keep Warm"
        # (Smoker has cooking.food.* domains; other devices with cooking.warm
        #  e.g. Toaster Oven keep the generic "Warm" label)
        _is_smoker = any("cooking.food." in d for d in all_domains if d)
        if _is_smoker and any(d.endswith("cooking.warm") for d in all_domains if d):
            for d in list(self._domain_to_name):
                if d.endswith("cooking.warm"):
                    self._domain_to_name[d] = "Keep Warm"
        self._name_to_domain: Dict[str, str] = {v: k for k, v in self._domain_to_name.items()}
        self._attr_options = list(self._name_to_domain.keys())

    def _current_domain(self) -> Optional[str]:
        """Read current active mode from cooking.state.v1 WS snapshot."""
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        for st in (snap.get("services") or {}).values():
            if not isinstance(st, dict):
                continue
            if st.get("serviceType") == "cloud.smarthq.service.cooking.state.v1":
                return str(st.get("mode") or "")
        # Fallback: representative service mode
        svc = (snap.get("services") or {}).get(self._service_id) or {}
        return str(svc.get("mode") or "") or None

    @property
    def current_option(self) -> Optional[str]:
        # Pending selection takes priority
        bucket = _bucket(self.hass, self._entry)
        pending = (bucket.get("pending_cook_modes") or {}).get(self._device_id) or {}
        if pending.get("mode_token"):
            tok = pending["mode_token"]
            return self._domain_to_name.get(tok) or _pretty(tok)
        dom = self._current_domain()
        if dom:
            return self._domain_to_name.get(dom) or _pretty(dom)
        return None

    @property
    def available(self) -> bool:
        """Always available so the user can pre-select a cook mode while the
        device is off.  The select remains visible regardless of runStatus /
        cookingStatus; the device itself will reject the start command if it
        is not ready."""
        return bool(self._cooking_svcs)

    @property
    def device_info(self):
        return _device_info_for(self.hass, self._entry, self._device_id)

    async def async_select_option(self, option: str) -> None:
        """Store selection as pending — sent when user presses the start button.

        Also auto-populates default temp / time / doneness / option / numeric
        values from the service's state (API defaults) so the user immediately
        sees sensible values without having to touch every number/select.
        """
        token = self._name_to_domain.get(option) or (option if "." in option else None)
        if not token:
            return

        bucket = _bucket(self.hass, self._entry)
        bucket.setdefault("pending_cook_modes", {})[self._device_id] = {"mode_token": token}

        # ── Auto-apply defaults from service state ──────────────────────────
        # Find the matching cooking_svc for this domain
        svc_for_token = next(
            (s for s in self._cooking_svcs if s.get("domainType") == token), None
        )
        # Reset pending entirely so stale params from a previous mode don't bleed through
        bucket.setdefault("pending_cook_params", {})[self._device_id] = {}
        pending = bucket["pending_cook_params"][self._device_id]

        if svc_for_token:
            state = svc_for_token.get("state") or {}

            # Cavity temperature default (°F)
            temp_f = state.get("cavityTemperatureFahrenheitDefault") or state.get("cavityTemperatureFahrenheit")
            if temp_f is not None:
                pending["smoker_temp_f"] = int(temp_f)

            # Cook time default (seconds → minutes)
            time_s = state.get("cookTimeInitialDefault") or state.get("cookTimeInitial")
            if time_s:
                pending["cook_time_min"] = max(1, int(time_s) // 60)

            # Doneness level default
            doneness = state.get("donenessLevel")
            if doneness:
                pending["doneness_level"] = doneness

            # Option default (cookie freshness, pizza type…)
            option_val = state.get("option")
            if option_val is not None:
                pending["cook_option"] = option_val

            # Numeric option default (pizza size, toast/bagel count…)
            numeric_val = state.get("numericOptionValueDefault")
            if numeric_val is None:
                numeric_val = state.get("numericOptionValue")
            if numeric_val is not None:
                pending["numeric_option"] = int(numeric_val)

        # ── Apply app-level hardcoded fallbacks (for modes with state={}) ──
        app_def = _app_defaults_for_domain(token)
        if app_def:
            # Temp: only override if not already set from API state
            if pending.get("smoker_temp_f") is None and "temp_f" in app_def:
                pending["smoker_temp_f"] = app_def["temp_f"]
            # Time: override if not set OR if API returned invalid value
            if "time_min" in app_def:
                if pending.get("cook_time_min") is None:
                    pending["cook_time_min"] = app_def["time_min"]
                # Also override cookie time: API has no cookTime in state, app default wins
                elif token.endswith("cooking.cookie"):
                    pending["cook_time_min"] = app_def["time_min"]
            # Cook option: only override if not already set from API state
            if pending.get("cook_option") is None and "cook_option" in app_def:
                pending["cook_option"] = app_def["cook_option"]
            # Numeric option: override if not set or invalid (0 is uninitialized sentinel)
            if "numeric_option" in app_def:
                cur = pending.get("numeric_option")
                if cur is None or cur == 0:
                    pending["numeric_option"] = app_def["numeric_option"]

        if svc_for_token or app_def:
            _LOGGER.info(
                "[COOK_MODE] Pending: %s → %s  defaults: temp=%s°F time=%smin "
                "doneness=%s option=%s numeric=%s",
                option, token,
                pending.get("smoker_temp_f"), pending.get("cook_time_min"),
                pending.get("doneness_level"), pending.get("cook_option"),
                pending.get("numeric_option"),
            )
        else:
            _LOGGER.info("[COOK_MODE] Pending selection: %s → %s", option, token)

        # Notify all param entities (time, temp, doneness, option, quantity) to
        # re-render immediately with the new defaults.
        async_dispatcher_send(
            self.hass,
            SIGNAL_COOK_MODE_CHANGED.format(device_id=self._device_id),
        )
        self.schedule_update_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id),
                self._signal_update,
            )
        )
        self._signal_update()

    @callback
    def _signal_update(self) -> None:
        self.async_write_ha_state()


# ---------------------------------------------------------------------------
# Cooking mode parameter selects
# These show/hide their options dynamically based on the currently pending mode.
# ---------------------------------------------------------------------------

class _SmartHQCookParamSelectBase(SelectEntity):
    """Base for cooking parameter selects (Doneness / Option / Numeric)."""

    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(self, hass, entry, device_id, dev_name, cooking_svcs, unique_id):
        self.hass = hass
        self._entry = entry
        self._device_id = device_id
        self._cooking_svcs = cooking_svcs  # list of svc dicts for all food domains
        self._attr_unique_id = unique_id
        self._attr_options = []

    def _pending_mode_token(self) -> str | None:
        """Return the currently pending cook mode domain token."""
        bucket = _bucket(self.hass, self._entry)
        return (bucket.get("pending_cook_modes") or {}).get(self._device_id, {}).get("mode_token")

    def _svc_for_pending(self) -> dict | None:
        """Return the cooking_svc dict for the currently pending mode, or None."""
        token = self._pending_mode_token()
        if not token:
            return None
        return next((s for s in self._cooking_svcs if s.get("domainType") == token), None)

    def _pending_params(self) -> dict:
        bucket = _bucket(self.hass, self._entry)
        return bucket.setdefault("pending_cook_params", {}).setdefault(self._device_id, {})

    @property
    def available(self) -> bool:
        """Available only when the current pending mode supports this parameter."""
        return bool(self._svc_for_pending() and self._attr_options)

    @property
    def device_info(self):
        return _device_info_for(self.hass, self._entry, self._device_id)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id),
                self._signal_update,
            )
        )
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_COOK_MODE_CHANGED.format(device_id=self._device_id),
                self._signal_update,
            )
        )
        self._signal_update()

    @callback
    def _signal_update(self) -> None:
        self.async_write_ha_state()


class SmartHQCookDonenessSelect(_SmartHQCookParamSelectBase):
    """Doneness Level select (Gooey / Normal / Crunchy, Level 1-8, etc.).

    Options are rebuilt each time the pending cook mode changes.
    """

    _attr_icon = "mdi:chef-hat"

    def __init__(self, hass, entry, device_id, dev_name, cooking_svcs, unique_id):
        super().__init__(hass, entry, device_id, dev_name, cooking_svcs, unique_id)
        self._attr_name = f"{dev_name} Doneness Level"

    def _options_for_svc(self, svc: dict) -> list[str]:
        levels = (svc.get("config") or {}).get("donenessLevelsAvailable") or []
        return [_pretty(lvl) for lvl in levels]

    @property
    def available(self) -> bool:
        svc = self._svc_for_pending()
        if not svc:
            return False
        cfg = svc.get("config") or {}
        return cfg.get("donenessLevelSupported") in (
            "cloud.smarthq.type.parameter.required",
            "cloud.smarthq.type.parameter.optional",
            "cloud.smarthq.type.parameter.defaulted",
        )

    @property
    def options(self) -> list[str]:
        svc = self._svc_for_pending()
        return self._options_for_svc(svc) if svc else []

    @property
    def current_option(self) -> str | None:
        raw = self._pending_params().get("doneness_level")
        if raw:
            return _pretty(raw)
        return None

    async def async_select_option(self, option: str) -> None:
        svc = self._svc_for_pending()
        if not svc:
            return
        levels = (svc.get("config") or {}).get("donenessLevelsAvailable") or []
        # Map display name back to token
        token = next((lvl for lvl in levels if _pretty(lvl) == option), option)
        self._pending_params()["doneness_level"] = token
        _LOGGER.info("[COOK_DONENESS] Set to %s (%s)", option, token)
        self.schedule_update_ha_state()

    @callback
    def _signal_update(self) -> None:
        self.async_write_ha_state()


class SmartHQCookOptionSelect(_SmartHQCookParamSelectBase):
    """Cook Option select (fresh / frozen / warm up for Cookie; fresh/normal etc. for Pizza)."""

    _attr_icon = "mdi:list-box-outline"

    def __init__(self, hass, entry, device_id, dev_name, cooking_svcs, unique_id):
        super().__init__(hass, entry, device_id, dev_name, cooking_svcs, unique_id)
        self._attr_name = f"{dev_name} Cook Option"

    @property
    def available(self) -> bool:
        svc = self._svc_for_pending()
        if not svc:
            return False
        cfg = svc.get("config") or {}
        return cfg.get("optionsSupported") in (
            "cloud.smarthq.type.parameter.required",
            "cloud.smarthq.type.parameter.optional",
            "cloud.smarthq.type.parameter.defaulted",
        )

    @property
    def options(self) -> list[str]:
        svc = self._svc_for_pending()
        if not svc:
            return []
        available = (svc.get("config") or {}).get("optionsAvailable") or []
        # These are plain strings like "fresh", "frozen/normal" — title-case them
        return [opt.replace("/", " / ").replace("_", " ").title() for opt in available]

    def _raw_options(self) -> list[str]:
        svc = self._svc_for_pending()
        return ((svc.get("config") or {}).get("optionsAvailable") or []) if svc else []

    @property
    def current_option(self) -> str | None:
        raw = self._pending_params().get("cook_option")
        if raw is not None:
            return raw.replace("/", " / ").replace("_", " ").title()
        return None

    async def async_select_option(self, option: str) -> None:
        # Map display name back to raw API value
        raw_opts = self._raw_options()
        display_opts = [o.replace("/", " / ").replace("_", " ").title() for o in raw_opts]
        try:
            raw = raw_opts[display_opts.index(option)]
        except (ValueError, IndexError):
            raw = option
        self._pending_params()["cook_option"] = raw
        _LOGGER.info("[COOK_OPTION] Set to %s (%s)", option, raw)
        self.schedule_update_ha_state()

    @callback
    def _signal_update(self) -> None:
        self.async_write_ha_state()


class SmartHQCookNumericOptionSelect(_SmartHQCookParamSelectBase):
    """Numeric Option select (Toast/Bagel slice count 2-6; Pizza size 1-3).

    Displays human-readable labels ("2 Slices", "Small", …) mapped to integer values.
    """

    _attr_icon = "mdi:numeric"

    # Units → label formatter
    _COUNT_LABEL = "{n} Slices"   # cloud.smarthq.type.numericoption.count
    _SIZE_LABELS = {1: "Small", 2: "Medium", 3: "Large"}  # cloud.smarthq.type.numericoption.size

    def __init__(self, hass, entry, device_id, dev_name, cooking_svcs, unique_id):
        super().__init__(hass, entry, device_id, dev_name, cooking_svcs, unique_id)
        self._attr_name = f"{dev_name} Cook Quantity"

    def _unit_type(self, svc: dict) -> str:
        units = (svc.get("config") or {}).get("numericOptionUnits") or ""
        if "count" in units:
            return "count"
        if "size" in units:
            return "size"
        return "unknown"

    def _make_options(self, svc: dict) -> list[str]:
        cfg = svc.get("config") or {}
        lo = int(cfg.get("numericOptionMinimum") or 1)
        hi = int(cfg.get("numericOptionMaximum") or 1)
        unit = self._unit_type(svc)
        if unit == "count":
            return [self._COUNT_LABEL.format(n=n) for n in range(lo, hi + 1)]
        if unit == "size":
            return [self._SIZE_LABELS.get(n, str(n)) for n in range(lo, hi + 1)]
        return [str(n) for n in range(lo, hi + 1)]

    def _value_for_label(self, svc: dict, label: str) -> int:
        cfg = svc.get("config") or {}
        lo = int(cfg.get("numericOptionMinimum") or 1)
        hi = int(cfg.get("numericOptionMaximum") or 1)
        unit = self._unit_type(svc)
        for n in range(lo, hi + 1):
            if unit == "count" and self._COUNT_LABEL.format(n=n) == label:
                return n
            if unit == "size" and self._SIZE_LABELS.get(n, str(n)) == label:
                return n
            if str(n) == label:
                return n
        return lo

    @property
    def available(self) -> bool:
        svc = self._svc_for_pending()
        if not svc:
            return False
        cfg = svc.get("config") or {}
        supported = cfg.get("numericOptionSupported") in (
            "cloud.smarthq.type.parameter.required",
            "cloud.smarthq.type.parameter.optional",
            "cloud.smarthq.type.parameter.defaulted",
        )
        not_smoke = "smoke" not in (cfg.get("numericOptionUnits") or "").lower()
        return supported and not_smoke

    @property
    def options(self) -> list[str]:
        svc = self._svc_for_pending()
        return self._make_options(svc) if svc else []

    @property
    def current_option(self) -> str | None:
        svc = self._svc_for_pending()
        if not svc:
            return None
        val = self._pending_params().get("numeric_option")
        if val is None:
            return None
        unit = self._unit_type(svc)
        if unit == "count":
            return self._COUNT_LABEL.format(n=int(val))
        if unit == "size":
            return self._SIZE_LABELS.get(int(val), str(val))
        return str(val)

    async def async_select_option(self, option: str) -> None:
        svc = self._svc_for_pending()
        if not svc:
            return
        val = self._value_for_label(svc, option)
        self._pending_params()["numeric_option"] = val
        _LOGGER.info("[COOK_NUMERIC] Set to %s (%s)", option, val)
        self.schedule_update_ha_state()

    @callback
    def _signal_update(self) -> None:
        self.async_write_ha_state()


class SmartHQSmokeLevelSelect(_SmartHQCookParamSelectBase):
    """Smoke Level select (0–5) for Smoker devices.

    Level 0 = No Smoke, 1–5 = increasing intensity.
    Stored in pending_cook_params["smoke_level"] and sent with cooking mode command.
    Available whenever a cook mode that supports smoke is pending.
    """

    _attr_icon = "mdi:smoke"

    _LEVEL_LABELS = {
        0: "0 - No Smoke",
        1: "1 - Very Light",
        2: "2 - Light",
        3: "3 - Medium",
        4: "4 - Heavy",
        5: "5 - Extra Heavy",
    }

    def __init__(self, hass, entry, device_id, dev_name, cooking_svcs, unique_id):
        super().__init__(hass, entry, device_id, dev_name, cooking_svcs, unique_id)
        self._attr_name = f"{dev_name} Smoke Level"
        self._attr_options = list(self._LEVEL_LABELS.values())

    def _svc_supports_smoke(self, svc: dict | None) -> bool:
        if not svc:
            return False
        cfg = svc.get("config") or {}
        supported = cfg.get("numericOptionSupported") in (
            "cloud.smarthq.type.parameter.required",
            "cloud.smarthq.type.parameter.optional",
            "cloud.smarthq.type.parameter.defaulted",
        )
        is_smoke = "smoke" in (cfg.get("numericOptionUnits") or "").lower()
        return supported and is_smoke

    @property
    def available(self) -> bool:
        # Available for any mode that has smoke-unit numericOption support.
        # Falls back to True if no mode is pending but the device has smoke svcs.
        token = self._pending_mode_token()
        if token:
            svc = self._svc_for_pending()
            return self._svc_supports_smoke(svc)
        # No pending mode: available if at least one food svc supports smoke
        return any(self._svc_supports_smoke(s) for s in self._cooking_svcs)

    @property
    def options(self) -> list[str]:
        return list(self._LEVEL_LABELS.values())

    @property
    def current_option(self) -> str | None:
        val = self._pending_params().get("smoke_level")
        if val is None:
            # Read from WS snapshot (active cooking session)
            snap = _snapshot_for(self.hass, self._entry, self._device_id)
            for st in (snap.get("services") or {}).values():
                if isinstance(st, dict) and "numericOptionValue" in st:
                    nv = st.get("numericOptionValue")
                    if nv is not None:
                        val = int(nv)
                        break
        if val is None:
            val = 3  # default mid-level
        return self._LEVEL_LABELS.get(int(val), str(val))

    async def async_select_option(self, option: str) -> None:
        # Reverse lookup label → integer
        val = next((k for k, v in self._LEVEL_LABELS.items() if v == option), None)
        if val is None:
            return
        self._pending_params()["smoke_level"] = val
        _LOGGER.info("[SMOKE_LEVEL] Set to %s (%s)", option, val)
        self.schedule_update_ha_state()

    @callback
    def _signal_update(self) -> None:
        self.async_write_ha_state()


class SmartHQCoffeeBrewerSelect(SelectEntity):
    """Coffee Brewer parameter select (strength / size / temperature / bloom / grind).

    Options are derived from the service's config (strengthMinimum/Maximum,
    volumeCarafe*/volumeSingle*, temperatureFahrenheit*/temperatureCelsius*,
    bloomDwellTimeSeconds*, bloomPumpRunTimeSeconds*, grindTimeDelta*) instead
    of a fixed hardcoded list, so the full device-supported range is exposed
    (see #52 -- missing Gold/Extra Bold strengths, 205°F temperature cap,
    no cup-count sizing, missing Bloom/Grind Time).

    Falls back to the previous hardcoded ranges when a device's config omits
    these fields entirely, for backward compatibility.

    Temperature is always stored internally in °C to match the API's
    temperatureCelsius start-command parameter. Size stores the raw numeric
    value plus the actual volumeUnits enum string and whether it targets
    volumeCarafe or volumeSingle, so the start button can send it back verbatim.
    """

    _attr_should_poll = False
    _attr_has_entity_name = True

    _STRENGTH_LABELS_BY_COUNT = {
        3: ["Light", "Medium", "Bold"],
        5: ["Light", "Medium", "Bold", "Gold", "Extra Bold"],
    }
    _VOLUME_UNIT_ABBR = {
        "cloud.smarthq.type.volumeunits.cups": "Cups",
        "cloud.smarthq.type.volumeunits.fluidounces": "Oz",
        "cloud.smarthq.type.volumeunits.milliliters": "mL",
    }
    _TEMP_F_RANGE_DEFAULT = list(range(185, 206, 5))

    def __init__(self, hass, entry, device_id, service_id,
                 dev_name, select_type, unique_id, cfg: Optional[dict] = None):
        self.hass = hass
        self._entry = entry
        self._device_id = device_id
        self._service_id = service_id
        self._select_type = select_type
        self._attr_unique_id = unique_id
        cfg = cfg or {}
        self._cfg = cfg

        if select_type == "strength":
            self._attr_name = f"{dev_name} Brew Strength"
            self._attr_icon = "mdi:coffee-maker"
            lo = int(cfg.get("strengthMinimum") if cfg.get("strengthMinimum") is not None else 0)
            hi = int(cfg.get("strengthMaximum") if cfg.get("strengthMaximum") is not None else 2)
            self._strength_values = list(range(lo, hi + 1))
            labels = self._STRENGTH_LABELS_BY_COUNT.get(len(self._strength_values))
            self._strength_labels = labels or [str(v) for v in self._strength_values]
            self._attr_options = self._strength_labels
            self._default = self._strength_labels[len(self._strength_labels) // 2]
        elif select_type == "size_mode":
            self._attr_name = f"{dev_name} Brew Size Mode"
            self._attr_icon = "mdi:cup-outline"
            self._size_modes = ["carafe", "single"]
            self._attr_options = ["Carafe", "Single Serve"]
            self._default = "Carafe"
        elif select_type == "size":
            self._attr_name = f"{dev_name} Brew Size"
            self._attr_icon = "mdi:cup"
            self._size_modes = []
            if cfg.get("volumeCarafeSupported") in COOKING_PARAM_SUPPORTED:
                self._size_modes.append("carafe")
            if cfg.get("volumeSingleSupported") in COOKING_PARAM_SUPPORTED:
                self._size_modes.append("single")
            if not self._size_modes:
                self._size_modes = ["carafe"]
            self._default = self._size_options(self._size_modes[0])[len(self._size_options(self._size_modes[0])) // 2]
        elif select_type == "temperature":
            self._attr_name = f"{dev_name} Brew Temperature"
            self._attr_icon = "mdi:thermometer"
            f_lo = cfg.get("temperatureFahrenheitMinimum")
            f_hi = cfg.get("temperatureFahrenheitMaximum")
            if f_lo is None or f_hi is None:
                c_lo = cfg.get("temperatureCelsiusMinimum", 85)
                c_hi = cfg.get("temperatureCelsiusMaximum", 95)
                f_lo = float(c_lo) * 9 / 5 + 32
                f_hi = float(c_hi) * 9 / 5 + 32
            first = int(math.ceil(float(f_lo) / 5) * 5)
            last = int(math.floor(float(f_hi) / 5) * 5)
            self._temp_f_values = list(range(first, last + 1, 5)) or self._TEMP_F_RANGE_DEFAULT
            self._default = self._display_temperature(self._temp_f_values[len(self._temp_f_values) // 2])
        elif select_type == "bloom":
            self._attr_name = f"{dev_name} Bloom Time"
            self._attr_icon = "mdi:timer-sand"
            mins = []
            maxes = []
            for prefix in ("bloomDwellTimeSeconds", "bloomPumpRunTimeSeconds"):
                if cfg.get(f"{prefix}Supported") in COOKING_PARAM_SUPPORTED:
                    mins.append(int(cfg.get(f"{prefix}Minimum") or 5))
                    maxes.append(int(cfg.get(f"{prefix}Maximum") or 30))
            lo = max(mins or [5])
            hi = min(maxes or [30])
            self._bloom_values = list(range(int(math.ceil(lo / 5) * 5), int(math.floor(hi / 5) * 5) + 1, 5))
            self._attr_options = ["Default"] + [f"{v}s" for v in self._bloom_values]
            self._default = "Default"
        else:  # grind
            self._attr_name = f"{dev_name} Grind Time"
            self._attr_icon = "mdi:coffee-outline"
            lo = int(cfg.get("grindTimeDeltaMinimum") or 0)
            hi = int(cfg.get("grindTimeDeltaMaximum") or 0)
            self._int_values = list(range(lo, hi + 1))
            self._attr_options = [str(v) for v in self._int_values]
            self._default = self._attr_options[len(self._attr_options) // 2] if self._attr_options else "0"

    def _is_f(self) -> bool:
        from .sensor import _device_temp_is_f
        return _device_temp_is_f(self.hass, self._entry, self._device_id)

    def _settings(self) -> dict:
        bucket = _bucket(self.hass, self._entry)
        settings = bucket.setdefault("coffee_brewer_settings", {})
        return settings.setdefault(self._device_id, {})

    def _live_state(self) -> dict:
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        return (snap.get("services") or {}).get(self._service_id) or {}

    def _size_profile(self, mode: str) -> tuple[list[float], str]:
        prefix = "volumeCarafe" if mode == "carafe" else "volumeSingle"
        minimum = self._cfg.get(f"{prefix}Minimum")
        maximum = self._cfg.get(f"{prefix}Maximum")
        if minimum is None or maximum is None:
            return [10.0, 12.0, 14.0], "cloud.smarthq.type.volumeunits.fluidounces"
        values = []
        value = float(minimum)
        while value <= float(maximum) + 1e-9:
            values.append(round(value, 1))
            value += 1.0
        return values, self._cfg.get(f"{prefix}Units") or "cloud.smarthq.type.volumeunits.fluidounces"

    def _size_options(self, mode: str) -> list[str]:
        values, units = self._size_profile(mode)
        unit = self._VOLUME_UNIT_ABBR.get(units, "")
        return [f"{value:g} {unit}".strip() for value in values]

    def _display_temperature(self, fahrenheit: int) -> str:
        if self._is_f():
            return f"{fahrenheit}°F"
        return f"{round((fahrenheit - 32) * 5 / 9)}°C"

    @property
    def options(self) -> list[str]:
        """Return temperature options in the device's current unit."""
        if self._select_type == "size_mode":
            return self._attr_options
        if self._select_type == "size":
            mode = self._settings().get("size_mode", self._size_modes[0])
            return self._size_options(mode)
        if self._select_type not in ("temperature", "bloom"):
            return self._attr_options
        if self._is_f():
            return [f"{value}°F" for value in self._temp_f_values] if self._select_type == "temperature" else self._attr_options
        return [f"{round((value - 32) * 5 / 9)}°C" for value in self._temp_f_values] if self._select_type == "temperature" else self._attr_options

    @property
    def current_option(self) -> str:
        settings = self._settings()
        live = self._live_state()
        _reconcile_coffee_settings(settings, live)
        if self._select_type == "size_mode":
            mode = settings.get("size_mode", self._size_modes[0])
            return "Single Serve" if mode == "single" else "Carafe"
        if self._select_type == "strength":
            raw = settings.get("strength")
            if raw is None:
                raw = live.get("strength")
            if raw in self._strength_values:
                return self._strength_labels[self._strength_values.index(raw)]
            return self._default
        if self._select_type == "size":
            raw = settings.get("size_value")
            mode = settings.get("size_mode", self._size_modes[0])
            if raw is None:
                raw = _coffee_live_value(settings, live, "size_value")
            values = self._size_profile(mode)[0]
            if raw is not None and raw in values:
                return self._size_options(mode)[values.index(raw)]
            return self._default
        if self._select_type == "bloom":
            raw = settings.get("bloom")
            if raw is None:
                raw = live.get("bloomDwellTimeSeconds", live.get("bloomPumpRunTimeSeconds"))
            return f"{raw}s" if raw in self._bloom_values else "Default"
        if self._select_type == "grind":
            raw = settings.get(self._select_type)
            if raw is None:
                raw = live.get("grindTimeDelta")
            if raw is not None and raw in self._int_values:
                return self._attr_options[self._int_values.index(raw)]
            return self._default
        # Stored value is always "°C" format; convert for display
        raw = settings.get("temperature_f")
        if raw is None:
            raw = live.get("temperatureFahrenheit")
        if raw not in self._temp_f_values:
            raw = self._temp_f_values[len(self._temp_f_values) // 2]
        return self._display_temperature(raw)

    @property
    def device_info(self):
        return _device_info_for(self.hass, self._entry, self._device_id)

    async def async_select_option(self, option: str) -> None:
        settings = self._settings()
        live = self._live_state()
        if self._select_type == "temperature":
            index = self.options.index(option)
            settings["temperature_f"] = self._temp_f_values[index]
            settings["temperature_f_baseline"] = live.get("temperatureFahrenheit")
        elif self._select_type == "size_mode":
            mode = "single" if option == "Single Serve" else "carafe"
            settings["size_mode"] = mode
            values, units = self._size_profile(mode)
            settings["size_value"] = values[len(values) // 2]
            settings["size_units"] = units
            settings["size_kind"] = mode
            settings["size_value_baseline"] = _coffee_live_value(settings, live, "size_value")
            async_dispatcher_send(self.hass, SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id))
        elif self._select_type == "strength":
            idx = self._strength_labels.index(option)
            settings["strength"] = self._strength_values[idx]
            settings["strength_baseline"] = live.get("strength")
        elif self._select_type == "size":
            mode = settings.get("size_mode", self._size_modes[0])
            values, units = self._size_profile(mode)
            settings["size_value"] = values[self.options.index(option)]
            settings["size_kind"] = mode
            settings["size_units"] = units
            settings["size_value_baseline"] = _coffee_live_value(settings, live, "size_value")
        elif self._select_type == "bloom":
            if option == "Default":
                settings.pop("bloom", None)
                settings.pop("bloom_baseline", None)
            else:
                settings["bloom"] = int(option[:-1])
                settings["bloom_baseline"] = live.get("bloomDwellTimeSeconds", live.get("bloomPumpRunTimeSeconds"))
        elif self._select_type == "grind":
            idx = self._attr_options.index(option)
            settings["grind"] = self._int_values[idx]
            settings["grind_baseline"] = live.get("grindTimeDelta")
        _LOGGER.info("[COFFEE] Set %s -> %s", self._select_type, option)
        self.schedule_update_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id),
                self._signal_update,
            )
        )
        self._signal_update()

    @callback
    def _signal_update(self) -> None:
        self.async_write_ha_state()


# ---------------------------------------------------------------------------
# Temperature Setpoint Select  (small integer range, e.g. Refrigerator)
# ---------------------------------------------------------------------------

class SmartHQTemperatureSetpointSelect(SelectEntity):
    """Select entity for writable temperature services with a small integer range.

    Instead of a free-form number input, this entity exposes every integer
    degree (°F or °C depending on the device's temperatureunits setting) as a
    selectable option.  The API always receives/stores Fahrenheit.

    Reads state from WS snapshot first, then coordinator.data (for devices
    with no real-time WS updates such as Refrigerators).
    """

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_icon = "mdi:thermometer"

    def __init__(self, hass, entry, client, device_id, service_id,
                 dev_name, label, min_f: float, max_f: float, unique_id,
                 warm_mode_only: bool = False, disabled_by_default: bool = False):
        self.hass = hass
        self._entry = entry
        self._client = client
        self._device_id = device_id
        self._service_id = service_id
        self._min_f = min_f
        self._max_f = max_f
        self._warm_mode_only = warm_mode_only
        self._attr_unique_id = unique_id
        self._attr_name = strip_device_name(dev_name, label)
        if disabled_by_default:
            self._attr_entity_registry_enabled_default = False
            self._attr_entity_category = EntityCategory.DIAGNOSTIC

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _is_f(self) -> bool:
        from .sensor import _device_temp_is_f
        return _device_temp_is_f(self.hass, self._entry, self._device_id)

    def _f_to_display(self, f: float) -> int:
        if self._is_f():
            return round(f)
        return round((f - 32) * 5 / 9)

    def _display_to_f(self, v: int) -> int:
        # Always send a whole-degree Fahrenheit value — the API/appliance
        # firmware expects an integer (e.g. 150), not a converted decimal
        # (e.g. 134.6), which the device silently ignores.
        if self._is_f():
            return v
        return round(v * 9 / 5 + 32)

    def _display_min(self) -> int:
        return self._f_to_display(self._min_f)

    def _display_max(self) -> int:
        return self._f_to_display(self._max_f)

    def _get_state(self) -> dict:
        """WS snapshot first, then coordinator.data fallback."""
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        ws_st = (snap.get("services") or {}).get(self._service_id) or {}
        if ws_st and "fahrenheit" in ws_st:
            return ws_st
        # coordinator.data fallback (e.g. Refrigerator has no WS updates)
        bucket = _bucket(self.hass, self._entry)
        coordinator = bucket.get("coordinator")
        if coordinator and coordinator.data:
            dev_data = coordinator.data.get(self._device_id) or {}
            for svc in (dev_data.get("item") or {}).get("services") or []:
                if isinstance(svc, dict):
                    sid = svc.get("id") or svc.get("serviceId") or ""
                    if sid == self._service_id:
                        return svc.get("state") or {}
        return ws_st

    # ------------------------------------------------------------------
    # SelectEntity properties
    # ------------------------------------------------------------------
    @property
    def options(self) -> list[str]:
        lo, hi = self._display_min(), self._display_max()
        unit = "°F" if self._is_f() else "°C"
        step = 1 if lo <= hi else -1
        return [f"{v}{unit}" for v in range(lo, hi + step, step)]

    @property
    def current_option(self) -> Optional[str]:
        st = self._get_state()
        raw = st.get("fahrenheit")
        if raw is None:
            return None
        display = self._f_to_display(float(raw))
        unit = "°F" if self._is_f() else "°C"
        opt = f"{display}{unit}"
        return opt if opt in self.options else None

    def _is_warm_cook_mode(self) -> bool:
        """Return True when Cook Mode is set to Warm.

        Priority:
        1. pending_cook_modes (set by SmartHQCookModeSelect on HA selection)
        2. WS snapshot real-time state (cooking.state.v1 serviceId lookup)
        3. coordinator.data initial state fallback
        """
        bucket = _bucket(self.hass, self._entry)
        # 1. Pending selection
        pending = (bucket.get("pending_cook_modes") or {}).get(self._device_id) or {}
        token = pending.get("mode_token") or ""
        if token:
            return "cooking.warm" in token
        # 2 & 3. Find cooking.state.v1 serviceId from coordinator, then check snapshot
        coordinator = bucket.get("coordinator")
        if coordinator and coordinator.data:
            dev_data = coordinator.data.get(self._device_id) or {}
            for svc in (dev_data.get("item") or {}).get("services") or []:
                if not isinstance(svc, dict):
                    continue
                if svc.get("serviceType") != "cloud.smarthq.service.cooking.state.v1":
                    continue
                sid = svc.get("serviceId") or svc.get("id") or ""
                # 2. WS snapshot (real-time)
                snap = _snapshot_for(self.hass, self._entry, self._device_id)
                ws_mode = (snap.get("services") or {}).get(sid, {}).get("mode") or ""
                if ws_mode:
                    return "cooking.warm" in ws_mode
                # 3. Coordinator initial state
                mode = (svc.get("state") or {}).get("mode") or ""
                if mode:
                    return "cooking.warm" in mode
        return False

    @property
    def available(self) -> bool:
        st = self._get_state()
        if st.get("disabled", False):
            return False
        if self._warm_mode_only:
            # Availability is determined purely by Cook Mode, not by state presence
            return self._is_warm_cook_mode()
        return "fahrenheit" in st

    @property
    def device_info(self):
        return _device_info_for(self.hass, self._entry, self._device_id)

    async def async_select_option(self, option: str) -> None:
        unit = "°F" if self._is_f() else "°C"
        try:
            v = int(option.replace(unit, "").strip())
        except ValueError:
            return
        f_val = self._display_to_f(v)
        if self._client:
            snap = _snapshot_for(self.hass, self._entry, self._device_id)
            svc_dict = (snap.get("services") or {}).get(self._service_id) or {}
            await self._client.async_send_service_command(
                device_id=self._device_id,
                service=svc_dict,
                command_type=CMD_TEMPERATURE_SET,
                command_params={"fahrenheit": f_val},
            )
        self.schedule_update_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id),
                self._signal_update,
            )
        )
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_COOK_MODE_CHANGED.format(device_id=self._device_id),
                self._signal_update,
            )
        )
        self._signal_update()

    @callback
    def _signal_update(self) -> None:
        self.async_write_ha_state()


# ---------------------------------------------------------------------------
# Laundry Mode Select
# ---------------------------------------------------------------------------

# Human-readable labels for laundry cycle tokens (tail → label)
_LAUNDRY_CYCLE_LABELS: Dict[str, str] = {
    "activewear": "Active Wear", "adaptivemysettings": "Adaptive Settings",
    "allergen": "Allergen", "antibacterial": "Antibacterial",
    "assistant": "Laundry Assistant", "autodampdry": "Auto Damp Dry",
    "autodry": "Auto Dry", "autoextradry": "Auto Extra Dry",
    "babycare": "Baby Care", "basketclean": "Basket Clean",
    "bulkybedding": "Bulky Bedding", "bulkyitems": "Bulky Items",
    "casuals": "Casuals", "coldwash": "Cold Wash", "colors": "Colors",
    "coolair": "Cool Air", "cottons": "Cottons", "darks": "Dark Colors",
    "deepclean": "Deep Clean", "delicates": "Delicates", "denim": "Denim",
    "dewrinkle": "DeWrinkle", "down": "Down", "drainandspin": "Drain and Spin",
    "drumclean": "Drum Clean", "durable": "Durable", "easycare": "Easy Care",
    "eco": "Eco", "energysaver": "Energy Saver", "everyday": "Everyday",
    "express": "Express", "freshen": "Freshen", "handwash": "Hand Wash",
    "heavy": "Heavy", "heavyduty": "Heavy Duty", "hotwash": "Hot Wash",
    "hygiene": "Hygiene", "jeans": "Jeans", "light": "Light",
    "mix": "Mix", "mixed": "Mixed", "normal": "Normal",
    "outdoor": "Outdoor", "outerwear": "Outerwear", "permpress": "Perm Press",
    "pethair": "Pet Hair", "powerclean": "Power Clean", "powersteam": "Power Steam",
    "quickcycle": "Quick Cycle", "quickdry": "Quick Dry", "quickwash": "Quick Wash",
    "rackdry": "Rack Dry", "refresh": "Refresh", "rinseandspin": "Rinse and Spin",
    "sanitize": "Sanitize", "sanitizesteam": "Sanitize Steam",
    "selfclean": "Self Clean", "sheets": "Sheets", "shirts": "Shirts",
    "silk": "Silk", "sneakers": "Sneakers", "soak": "Soak",
    "speeddry": "Speed Dry", "speedwash": "Speed Wash", "spinonly": "Spin Only",
    "sports": "Sports", "stainremoval": "Stain Removal",
    "steamfresh": "Steam Fresh", "steamnormal": "Steam Normal",
    "steamrefresh": "Steam Refresh", "steamsanitize": "Steam Sanitize",
    "synthetics": "Synthetics", "timeddry": "Timed Dry", "towels": "Towels",
    "towelssheets": "Towels & Sheets",
    "tubclean": "Tub Clean", "ultradelicate": "Ultra Delicate",
    "warmup": "Warm Up", "warmwash": "Warm Wash", "whites": "Whites", "wool": "Wool",
}


def _laundry_cycle_label(token: str) -> str:
    """Return a human-readable label for a LAUNDRY_CYCLE token."""
    tail = token.split(".")[-1]
    return _LAUNDRY_CYCLE_LABELS.get(tail, tail.replace("-", " ").replace("_", " ").title())


class SmartHQLaundryModeSelect(SelectEntity):
    """Select entity for laundry.mode.v1 — cycle / option selection.

    Each laundry.mode.v1 service represents one *mode* (e.g. jeans, cottons).
    The domain tail is used as the option label.  When selected the
    cloud.smarthq.command.laundry.mode.v1.set command is sent via the WS client.

    Note: laundry.mode.v1 services list one domain per service (e.g.
    cloud.smarthq.domain.laundry.jeans).  A device will have many such
    services — we aggregate them into a single "Laundry Cycle" select by
    grouping per device and using the first service_id as the representative
    key.  The discovery loop therefore creates **one** entity per device
    (see async_setup_entry aggregation below).
    """

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_icon = "mdi:washing-machine"

    def __init__(
        self,
        hass,
        entry,
        client,
        device_id: str,
        service_id: str,          # representative service id
        dev_name: str,
        dom: str,                 # representative domain (not critical)
        cfg: dict,
        unique_id: str,
        all_svcs: Optional[List[dict]] = None,  # all laundry.mode.v1 svcs for this device
    ) -> None:
        self.hass = hass
        self._entry = entry
        self._client = client
        self._device_id = device_id
        self._service_id = service_id
        self._attr_unique_id = unique_id
        self._attr_name = f"{dev_name} Laundry Cycle"
        self._all_svcs: List[dict] = all_svcs or []

        # Optimistic: set when user picks an option; cleared when WS confirms.
        self._optimistic_option: Optional[str] = None

        # domain → service_id mapping for sending the correct command
        self._domain_to_svc: Dict[str, str] = {}
        # option label → domain token
        self._label_to_domain: Dict[str, str] = {}
        self._domain_to_label: Dict[str, str] = {}
        self._build_options()

    def _build_options(self) -> None:
        """Build the domain ↔ label maps from the coordinator-provided svcs."""
        self._domain_to_svc = {}
        self._label_to_domain = {}
        self._domain_to_label = {}

        for svc in self._all_svcs:
            dom = svc.get("domainType") or ""
            svc_id = svc.get("id") or svc.get("serviceId") or ""
            if not dom or not svc_id:
                continue
            label = _laundry_cycle_label(dom)
            self._domain_to_svc[dom] = svc_id
            self._domain_to_label[dom] = label
            self._label_to_domain[label] = dom

        self._attr_options = sorted(self._label_to_domain.keys())

    @property
    def current_option(self) -> Optional[str]:
        """Return the label of the currently active cycle.

        Priority:
          1. Optimistic value (set immediately when user selects; cleared on WS update)
          2. laundry.state.v1 "cycle" field from WS snapshot
          3. disabled=False heuristic from service states
        """
        # 1. Optimistic — show immediately after user selection
        if self._optimistic_option is not None:
            return self._optimistic_option

        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        services = snap.get("services") or {}

        # 2. Prefer the active domain from laundry.state.v1 "cycle" field
        for svc_state in services.values():
            if not isinstance(svc_state, dict):
                continue
            cycle_token = svc_state.get("cycle")
            if cycle_token and isinstance(cycle_token, str):
                # Find matching domain
                for dom in self._domain_to_label:
                    if dom.split(".")[-1] == cycle_token.split(".")[-1]:
                        return self._domain_to_label[dom]
                # Fallback: return tail label directly
                return _laundry_cycle_label(cycle_token)

        # 3. Fallback: find which mode service has disabled=False
        for svc in self._all_svcs:
            svc_id = svc.get("id") or svc.get("serviceId") or ""
            svc_state = services.get(svc_id) or {}
            if svc_state.get("disabled") is False:
                dom = svc.get("domainType") or ""
                return self._domain_to_label.get(dom)

        return None

    @property
    def available(self) -> bool:
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        svc = (snap.get("services") or {}).get(self._service_id) or {}
        # Entity is available if device is reachable (presence check optional)
        return bool(snap)

    @property
    def device_info(self):
        return _device_info_for(self.hass, self._entry, self._device_id)

    async def async_select_option(self, option: str) -> None:
        """Send laundry.mode.v1.set command for the chosen cycle."""
        domain = self._label_to_domain.get(option)
        if not domain:
            _LOGGER.warning("[LAUNDRY_MODE] Unknown option: %s", option)
            return

        # Optimistic update — show selected option instantly in UI
        self._optimistic_option = option
        self.async_write_ha_state()

        svc_id = self._domain_to_svc.get(domain) or self._service_id
        if self._client:
            await self._client.async_set_laundry_mode(
                self._device_id, svc_id, domain
            )
        else:
            _LOGGER.warning("[LAUNDRY_MODE] No client available to send command")
            self._optimistic_option = None
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id),
                self._signal_update,
            )
        )
        self._signal_update()

    @callback
    def _signal_update(self) -> None:
        # Clear optimistic state — WS has confirmed the real state
        self._optimistic_option = None
        self.async_write_ha_state()


# ---------------------------------------------------------------------------
# dishwasher.mode.v1 cycle select
# ---------------------------------------------------------------------------

class SmartHQDishwasherModeSelect(SelectEntity):
    """Select entity for dishwasher cycle — aggregates all dishwasher.mode.v1 services."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_icon = "mdi:dishwasher"

    def __init__(self, hass, entry, client, device_id, dev_name, all_svcs, unique_id):
        self.hass = hass
        self._entry = entry
        self._client = client
        self._device_id = device_id
        self._attr_name = f"{dev_name} Dishwasher Cycle"
        self._attr_unique_id = unique_id

        # Build option → (service_id, domain) map from all dishwasher.mode.v1 services
        self._label_to_svc: dict[str, tuple[str, str]] = {}
        for svc in all_svcs:
            dom = svc.get("domainType") or ""
            svc_id = svc.get("id") or svc.get("serviceId") or ""
            label = _pretty(dom)
            if label and svc_id:
                self._label_to_svc[label] = (svc_id, dom)

        self._attr_options = sorted(self._label_to_svc.keys())
        # Use first service for state reading fallback
        first = all_svcs[0] if all_svcs else {}
        self._rep_service_id = first.get("id") or first.get("serviceId") or ""
        self._all_svcs = all_svcs

    def _get_dishwasher_state(self) -> dict:
        """Read dishwasher.state.v1 snapshot for current mode."""
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        for svc_state in (snap.get("services") or {}).values():
            if isinstance(svc_state, dict) and "mode" in svc_state:
                return svc_state
        return {}

    @property
    def current_option(self) -> str | None:
        st = self._get_dishwasher_state()
        mode = st.get("mode")
        if not mode:
            return None
        label = _pretty(mode)
        return label if label in self._attr_options else None

    @property
    def available(self) -> bool:
        st = _dev_payload(self.hass, self._entry, self._device_id)
        disabled = any(
            (s.get("state") or {}).get("disabled", False)
            for s in self._all_svcs
        )
        return bool(self._attr_options) and not disabled

    @property
    def device_info(self):
        return _device_info_for(self.hass, self._entry, self._device_id)

    async def async_select_option(self, option: str) -> None:
        result = self._label_to_svc.get(option)
        if not result:
            _LOGGER.warning("[DISHWASHER_MODE] Unknown option: %s", option)
            return
        svc_id, domain = result
        if self._client:
            await self._client.async_set_dishwasher_mode(self._device_id, svc_id, domain)
        else:
            _LOGGER.warning("[DISHWASHER_MODE] No client available")
        self.schedule_update_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id),
                self._signal_update,
            )
        )
        self._signal_update()

    @callback
    def _signal_update(self) -> None:
        self.async_write_ha_state()


class SmartHQGenericModeSelect(SelectEntity):
    """Generic select for services that expose a 'mode' state with a set command.

    Covers services like flexdispense and stainremoval where:
      - state.mode holds the current token
      - config.supportedModes lists valid tokens
      - command has {commandType, mode}
    """

    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(self, hass, entry, client, device_id, service_id,
                 dev_name, label, command_type, cfg, unique_id):
        self.hass = hass
        self._entry = entry
        self._client = client
        self._device_id = device_id
        self._service_id = service_id
        self._command_type = command_type
        self._attr_unique_id = unique_id
        self._attr_name = strip_device_name(dev_name, label)

        self._token_to_name: Dict[str, str] = {}
        self._name_to_token: Dict[str, str] = {}
        self._build_options_from_cfg(cfg)

    def _build_options_from_cfg(self, cfg: dict) -> None:
        modes = cfg.get("supportedModes") or []
        tokens = [m if isinstance(m, str) else str(m.get("token", "")) for m in modes if m]
        self._token_to_name = {t: _pretty(t) for t in tokens if t}
        self._name_to_token = {v: k for k, v in self._token_to_name.items()}
        self._attr_options = list(self._name_to_token.keys())

    def _refresh_options(self) -> None:
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        svc = (snap.get("services") or {}).get(self._service_id) or {}
        cfg = svc.get("config") or {}
        modes = cfg.get("supportedModes") or []
        if modes:
            tokens = [m if isinstance(m, str) else str(m.get("token", "")) for m in modes if m]
            self._token_to_name = {t: _pretty(t) for t in tokens if t}
            self._name_to_token = {v: k for k, v in self._token_to_name.items()}
            self._attr_options = list(self._name_to_token.keys())

    @property
    def current_option(self) -> Optional[str]:
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        svc = (snap.get("services") or {}).get(self._service_id) or {}
        token = svc.get("mode")
        if token is None:
            return None
        return self._token_to_name.get(str(token)) or _pretty(str(token))

    @property
    def available(self) -> bool:
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        svc = (snap.get("services") or {}).get(self._service_id) or {}
        return not svc.get("disabled", False)

    @property
    def device_info(self):
        return _device_info_for(self.hass, self._entry, self._device_id)

    async def async_select_option(self, option: str) -> None:
        token = self._name_to_token.get(option) or (option if "." in option else None)
        if self._client and token:
            await self._client.async_set_generic_mode(
                self._device_id, self._service_id,
                self._command_type, token,
            )
        self.schedule_update_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id),
                self._signal_update,
            )
        )
        self._signal_update()

    @callback
    def _signal_update(self) -> None:
        self._refresh_options()
        self.async_write_ha_state()


# ---------------------------------------------------------------------------
# Dishdrawer Mode Legacy selects
# ---------------------------------------------------------------------------

# Human-readable labels for DISHWASHER_MODE_DOMAIN tails
_DISHDRAWER_CYCLE_LABELS: Dict[str, str] = {
    "auto": "Auto", "autosense": "Auto Sense", "autowash": "Auto Wash",
    "babycare": "Baby Care", "china": "China", "cookware": "Cookware",
    "crystal": "Crystal", "custom": "Custom", "delicate": "Delicate",
    "eco": "Eco", "everyday": "Everyday", "express": "Express",
    "gentle": "Gentle", "glass": "Glass", "heavy": "Heavy",
    "heavyduty": "Heavy Duty", "hydrosave": "HydroSave", "hygiene": "Hygiene",
    "intense": "Intense", "light": "Light", "medium": "Medium",
    "normal": "Normal", "plus": "Plus", "pots": "Pots",
    "preprinse": "Pre-Rinse", "quick": "Quick", "quiet": "Quiet",
    "quiet2": "Quiet 2", "rinse": "Rinse", "smart": "Smart",
    "steam": "Steam", "timesaver": "Time Saver", "unknown": "Unknown",
}

# Human-readable labels for DISHDRAWER_MODE_LEGACY_OPTION tails
_DISHDRAWER_OPTION_LABELS: Dict[str, str] = {
    "none": "None",
    "fast": "Fast",
    "sanitize": "Sanitize",
    "ultra.dry": "Ultra Dry",
}


def _dishdrawer_cycle_label(domain: str) -> str:
    tail = domain.split(".")[-1]
    return _DISHDRAWER_CYCLE_LABELS.get(tail, tail.replace("-", " ").replace("_", " ").title())


def _dishdrawer_option_label(token: str) -> str:
    tail = ".".join(token.split(".")[-2:]) if token.count(".") >= 2 else token.split(".")[-1]
    return _DISHDRAWER_OPTION_LABELS.get(tail, _pretty(token))


class SmartHQDishdrawerModeLegacyCycleSelect(SelectEntity):
    """Select entity for dishdrawer cycle (aggregates all dishdrawer.mode.legacy services).

    Each dishdrawer.mode.legacy service represents one cycle (domainType = cycle).
    Selecting a cycle sends cloud.smarthq.command.dishdrawer.mode.legacy.set with
    the domain as the 'mode' field. The dishdrawerModeLegacyOption is taken from
    the companion SmartHQDishdrawerModeLegacyOptionSelect entity via the HA store.
    """

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_icon = "mdi:dishwasher"

    def __init__(self, hass, entry, client, device_id, dev_name, all_svcs, unique_id):
        self.hass = hass
        self._entry = entry
        self._client = client
        self._device_id = device_id
        self._attr_unique_id = unique_id
        self._attr_name = f"{dev_name} Dishdrawer Cycle"
        self._all_svcs = all_svcs

        # domain → service_id map for sending the correct command
        self._domain_to_svc: Dict[str, str] = {}
        self._label_to_domain: Dict[str, str] = {}
        self._domain_to_label: Dict[str, str] = {}
        self._build_options()

    def _build_options(self) -> None:
        self._domain_to_svc = {}
        self._label_to_domain = {}
        self._domain_to_label = {}
        for svc in self._all_svcs:
            dom = svc.get("domainType") or ""
            svc_id = svc.get("id") or svc.get("serviceId") or ""
            if not dom or not svc_id:
                continue
            label = _dishdrawer_cycle_label(dom)
            self._domain_to_svc[dom] = svc_id
            self._domain_to_label[dom] = label
            self._label_to_domain[label] = dom
        self._attr_options = sorted(self._label_to_domain.keys())

    def _pending(self) -> dict:
        """Read the shared pending store for this device."""
        bucket = _bucket(self.hass, self._entry)
        return (bucket.get("dishdrawer_pending") or {}).get(self._device_id, {})

    @property
    def current_option(self) -> Optional[str]:
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        services = snap.get("services") or {}
        # Active cycle = the service whose disabled == False
        for svc in self._all_svcs:
            svc_id = svc.get("id") or svc.get("serviceId") or ""
            svc_state = services.get(svc_id) or {}
            if svc_state.get("disabled") is False:
                dom = svc.get("domainType") or ""
                return self._domain_to_label.get(dom)
        return None

    @property
    def available(self) -> bool:
        return bool(_snapshot_for(self.hass, self._entry, self._device_id))

    @property
    def device_info(self):
        return _device_info_for(self.hass, self._entry, self._device_id)

    async def async_select_option(self, option: str) -> None:
        domain = self._label_to_domain.get(option)
        if not domain:
            _LOGGER.warning("[DISHDRAWER_CYCLE] Unknown option: %s", option)
            return
        svc_id = self._domain_to_svc.get(domain, "")
        pending = self._pending()
        option_token = pending.get(
            "option_token",
            "cloud.smarthq.type.dishdrawer.mode.legacy.option.none",
        )
        params: dict = {"mode": domain, "dishdrawerModeLegacyOption": option_token}
        delay = pending.get("delay_start")
        if delay is not None and delay > 0:
            params["delayStartValue"] = int(delay)
        if self._client:
            await self._client.async_send_service_command(
                device_id=self._device_id,
                service_id=svc_id,
                command_type="cloud.smarthq.command.dishdrawer.mode.legacy.set",
                params=params,
            )
        else:
            _LOGGER.warning("[DISHDRAWER_CYCLE] No client available")
        self.schedule_update_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id),
                self._signal_update,
            )
        )
        self._signal_update()

    @callback
    def _signal_update(self) -> None:
        self.async_write_ha_state()


class SmartHQDishdrawerModeLegacyOptionSelect(SelectEntity):
    """Select entity for dishdrawer legacy option (Fast / Sanitize / Ultra Dry / None).

    The selected option is stored in the HA bucket (dishdrawer_pending) and sent
    together with the cycle command by SmartHQDishdrawerModeLegacyCycleSelect.
    If the device supports only certain options (config.dishdrawerModeLegacyOptionAvailable),
    those are used; otherwise all four are shown.
    """

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_icon = "mdi:dishwasher-alert"

    # Full option set as fallback
    _ALL_OPTION_TOKENS = [
        "cloud.smarthq.type.dishdrawer.mode.legacy.option.none",
        "cloud.smarthq.type.dishdrawer.mode.legacy.option.fast",
        "cloud.smarthq.type.dishdrawer.mode.legacy.option.sanitize",
        "cloud.smarthq.type.dishdrawer.mode.legacy.option.ultra.dry",
    ]

    def __init__(self, hass, entry, client, device_id, service_id,
                 dev_name, all_svcs, cfg, unique_id):
        self.hass = hass
        self._entry = entry
        self._client = client
        self._device_id = device_id
        self._service_id = service_id
        self._all_svcs = all_svcs
        self._attr_unique_id = unique_id
        self._attr_name = f"{dev_name} Dishdrawer Option"

        self._token_to_label: Dict[str, str] = {}
        self._label_to_token: Dict[str, str] = {}
        self._build_options(cfg)

    def _build_options(self, cfg: dict) -> None:
        avail = cfg.get("dishdrawerModeLegacyOptionAvailable") or self._ALL_OPTION_TOKENS
        self._token_to_label = {t: _dishdrawer_option_label(t) for t in avail}
        self._label_to_token = {v: k for k, v in self._token_to_label.items()}
        self._attr_options = [self._token_to_label[t] for t in avail]

    def _pending(self) -> dict:
        bucket = _bucket(self.hass, self._entry)
        return bucket.setdefault("dishdrawer_pending", {}).setdefault(self._device_id, {
            "option_token": "cloud.smarthq.type.dishdrawer.mode.legacy.option.none"
        })

    @property
    def current_option(self) -> Optional[str]:
        token = self._pending().get(
            "option_token", "cloud.smarthq.type.dishdrawer.mode.legacy.option.none"
        )
        return self._token_to_label.get(token, _dishdrawer_option_label(token))

    @property
    def available(self) -> bool:
        return bool(_snapshot_for(self.hass, self._entry, self._device_id))

    @property
    def device_info(self):
        return _device_info_for(self.hass, self._entry, self._device_id)

    async def async_select_option(self, option: str) -> None:
        token = self._label_to_token.get(option)
        if not token:
            _LOGGER.warning("[DISHDRAWER_OPTION] Unknown option: %s", option)
            return
        self._pending()["option_token"] = token
        _LOGGER.info("[DISHDRAWER_OPTION] Pending option set: %s → %s", option, token)
        self.schedule_update_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id),
                self._signal_update,
            )
        )
        self._signal_update()

    @callback
    def _signal_update(self) -> None:
        self.async_write_ha_state()


# ---------------------------------------------------------------------------
# dishwasher.favorites.v1 select
# ---------------------------------------------------------------------------

class SmartHQDishwasherFavoritesSelect(SelectEntity):
    """Select entity for dishwasher.favorites.v1 — sets the stored favorite mode."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_icon = "mdi:dishwasher"

    def __init__(self, hass, entry, client, device_id, service_id,
                 dev_name, cfg, unique_id):
        self.hass = hass
        self._entry = entry
        self._client = client
        self._device_id = device_id
        self._service_id = service_id
        self._attr_unique_id = unique_id
        self._attr_name = f"{dev_name} Dishwasher Favorite Mode"

        self._token_to_name: Dict[str, str] = {}
        self._name_to_token: Dict[str, str] = {}
        self._attr_options: List[str] = []

    def _refresh_options(self) -> None:
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        svc = (snap.get("services") or {}).get(self._service_id) or {}
        live_cfg = svc.get("config") or {}
        modes = live_cfg.get("supportedModes") or []
        if modes:
            tokens = [m if isinstance(m, str) else str(m.get("token", "")) for m in modes if m]
        else:
            state = svc.get("state") or {}
            mode = state.get("mode")
            tokens = [mode] if mode else []
        self._token_to_name = {t: _pretty(t) for t in tokens if t}
        self._name_to_token = {v: k for k, v in self._token_to_name.items()}
        self._attr_options = list(self._name_to_token.keys())

    @property
    def current_option(self) -> Optional[str]:
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        svc = (snap.get("services") or {}).get(self._service_id) or {}
        mode = (svc.get("state") or svc).get("mode")
        if not mode:
            return None
        return self._token_to_name.get(str(mode)) or _pretty(str(mode))

    @property
    def available(self) -> bool:
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        svc = (snap.get("services") or {}).get(self._service_id) or {}
        state = svc.get("state") or svc
        return not state.get("disabled", False) and state.get("validStoredSettings", True)

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        """Expose favorite settings as attributes."""
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        svc = (snap.get("services") or {}).get(self._service_id) or {}
        state = svc.get("state") or svc
        return {
            "wash_zone": _pretty(str(state.get("washZone", ""))),
            "wash_temp": _pretty(str(state.get("washTemp", ""))),
            "heated_dry": _pretty(str(state.get("heatedDry", ""))),
            "delay_start_minutes": state.get("delayStartInMinutes"),
            "steam": state.get("steam"),
            "bottle_blast": state.get("bottleBlast"),
            "silverware_wash": state.get("silverwareWash"),
        }

    @property
    def device_info(self):
        return _device_info_for(self.hass, self._entry, self._device_id)

    async def async_select_option(self, option: str) -> None:
        token = self._name_to_token.get(option) or (option if "." in option else None)
        if not token:
            _LOGGER.warning("[DW_FAVORITES] Unknown option: %s", option)
            return
        if self._client:
            await self._client.async_set_generic_mode(
                self._device_id, self._service_id,
                "cloud.smarthq.command.dishwasher.favorites.v1.set", token,
            )
        self.schedule_update_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id),
                self._signal_update,
            )
        )
        self._signal_update()

    @callback
    def _signal_update(self) -> None:
        self._refresh_options()
        self.async_write_ha_state()


# ---------------------------------------------------------------------------
# Cook Target Method select (Smoker: Probe Temp / Time Based)
# ---------------------------------------------------------------------------

class SmartHQCookTargetMethodSelect(SelectEntity):
    """Select entity for Smoker cook target method.

    Controls whether the cook finishes by probe temperature (Probe Temp)
    or by a fixed timer (Time Based).  The selection is stored in
    ``pending_cook_params[device_id]["is_probe_based"]`` and read by
    SmartHQStartCookingButton when the user presses Send To Smoker.
    It also drives the availability of the Probe Target and Cook Time
    number entities.
    """

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_icon = "mdi:target"

    _OPTIONS = ["Probe Temp", "Time Based"]

    def __init__(self, hass, entry, device_id: str, dev_name: str, unique_id: str) -> None:
        self.hass = hass
        self._entry = entry
        self._device_id = device_id
        self._attr_unique_id = unique_id
        self._attr_name = f"{dev_name} Cook Target Method"
        self._attr_options = self._OPTIONS

    def _pending(self) -> dict:
        bucket = _bucket(self.hass, self._entry)
        return bucket.setdefault("pending_cook_params", {}).setdefault(
            self._device_id, {"is_probe_based": True}
        )

    @property
    def current_option(self) -> str:
        return "Probe Temp" if self._pending().get("is_probe_based", True) else "Time Based"

    @property
    def available(self) -> bool:
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        return bool(snap)

    @property
    def device_info(self):
        return _device_info_for(self.hass, self._entry, self._device_id)

    async def async_select_option(self, option: str) -> None:
        self._pending()["is_probe_based"] = (option == "Probe Temp")
        _LOGGER.info(
            "[COOK_TARGET] Device %s: method=%s",
            self._device_id[:8], option,
        )
        # Notify sibling number entities to refresh their availability
        from homeassistant.helpers.dispatcher import async_dispatcher_send
        async_dispatcher_send(
            self.hass,
            SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id),
        )
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id),
                self._signal_update,
            )
        )
        self._signal_update()

    @callback
    def _signal_update(self) -> None:
        self.async_write_ha_state()


class _SmartHQSmokerTempSelectBase(SelectEntity):
    """Base class for Smoker temperature selects (Cavity Temp, Probe Target).

    Options are generated from API fahrenheit min/max, displayed in the
    device's temperature unit (°C or °F). Values are stored in
    pending_cook_params and sent as a batch via Send To Smoker button.
    """

    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(self, hass, entry, device_id: str, dev_name: str, unique_id: str,
                 min_f: float, max_f: float, cooking_svcs: list | None = None) -> None:
        self.hass = hass
        self._entry = entry
        self._device_id = device_id
        self._attr_unique_id = unique_id
        self._min_f = min_f
        self._max_f = max_f
        self._cooking_svcs = cooking_svcs or []

    def _pending(self) -> dict:
        bucket = _bucket(self.hass, self._entry)
        return bucket.setdefault("pending_cook_params", {}).setdefault(
            self._device_id, {"is_probe_based": True}
        )

    def _current_mode_token(self) -> str | None:
        bucket = _bucket(self.hass, self._entry)
        return (bucket.get("pending_cook_modes") or {}).get(self._device_id, {}).get("mode_token")

    def _mode_supports_cavity_temp(self) -> bool:
        """Return True if the current pending cook mode supports cavity temperature."""
        token = self._current_mode_token()
        if token is None:
            # No mode selected yet — show by default if any mode supports it
            return bool(self._cooking_svcs)
        for s in self._cooking_svcs:
            if s.get("domainType") == token:
                supported = (s.get("config") or {}).get("cavityTemperatureSupported")
                return supported in (
                    "cloud.smarthq.type.parameter.required",
                    "cloud.smarthq.type.parameter.optional",
                    "cloud.smarthq.type.parameter.defaulted",
                )
        return False

    def _device_is_f(self) -> bool:
        from .sensor import _device_temp_is_f
        return _device_temp_is_f(self.hass, self._entry, self._device_id)

    def _f_to_display(self, f: float) -> int:
        if self._device_is_f():
            return round(f)
        return round((f - 32) * 5 / 9)

    def _display_to_f(self, v: float) -> float:
        if self._device_is_f():
            return float(v)
        return float(v) * 9 / 5 + 32

    def _build_options(self) -> list:
        lo = self._f_to_display(self._min_f)
        hi = self._f_to_display(self._max_f)
        unit = "\u00b0F" if self._device_is_f() else "\u00b0C"
        return [f"{v}{unit}" for v in range(int(lo), int(hi) + 1)]

    @property
    def options(self) -> list:
        return self._build_options()

    @property
    def available(self) -> bool:
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        return bool(snap)

    @property
    def device_info(self):
        return _device_info_for(self.hass, self._entry, self._device_id)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id),
                self._signal_update,
            )
        )
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_COOK_MODE_CHANGED.format(device_id=self._device_id),
                self._signal_update,
            )
        )
        self._signal_update()

    @callback
    def _signal_update(self) -> None:
        self.async_write_ha_state()


class SmartHQSmokerTempSelect(_SmartHQSmokerTempSelectBase):
    """Cooking cavity temperature as a stepped select.

    Used for Smoker ("Smoker Temp") and Toaster Oven/Oven ("Cook Temperature").
    """

    def __init__(self, hass, entry, device_id: str, dev_name: str, unique_id: str,
                 min_f: float, max_f: float, is_smoker: bool = False,
                 cooking_svcs: list | None = None) -> None:
        super().__init__(hass, entry, device_id, dev_name, unique_id, min_f, max_f, cooking_svcs)
        if is_smoker:
            self._attr_name = f"{dev_name} Smoker Temp"
            self._attr_icon = "mdi:thermometer"
        else:
            self._attr_name = f"{dev_name} Cook Temperature"
            self._attr_icon = "mdi:thermometer"

    @property
    def current_option(self):
        p = self._pending()
        if "smoker_temp_f" in p:
            v = self._f_to_display(float(p["smoker_temp_f"]))
        else:
            snap = _snapshot_for(self.hass, self._entry, self._device_id)
            for st in (snap.get("services") or {}).values():
                if isinstance(st, dict) and "cavityFahrenheit" in st:
                    v = self._f_to_display(float(st["cavityFahrenheit"]))
                    break
            else:
                return None
        unit = "\u00b0F" if self._device_is_f() else "\u00b0C"
        return f"{int(v)}{unit}"

    async def async_select_option(self, option: str) -> None:
        val = float(option.replace("\u00b0F", "").replace("\u00b0C", "").strip())
        f_val = int(self._display_to_f(val))
        self._pending()["smoker_temp_f"] = f_val
        _LOGGER.info("[SMOKER_TEMP_SELECT] Set to %s\u00b0F (display: %s)", f_val, option)
        self.async_write_ha_state()


class SmartHQProbeTargetSelect(_SmartHQSmokerTempSelectBase):
    """Probe target temperature as a stepped select.

    Only available when Cook Target Method = Probe Temp.
    """

    def __init__(self, hass, entry, device_id: str, dev_name: str, unique_id: str,
                 min_f: float, max_f: float) -> None:
        super().__init__(hass, entry, device_id, dev_name, unique_id, min_f, max_f)
        self._attr_name = f"{dev_name} Probe Target"
        self._attr_icon = "mdi:thermometer-probe"

    @property
    def available(self) -> bool:
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        if not snap:
            return False
        return self._pending().get("is_probe_based", True)

    @property
    def current_option(self):
        p = self._pending()
        if "probe_target_f" in p:
            v = self._f_to_display(float(p["probe_target_f"]))
        else:
            snap = _snapshot_for(self.hass, self._entry, self._device_id)
            for st in (snap.get("services") or {}).values():
                if isinstance(st, dict) and "probeFahrenheit" in st:
                    v = self._f_to_display(float(st["probeFahrenheit"]))
                    break
            else:
                return None
        unit = "\u00b0F" if self._device_is_f() else "\u00b0C"
        return f"{int(v)}{unit}"


    async def async_select_option(self, option: str) -> None:
        val = float(option.replace("\u00b0F", "").replace("\u00b0C", "").strip())
        f_val = int(self._display_to_f(val))
        self._pending()["probe_target_f"] = f_val
        _LOGGER.info("[PROBE_TARGET_SELECT] Set to %s\u00b0F (display: %s)", f_val, option)
        self.async_write_ha_state()


# ---------------------------------------------------------------------------
# Cook Time selects  (replaces SmartHQCookTimeNumber)
# Stored in pending_cook_params["cook_time_min"] as total minutes.
# ---------------------------------------------------------------------------

class SmartHQCookTimeHoursSelect(_SmartHQCookParamSelectBase):
    """Cook Time \u2014 hours component (0 h \u2026 max_hours h).

    Active only when Cook Target Method = Time Based (not probe-based).
    """

    _attr_icon = "mdi:timer-outline"

    def __init__(self, hass, entry, device_id, dev_name, cooking_svcs, unique_id):
        super().__init__(hass, entry, device_id, dev_name, cooking_svcs, unique_id)
        self._attr_name = f"{dev_name} Cook Time Hours"
        self._attr_options = [f"{h} h" for h in range(17)]

    @property
    def available(self) -> bool:
        if self._pending_params().get("is_probe_based", True):
            return False
        svc = self._svc_for_pending()
        if svc:
            return (svc.get("config") or {}).get("cookTimeSupported") in COOKING_PARAM_SUPPORTED
        return any(
            (s.get("config") or {}).get("cookTimeSupported") in COOKING_PARAM_SUPPORTED
            for s in self._cooking_svcs
        )

    @property
    def options(self) -> list[str]:
        svc = self._svc_for_pending()
        cfg = (svc.get("config") or {}) if svc else {}
        max_s = int(cfg.get("cookTimeMaximum") or 57600)
        max_h = max(1, max_s // 3600)
        return [f"{h} h" for h in range(max_h + 1)]

    @property
    def current_option(self) -> str | None:
        total_min = self._pending_params().get("cook_time_min")
        if total_min is None:
            return None
        return f"{int(total_min) // 60} h"

    async def async_select_option(self, option: str) -> None:
        hours = int(option.split()[0])
        p = self._pending_params()
        mins = int(p.get("cook_time_min", 0)) % 60
        p["cook_time_min"] = hours * 60 + mins
        _LOGGER.info("[COOK_TIME_H] %sh \u2192 total=%s min", hours, hours * 60 + mins)
        self.schedule_update_ha_state()


class SmartHQCookTimeMinutesSelect(_SmartHQCookParamSelectBase):
    """Cook Time \u2014 minutes component (0 min \u2026 55 min, 5-minute steps).

    Active only when Cook Target Method = Time Based (not probe-based).
    """

    _attr_icon = "mdi:timer-sand"
    _MINUTE_OPTS: list[str] = [f"{m} min" for m in range(0, 60, 5)]

    def __init__(self, hass, entry, device_id, dev_name, cooking_svcs, unique_id):
        super().__init__(hass, entry, device_id, dev_name, cooking_svcs, unique_id)
        self._attr_name = f"{dev_name} Cook Time Minutes"
        self._attr_options = self._MINUTE_OPTS

    @property
    def available(self) -> bool:
        if self._pending_params().get("is_probe_based", True):
            return False
        svc = self._svc_for_pending()
        if svc:
            return (svc.get("config") or {}).get("cookTimeSupported") in COOKING_PARAM_SUPPORTED
        return any(
            (s.get("config") or {}).get("cookTimeSupported") in COOKING_PARAM_SUPPORTED
            for s in self._cooking_svcs
        )

    @property
    def current_option(self) -> str | None:
        total_min = self._pending_params().get("cook_time_min")
        if total_min is None:
            return None
        rounded = (int(total_min) % 60 // 5) * 5
        return f"{rounded} min"

    async def async_select_option(self, option: str) -> None:
        mins = int(option.split()[0])
        p = self._pending_params()
        hours = int(p.get("cook_time_min", 0)) // 60
        p["cook_time_min"] = hours * 60 + mins
        _LOGGER.info("[COOK_TIME_MIN] %s min \u2192 total=%s min", mins, hours * 60 + mins)
        self.schedule_update_ha_state()


# ---------------------------------------------------------------------------
# Auto Warm Duration selects  (replaces SmartHQAutoWarmHoursNumber + MinutesNumber)
# Reads/writes the integer service (cooking.warm.auto, device.smoker) directly.
# ---------------------------------------------------------------------------

class _SmartHQAutoWarmSelectBase(SelectEntity):
    """Base for Keep Warm Time hour/minute selects."""

    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(self, hass, entry, device_id: str, service_id: str,
                 dev_name: str, unique_id: str) -> None:
        self.hass = hass
        self._entry = entry
        self._device_id = device_id
        self._service_id = service_id
        self._attr_unique_id = unique_id

    def _get_total_minutes(self) -> int | None:
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        ws_val = (snap.get("services") or {}).get(self._service_id, {}).get("value")
        if ws_val is not None:
            return int(ws_val)
        bucket = _bucket(self.hass, self._entry)
        coordinator = bucket.get("coordinator")
        if coordinator and coordinator.data:
            for svc in (coordinator.data.get(self._device_id, {}).get("item") or {}).get("services") or []:
                if isinstance(svc, dict):
                    if (svc.get("serviceId") or svc.get("id") or "") == self._service_id:
                        v = (svc.get("state") or {}).get("value")
                        return int(v) if v is not None else None
        return None

    def _pending_buf(self) -> dict:
        bucket = _bucket(self.hass, self._entry)
        return bucket.setdefault("auto_warm_pending", {}).setdefault(self._device_id, {})

    def _is_warm_cook_mode(self) -> bool:
        bucket = _bucket(self.hass, self._entry)
        token = (bucket.get("pending_cook_modes") or {}).get(self._device_id, {}).get("mode_token") or ""
        if token:
            return "cooking.warm" in token
        coordinator = bucket.get("coordinator")
        if coordinator and coordinator.data:
            for svc in (coordinator.data.get(self._device_id, {}).get("item") or {}).get("services") or []:
                if not isinstance(svc, dict):
                    continue
                if "cooking.state" not in (svc.get("serviceType") or ""):
                    continue
                sid = svc.get("serviceId") or svc.get("id") or ""
                snap = _snapshot_for(self.hass, self._entry, self._device_id)
                mode = (
                    (snap.get("services") or {}).get(sid, {}).get("mode")
                    or (svc.get("state") or {}).get("mode")
                    or ""
                )
                if mode:
                    return "cooking.warm" in mode
        return False

    @property
    def available(self) -> bool:
        return self._is_warm_cook_mode()

    @property
    def device_info(self):
        return _device_info_for(self.hass, self._entry, self._device_id)

    async def _send_total(self, total_minutes: int) -> None:
        bucket = _bucket(self.hass, self._entry)
        client = bucket.get("client")
        if not client:
            return
        svc_dict: dict = {}
        coordinator = bucket.get("coordinator")
        if coordinator and coordinator.data:
            for svc in (coordinator.data.get(self._device_id, {}).get("item") or {}).get("services") or []:
                if isinstance(svc, dict):
                    if (svc.get("serviceId") or svc.get("id") or "") == self._service_id:
                        svc_dict = svc
                        break
        await client.async_send_service_command(
            device_id=self._device_id,
            service=svc_dict,
            command_type=CMD_INTEGER_SET,
            command_params={"value": total_minutes},
        )
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id),
                self._signal_update,
            )
        )
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_COOK_MODE_CHANGED.format(device_id=self._device_id),
                self._signal_update,
            )
        )

    @callback
    def _signal_update(self) -> None:
        self.async_write_ha_state()


class SmartHQAutoWarmHoursSelect(_SmartHQAutoWarmSelectBase):
    """Keep Warm Time \u2014 hours component (0 h \u2026 max_hours h)."""

    _attr_icon = "mdi:timer-outline"

    def __init__(self, hass, entry, device_id: str, service_id: str,
                 dev_name: str, max_minutes: int, unique_id: str) -> None:
        super().__init__(hass, entry, device_id, service_id, dev_name, unique_id)
        self._attr_name = f"{dev_name} Keep Warm Time Hours"
        max_h = max(1, max_minutes // 60)
        self._attr_options = [f"{h} h" for h in range(max_h + 1)]

    @property
    def current_option(self) -> str | None:
        p = self._pending_buf()
        if "hours" in p:
            return f"{p['hours']} h"
        total = self._get_total_minutes()
        if total is None:
            return None
        return f"{max(0, total // 60)} h"

    async def async_select_option(self, option: str) -> None:
        hours = int(option.split()[0])
        p = self._pending_buf()
        mins = p["minutes"] if "minutes" in p else (self._get_total_minutes() or 0) % 60
        p["hours"] = hours
        await self._send_total(hours * 60 + mins)
        _LOGGER.info("[WARM_TIME_H] %sh \u2192 total=%s min", hours, hours * 60 + mins)


class SmartHQAutoWarmMinutesSelect(_SmartHQAutoWarmSelectBase):
    """Keep Warm Time \u2014 minutes component (0 min \u2026 55 min, 5-minute steps)."""

    _attr_icon = "mdi:timer-sand"
    _OPTS: list[str] = [f"{m} min" for m in range(0, 60, 5)]

    def __init__(self, hass, entry, device_id: str, service_id: str,
                 dev_name: str, unique_id: str) -> None:
        super().__init__(hass, entry, device_id, service_id, dev_name, unique_id)
        self._attr_name = f"{dev_name} Keep Warm Time Minutes"
        self._attr_options = self._OPTS

    @property
    def current_option(self) -> str | None:
        p = self._pending_buf()
        raw = p.get("minutes")
        if raw is not None:
            return f"{(int(raw) // 5) * 5} min"
        total = self._get_total_minutes()
        if total is None:
            return None
        return f"{(total % 60 // 5) * 5} min"

    async def async_select_option(self, option: str) -> None:
        mins = int(option.split()[0])
        p = self._pending_buf()
        hours = p["hours"] if "hours" in p else max(0, (self._get_total_minutes() or 0) // 60)
        p["minutes"] = mins
        await self._send_total(hours * 60 + mins)
        _LOGGER.info("[WARM_TIME_MIN] %s min \u2192 total=%s min", mins, hours * 60 + mins)


# ---------------------------------------------------------------------------
# Generic integer time selects — for any writable INTEGER_SERVICE with
# integerUnits = minutes or hours (Early Alert Time, Keep Warm Notification, …)
# ---------------------------------------------------------------------------

class _SmartHQIntegerTimeBase(SelectEntity):
    """Base for integer-service time selects (reads/writes value directly)."""

    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(self, hass, entry, client, device_id: str, service_id: str,
                 dev_name: str, label: str, unique_id: str,
                 disabled_by_default: bool = False) -> None:
        self.hass = hass
        self._entry = entry
        self._client = client
        self._device_id = device_id
        self._service_id = service_id
        self._attr_name = strip_device_name(dev_name, label)
        self._attr_unique_id = unique_id
        self._attr_entity_registry_enabled_default = not disabled_by_default

    def _get_value(self) -> int | None:
        """Return current integer value (WS snapshot → coordinator fallback)."""
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        ws_val = (snap.get("services") or {}).get(self._service_id, {}).get("value")
        if ws_val is not None:
            return int(ws_val)
        bucket = _bucket(self.hass, self._entry)
        coordinator = bucket.get("coordinator")
        if coordinator and coordinator.data:
            for svc in (coordinator.data.get(self._device_id, {}).get("item") or {}).get("services") or []:
                if isinstance(svc, dict):
                    if (svc.get("serviceId") or svc.get("id") or "") == self._service_id:
                        v = (svc.get("state") or {}).get("value")
                        return int(v) if v is not None else None
        return None

    async def _send_value(self, value: int) -> None:
        if not self._client:
            return
        bucket = _bucket(self.hass, self._entry)
        svc_dict: dict = {}
        coordinator = bucket.get("coordinator")
        if coordinator and coordinator.data:
            for svc in (coordinator.data.get(self._device_id, {}).get("item") or {}).get("services") or []:
                if isinstance(svc, dict):
                    if (svc.get("serviceId") or svc.get("id") or "") == self._service_id:
                        svc_dict = svc
                        break
        await self._client.async_send_service_command(
            device_id=self._device_id,
            service=svc_dict,
            command_type=CMD_INTEGER_SET,
            command_params={"value": value},
        )
        self.async_write_ha_state()

    @property
    def device_info(self):
        return _device_info_for(self.hass, self._entry, self._device_id)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id),
                self._signal_update,
            )
        )

    @callback
    def _signal_update(self) -> None:
        self.async_write_ha_state()


class SmartHQIntegerTimeSingleSelect(_SmartHQIntegerTimeBase):
    """Single-unit time select: either hours-only or minutes-only.

    Used when:
      • integerUnits = hours  (e.g. warm.auto device.notice: 0-3 h)
      • integerUnits = minutes AND maximum <= 60  (single-hour range)
    """

    def __init__(self, hass, entry, client, device_id, service_id,
                 dev_name, label, svc_min: int, svc_max: int,
                 unit: str, step: int, unique_id: str,
                 disabled_by_default: bool = False) -> None:
        super().__init__(hass, entry, client, device_id, service_id,
                         dev_name, label, unique_id, disabled_by_default)
        self._unit = unit  # "h" or "min"
        self._step = step
        self._svc_min = svc_min
        self._svc_max = svc_max
        # Build static options list from range
        lo = (svc_min // step) * step
        self._attr_options = [
            f"{v} {unit}" for v in range(lo, svc_max + 1, step)
        ]
        self._attr_icon = "mdi:timer-outline" if unit == "h" else "mdi:timer-sand"

    @property
    def current_option(self) -> str | None:
        val = self._get_value()
        if val is None:
            return None
        rounded = (val // self._step) * self._step
        rounded = max(self._svc_min, min(self._svc_max, rounded))
        return f"{rounded} {self._unit}"

    async def async_select_option(self, option: str) -> None:
        val = int(option.split()[0])
        val = max(self._svc_min, min(self._svc_max, val))
        _LOGGER.info("[INT_TIME_SINGLE] %s %s → value=%s", val, self._unit, val)
        await self._send_value(val)


class SmartHQIntegerTimeSplitHoursSelect(_SmartHQIntegerTimeBase):
    """Hours component of an h+min pair backed by a single minutes-integer service.

    Used when integerUnits = minutes AND maximum > 60.
    Cooperates with SmartHQIntegerTimeSplitMinutesSelect via
    bucket["int_time_pending"][device_id][service_id].
    """

    _attr_icon = "mdi:timer-outline"

    def __init__(self, hass, entry, client, device_id, service_id,
                 dev_name, label, svc_min: int, svc_max: int,
                 unique_id: str, disabled_by_default: bool = False) -> None:
        super().__init__(hass, entry, client, device_id, service_id,
                         dev_name, label, unique_id, disabled_by_default)
        self._svc_min = svc_min
        self._svc_max = svc_max
        max_h = svc_max // 60
        self._attr_options = [f"{h} h" for h in range(max_h + 1)]

    def _pending_buf(self) -> dict:
        bucket = _bucket(self.hass, self._entry)
        return (bucket
                .setdefault("int_time_pending", {})
                .setdefault(self._device_id, {})
                .setdefault(self._service_id, {}))

    @property
    def current_option(self) -> str | None:
        p = self._pending_buf()
        if "hours" in p:
            return f"{p['hours']} h"
        total = self._get_value()
        if total is None:
            return None
        return f"{total // 60} h"

    async def async_select_option(self, option: str) -> None:
        hours = int(option.split()[0])
        p = self._pending_buf()
        mins = p["minutes"] if "minutes" in p else (self._get_value() or 0) % 60
        p["hours"] = hours
        total = max(self._svc_min, min(self._svc_max, hours * 60 + mins))
        _LOGGER.info("[INT_TIME_H] %sh → total=%s min", hours, total)
        await self._send_value(total)


class SmartHQIntegerTimeSplitMinutesSelect(_SmartHQIntegerTimeBase):
    """Minutes component of an h+min pair backed by a single minutes-integer service."""

    _attr_icon = "mdi:timer-sand"
    _OPTS: list[str] = [f"{m} min" for m in range(0, 60, 5)]

    def __init__(self, hass, entry, client, device_id, service_id,
                 dev_name, label, svc_min: int, svc_max: int,
                 unique_id: str, disabled_by_default: bool = False) -> None:
        super().__init__(hass, entry, client, device_id, service_id,
                         dev_name, label, unique_id, disabled_by_default)
        self._svc_min = svc_min
        self._svc_max = svc_max
        self._attr_options = self._OPTS

    def _pending_buf(self) -> dict:
        bucket = _bucket(self.hass, self._entry)
        return (bucket
                .setdefault("int_time_pending", {})
                .setdefault(self._device_id, {})
                .setdefault(self._service_id, {}))

    @property
    def current_option(self) -> str | None:
        p = self._pending_buf()
        if "minutes" in p:
            return f"{(int(p['minutes']) // 5) * 5} min"
        total = self._get_value()
        if total is None:
            return None
        return f"{(total % 60 // 5) * 5} min"

    async def async_select_option(self, option: str) -> None:
        mins = int(option.split()[0])
        p = self._pending_buf()
        hours = p["hours"] if "hours" in p else (self._get_value() or 0) // 60
        p["minutes"] = mins
        total = max(self._svc_min, min(self._svc_max, hours * 60 + mins))
        _LOGGER.info("[INT_TIME_MIN] %s min → total=%s min", mins, total)
        await self._send_value(total)

