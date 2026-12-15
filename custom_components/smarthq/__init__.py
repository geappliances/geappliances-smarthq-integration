# /config/custom_components/smarthq/__init__.py
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.device_registry import DeviceEntry

from .const import DOMAIN
from .coordinator import SmartHQCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["sensor", "number", "switch", "binary_sensor", "event", "select", "button", "climate", "water_heater", "light", "text"]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

_SENSITIVE_KEY_PARTS = ("mac", "serial", "email", "token", "password", "address")


def _redact_for_diagnose(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: "<redacted>"
            if str(key).lower().endswith("id") or any(part in str(key).lower() for part in _SENSITIVE_KEY_PARTS)
            else _redact_for_diagnose(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_for_diagnose(item) for item in value]
    return value


def _diagnose_service_details(services: Any, domain_contains: str) -> str:
    """List config and supportedCommands of services whose domainType contains the text."""
    needle = domain_contains.lower()
    blocks = []
    for svc in services if isinstance(services, list) else []:
        if not isinstance(svc, dict) or needle not in (svc.get("domainType") or "").lower():
            continue
        blocks.append(
            f"[{str(svc.get('serviceId') or svc.get('id') or '')[:12]}]\n"
            f"  type              : {svc.get('serviceType') or ''}\n"
            f"  domain            : {svc.get('domainType') or ''}\n"
            f"  supportedCommands : {svc.get('supportedCommands') or []}\n"
            f"  config            : {_redact_for_diagnose(svc.get('config') or {})}\n"
        )
    if not blocks:
        return f"[SERVICE CONFIG] no service domain contains '{domain_contains}'\n"
    return "[SERVICE CONFIG]\n" + "\n".join(blocks)


async def _maybe_await(x):
    """Await if x is a coroutine, else return as-is."""
    if asyncio.iscoroutine(x):
        return await x
    return x

async def _ws_start(ws) -> None:
    """Safely start ws regardless of start API."""
    if hasattr(ws, "async_start"):
        await ws.async_start()
        return
    if hasattr(ws, "start"):
        await _maybe_await(ws.start())
        return
    # Some implementations may use connect/use or other names
    if hasattr(ws, "connect"):
        await _maybe_await(ws.connect())
        return
    raise AttributeError("SmartHQWebsocket has no start/async_start/connect")

async def _ws_close(ws) -> None:
    """Safely close ws regardless of close API."""
    if hasattr(ws, "async_close"):
        await ws.async_close()
        return
    if hasattr(ws, "stop"):
        await _maybe_await(ws.stop())
        return
    if hasattr(ws, "close"):
        await _maybe_await(ws.close())
        return

async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up the SmartHQ component."""
    # Register OAuth2 implementation
    config_entry_oauth2_flow.async_register_implementation(
        hass,
        DOMAIN,
        config_entry_oauth2_flow.LocalOAuth2Implementation(
            hass,
            DOMAIN,
            client_id="YOUR_CLIENT_ID",  # Replace with actual Client ID
            client_secret="YOUR_CLIENT_SECRET",  # Replace with actual Client Secret
            authorize_url="https://accounts.brillion.geappliances.com/oauth2/auth",
            token_url="https://accounts.brillion.geappliances.com/oauth2/token",
        ),
    )
    return True

async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """SmartHQ: One-time bootstrap + WebSocket real-time updates."""
    # Shared bucket
    hass.data.setdefault(DOMAIN, {})
    bucket: Dict[str, Any] = {}
    hass.data[DOMAIN][entry.entry_id] = bucket

    # API
    from .api import SmartHQApi  # Lazy import
    api = SmartHQApi(hass, entry)
    bucket["api"] = api

    # Coordinator (no polling; one-time load at boot)
    coord = SmartHQCoordinator(hass, api)
    bucket["coord"] = coord
    bucket["coordinator"] = coord  # For compatibility with number.py, switch.py

    # Real-time reference store
    store: Dict[str, Any] = {}
    bucket["store"] = store

    # First load (devices/settings/snapshot)
    await coord.async_config_entry_first_refresh()

    # Reflect coordinator data to store
    for did, payload in (coord.data or {}).items():
        info = payload.get("info") or {}
        settings_list = payload.get("settings") or []
        
        # Extract services from GET /v2/device/{did} response
        item = payload.get("item") or {}
        services_raw = item.get("services") or []
        
        # Convert services array to {serviceId: state} map
        services_map = {}
        index_map = {}
        for svc in services_raw:
            sid = str(svc.get("serviceId") or "")
            stype = str(svc.get("serviceType") or "")
            dtype = str(svc.get("domainType") or "")
            state = svc.get("state") or {}
            
            if sid:
                # Store metadata as well (same structure as ws_client.py)
                full_state = dict(state) if isinstance(state, dict) else {}
                full_state["serviceType"] = stype
                full_state["domainType"] = dtype
                if "serviceDeviceType" in svc:
                    full_state["serviceDeviceType"] = svc["serviceDeviceType"]
                if "label" in svc:
                    full_state["label"] = svc["label"]
                if "name" in svc:
                    full_state["name"] = svc["name"]
                if "config" in svc:
                    full_state["config"] = svc["config"]
                services_map[sid] = full_state
            if stype and dtype and sid:
                index_map[(stype, dtype)] = sid
        
        snapshot = {
            "raw": item,
            "services": services_map,
            "index": index_map,
            "deviceType": item.get("deviceType"),  # Add deviceType for switch.py
        }
        
        store[did] = {
            "info": info,
            "presence": payload.get("presence") or {},
            "settings": settings_list,
            "metrics": payload.get("metrics") or {"instant": {}},
            "snapshot": snapshot,
        }
        
        _LOGGER.debug(
            "Device %s: info=%s settings=%d services=%d",
            did, info.get("nickname"), len(settings_list), len(services_map)
        )

    # WebSocket connection
    from .ws_client import SmartHQWebsocket  # Lazy import
    ws = SmartHQWebsocket(
        hass=hass,
        api=api,
        store=store,
        device_ids=list(store.keys()),
    )
    await _ws_start(ws)

    # Store with key expected by entities (switch.py looks up 'client')
    bucket["client"] = ws
    # Optional: provide 'ws' alias for legacy code compatibility
    bucket["ws"] = ws
    
    # Settings polling task
    # Interval: 10 minutes. The SmartHQ WebSocket does not push device#setting
    # events, so REST polling is required to catch changes made via the mobile
    # app. 10 min is sufficient for low-frequency notification/alert toggles
    # and reduces API traffic by ~95 % compared to the previous 30-second cadence.
    _SETTINGS_POLL_INTERVAL = 600  # seconds
    async def _poll_settings():
        """Poll device settings periodically since WebSocket doesn't push them."""
        from .dispatcher import SIGNAL_DEVICE_UPDATED
        from homeassistant.helpers.dispatcher import async_dispatcher_send

        while True:
            await asyncio.sleep(_SETTINGS_POLL_INTERVAL)
            try:
                for device_id in list(store.keys()):
                    try:
                        settings = await api.get_device_settings(device_id)
                        if settings:
                            old_settings = store.get(device_id, {}).get("settings", [])
                            # Detect changes
                            changed = False
                            if len(settings) != len(old_settings):
                                changed = True
                            else:
                                for new_s, old_s in zip(settings, old_settings):
                                    if new_s.get("current") != old_s.get("current"):
                                        changed = True
                                        break
                            
                            if changed:
                                store[device_id]["settings"] = settings
                                _LOGGER.info("[SETTINGS_POLL] Updated settings for %s", device_id[:8])
                                async_dispatcher_send(hass, SIGNAL_DEVICE_UPDATED.format(device_id=device_id))
                    except Exception as e:
                        _LOGGER.debug("[SETTINGS_POLL] Failed for %s: %s", device_id[:8], e)
            except Exception as e:
                _LOGGER.error("[SETTINGS_POLL] Error: %s", e)
    
    polling_task = entry.async_create_background_task(
        hass, _poll_settings(), "smarthq_settings_poll"
    )
    bucket["settings_polling_task"] = polling_task

    # Register debug dump service
    async def _async_dump_service(call):
        did = call.data.get("device_id")
        store = bucket.get("store") or {}
        if did:
            data = store.get(did, {})
            _LOGGER.warning("[DUMP] %s -> %s", did, data)
        else:
            _LOGGER.warning("[DUMP_ALL] %s", store)

    hass.services.async_register(DOMAIN, "dump", _async_dump_service)

    # ----- Device Diagnosis Service -----
    async def _async_diagnose_device(call):
        """Dump all services + state keys for a device as a persistent notification.

        Usage: smarthq.diagnose  data: {device_id: "<full-device-id>"}
        Omit device_id to list all known device IDs.
        Add domain_contains (for example "strategy") to also list the config and
        supportedCommands of the matching services.
        """
        target_did = call.data.get("device_id")
        domain_contains = str(call.data.get("domain_contains") or "")
        cur_store = bucket.get("store") or {}

        if not target_did:
            # Just list device IDs + nicknames
            lines = []
            for did, dev in cur_store.items():
                nick = (dev.get("info") or {}).get("nickname") or "?"
                svc_count = len((dev.get("snapshot") or {}).get("services") or {})
                lines.append(f"- {did}\n  nickname={nick}  services={svc_count}")
            msg = "Known devices:\n" + ("\n".join(lines) if lines else "  (none)")
            await hass.services.async_call(
                "persistent_notification", "create",
                {"title": "SmartHQ Diagnose – Device List", "message": msg,
                 "notification_id": "smarthq_diagnose_list"},
                blocking=False,
            )
            return

        dev = cur_store.get(target_did)
        if not dev:
            await hass.services.async_call(
                "persistent_notification", "create",
                {"title": "SmartHQ Diagnose – Not Found",
                 "message": f"device_id not in store:\n{target_did}",
                 "notification_id": "smarthq_diagnose_notfound"},
                blocking=False,
            )
            return

        snap = dev.get("snapshot") or {}
        services = snap.get("services") or {}
        lines = []

        # ── Coordinator raw item structure ──────────────────────────────────
        coord = bucket.get("coordinator")
        coord_item = {}
        if coord and coord.data:
            coord_device = coord.data.get(target_did) or {}
            coord_item = coord_device.get("item") or {}
        coord_top_keys = list(coord_item.keys()) if coord_item else []
        coord_svcs_raw = coord_item.get("services") if coord_item else None
        coord_svc_count = len(coord_svcs_raw) if isinstance(coord_svcs_raw, (list, dict)) else "N/A"
        first_svc_keys = list(coord_svcs_raw[0].keys()) if isinstance(coord_svcs_raw, list) and coord_svcs_raw else "N/A"
        lines.append(
            f"[COORDINATOR RAW ITEM]"
            f"  item_top_keys={coord_top_keys}"
            f"  services_type={type(coord_svcs_raw).__name__}"
            f"  services_count={coord_svc_count}"
            f"  first_svc_keys={first_svc_keys}\n"
        )
        lines.append("---\n")
        if domain_contains:
            lines.append(_diagnose_service_details(coord_svcs_raw, domain_contains))
            lines.append("---\n")

        for sid, st in services.items():
            if not isinstance(st, dict):
                continue
            stype = st.get("serviceType") or ""
            dom   = st.get("domainType") or ""
            # Collect all state keys (exclude metadata keys)
            meta = {"serviceType", "domainType", "serviceDeviceType", "label",
                    "name", "config", "disabled"}
            state_keys = {k: v for k, v in st.items() if k not in meta}
            lines.append(
                f"[{sid[:12]}]\n"
                f"  type   : {stype}\n"
                f"  domain : {dom}\n"
                f"  state  : {state_keys}\n"
            )

        nick = (dev.get("info") or {}).get("nickname") or "?"
        msg = (
            f"device: {target_did[:16]}…\n"
            f"nickname: {nick}\n"
            f"services: {len(services)}\n\n"
            + ("\n".join(lines) if lines else "  (no services)")
        )
        await hass.services.async_call(
            "persistent_notification", "create",
            {"title": f"SmartHQ Diagnose – {nick}",
             "message": msg,
             "notification_id": f"smarthq_diagnose_{target_did[:16]}"},
            blocking=False,
        )

    hass.services.async_register(DOMAIN, "diagnose", _async_diagnose_device)
    # ----- end Device Diagnosis -----

    # ----- Snapshot Debug Services -----
    root = hass.data.setdefault(DOMAIN, {})
    if not root.get("_services_registered"):

        async def _svc_alert_snapshot(call):
            """Display current store state as notification."""
            target_entry_id = call.data.get("entry_id")
            device_id = call.data.get("device_id")
            service_id_filter = call.data.get("service_id")

            target_bucket = None
            if target_entry_id:
                target_bucket = hass.data.get(DOMAIN, {}).get(target_entry_id)
            else:
                for eid, bkt in hass.data.get(DOMAIN, {}).items():
                    if isinstance(bkt, dict) and "store" in bkt:
                        target_bucket = bkt
                        target_entry_id = eid
                        break

            store = (target_bucket or {}).get("store") or {}
            dev = (store.get(device_id) or {}) if device_id else {}
            snap = dev.get("snapshot") or {}
            services = snap.get("services") or {}
            index = snap.get("index") or {}
            
            lines = []
            for sid, svc in services.items():
                if service_id_filter and sid != service_id_filter:
                    continue
                # Extract type/domain/label/mode/supportedModes
                stype = svc.get("serviceType") or ""
                dom = svc.get("domainType") or ""
                label = svc.get("label") or svc.get("name") or ""
                mode = svc.get("mode")
                cfg = svc.get("config") or {}
                sup = cfg.get("supportedModes") or []
                # Convert token array to clean string
                tokens = []
                for m in sup:
                    tokens.append(m if isinstance(m, str) else str(m.get("token")))
                # Reverse index (if available)
                rev = {v: k for k, v in index.items()} if isinstance(index, dict) else {}
                pair = rev.get(sid)  # ('cloud.smarthq.service.mode','cloud.smarthq.domain.light')
                lines.append(
                    f"- {sid}\n"
                    f"  type={stype}  domain={dom}  label={label}\n"
                    f"  index={pair}\n"
                    f"  mode={mode}\n"
                    f"  supportedModes={tokens}\n"
                )

            msg = (
                f"entry_id: {target_entry_id or 'none'}\n"
                f"device_id: {device_id or 'none'}\n"
                f"services_total: {len(services)}\n"
                f"detail:\n" + ("\n".join(lines) if lines else "  (no matching services)")
            )

            await hass.services.async_call(
                "persistent_notification", "create",
                {
                    "title": "SmartHQ Snapshot",
                    "message": msg,
                    "notification_id": f"smarthq_snapshot_{(target_entry_id or 'none')}_{device_id or 'none'}",
                },
                blocking=False,
            )

        hass.services.async_register(DOMAIN, "alert_snapshot", _svc_alert_snapshot)
        root["_services_registered"] = True
    # ----- end Snapshot Debug -----

    # Enable debug notification service
    async def _async_enable_debug_alerts(call):
        """Enable debug persistent notifications for WS messages."""
        store["_debug_alerts"] = True
        _LOGGER.warning("[DEBUG] WS message notifications enabled")

    async def _async_disable_debug_alerts(call):
        """Disable debug persistent notifications."""
        store["_debug_alerts"] = False
        _LOGGER.warning("[DEBUG] WS message notifications disabled")

    hass.services.async_register(DOMAIN, "enable_debug_alerts", _async_enable_debug_alerts)
    hass.services.async_register(DOMAIN, "disable_debug_alerts", _async_disable_debug_alerts)

    # Cavity Light service
    async def _async_set_cavity_light_mode(call):
        """Set cavity light brightness mode."""
        device_id = call.data.get("device_id")
        service_id = call.data.get("service_id")
        mode = call.data.get("mode")
        
        if not device_id or not service_id or not mode:
            _LOGGER.error("Missing required parameters for set_cavity_light_mode")
            return
        
        client = bucket.get("client") or bucket.get("ws")
        if client:
            await client.async_set_mode(device_id, service_id, mode)
            _LOGGER.info("Cavity light mode set: device=%s service=%s mode=%s", device_id[:8], service_id[:8], mode)
        else:
            _LOGGER.error("WebSocket client not available")

    hass.services.async_register(DOMAIN, "set_cavity_light_mode", _async_set_cavity_light_mode)

    # Register the SmartHQ LLM API once per HA instance (shared across entries).
    root = hass.data.setdefault(DOMAIN, {})
    if not root.get("_llm_unregister"):
        try:
            from homeassistant.helpers import llm  # Lazy import
            from .llm_api import SmartHQLLMAPI  # Lazy import

            root["_llm_unregister"] = llm.async_register_api(
                hass, SmartHQLLMAPI(hass)
            )
            _LOGGER.info("[INIT] Registered SmartHQ LLM API")
        except Exception as err:  # noqa: BLE001 - LLM API is optional
            _LOGGER.warning("[INIT] SmartHQ LLM API registration skipped: %s", err)

    # Load platforms
    _LOGGER.info("[INIT] Loading platforms: %s", PLATFORMS)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _LOGGER.info("[INIT] Platforms loaded successfully")

    # Assistant convenience layer (entity exposure + optional Telegram bridge).
    await _async_setup_messaging(hass, entry, bucket)

    # Reload this entry only when its user-facing options actually change so the
    # messaging layer reflects the new settings.
    #
    # Update listeners fire on ANY config-entry update, including when HA's
    # OAuth2Session persists a freshly refreshed access token into entry.data
    # (~hourly). Reloading on those token refreshes tore down and rebuilt every
    # platform, briefly marking all entities `unavailable`. Capture the current
    # options in a closure and skip the reload when they're unchanged (i.e. the
    # update was a silent token refresh, not an options edit). The closure is
    # scoped to this async_setup_entry call, so after a reload the new setup
    # naturally starts with fresh options — no stale state possible.
    _last_options: dict = dict(entry.options)

    async def _async_options_updated(
        hass: HomeAssistant, entry: ConfigEntry
    ) -> None:
        nonlocal _last_options
        if dict(entry.options) == _last_options:
            _LOGGER.debug(
                "SmartHQ entry updated without an options change "
                "(likely a token refresh); skipping reload"
            )
            return
        _last_options = dict(entry.options)
        await hass.config_entries.async_reload(entry.entry_id)

    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    _LOGGER.info("SmartHQ setup complete (devices=%d)", len(store))
    return True


async def _async_setup_messaging(
    hass: HomeAssistant, entry: ConfigEntry, bucket: Dict[str, Any]
) -> None:
    """Apply the opt-in assistant conveniences based on entry options."""
    from .const import (
        DEFAULT_OPTIONS,
        OPTION_AUTO_EXPOSE,
        OPTION_CONVERSATION_AGENT,
        OPTION_ENABLE_TELEGRAM,
        OPTION_TELEGRAM_CHAT_IDS,
    )
    from .llm_messaging import (
        SmartHQTelegramBridge,
        async_expose_entry_entities,
        async_enable_smarthq_api_on_agent,
        _parse_chat_ids,
    )

    opts = {**DEFAULT_OPTIONS, **(entry.options or {})}

    # 1. Expose this entry's appliance entities to Assist (default on).
    if opts.get(OPTION_AUTO_EXPOSE):
        try:
            async_expose_entry_entities(hass, entry.entry_id)
        except Exception as err:  # noqa: BLE001 - convenience only
            _LOGGER.warning("[INIT] Entity exposure skipped: %s", err)

    # 2. If an agent is selected, make sure the SmartHQ LLM API is enabled on
    #    it so appliance control works without a manual toggle.
    agent_id = (opts.get(OPTION_CONVERSATION_AGENT) or "").strip()
    if agent_id:
        try:
            async_enable_smarthq_api_on_agent(hass, agent_id)
        except Exception as err:  # noqa: BLE001 - convenience only
            _LOGGER.warning("[INIT] Could not auto-enable SmartHQ API: %s", err)

    # 3. Telegram bridge (opt-in; needs a conversation agent).
    if opts.get(OPTION_ENABLE_TELEGRAM) and agent_id:
        try:
            bridge = SmartHQTelegramBridge(
                hass,
                agent_id,
                _parse_chat_ids(opts.get(OPTION_TELEGRAM_CHAT_IDS) or ""),
            )
            bridge.async_start()
            bucket["telegram_bridge"] = bridge
        except Exception as err:  # noqa: BLE001 - convenience only
            _LOGGER.warning("[INIT] Telegram bridge setup failed: %s", err)
    elif opts.get(OPTION_ENABLE_TELEGRAM) and not agent_id:
        _LOGGER.warning(
            "[INIT] Telegram bridge enabled but no conversation agent "
            "selected; skipping. Set one in the SmartHQ integration options."
        )

async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: ConfigEntry, device_entry: DeviceEntry
) -> bool:
    """Allow deleting a device only when the SmartHQ account no longer reports it."""
    bucket = hass.data.get(DOMAIN, {}).get(entry.entry_id) or {}
    coordinator = bucket.get("coordinator")
    current = set(bucket.get("store") or {}) | set(getattr(coordinator, "data", None) or {})
    # Without a device list (entry not loaded, first fetch failed) nothing can be confirmed gone.
    if not current:
        return False
    return not any(
        domain == DOMAIN and device_id in current
        for domain, device_id in device_entry.identifiers
    )


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload entry and clean up resources."""
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    data = hass.data.get(DOMAIN, {}).pop(entry.entry_id, {})
    
    # Stop the Telegram bridge if it was running.
    bridge = data.get("telegram_bridge")
    if bridge is not None:
        try:
            bridge.async_stop()
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("Telegram bridge stop error: %s", e)

    # Cancel settings polling task
    polling_task = data.get("settings_polling_task")
    if polling_task and not polling_task.done():
        polling_task.cancel()
        try:
            await polling_task
        except asyncio.CancelledError:
            pass
    
    # Close WebSocket
    try:
        ws = data.get("client") or data.get("ws")
        if ws:
            await _ws_close(ws)
    except Exception as e:
        _LOGGER.debug("WebSocket close error: %s", e)

    # Unregister the LLM API once the last SmartHQ entry is removed.
    root = hass.data.get(DOMAIN, {})
    remaining_entries = [
        v for v in root.values() if isinstance(v, dict) and "store" in v
    ]
    if not remaining_entries:
        unregister = root.pop("_llm_unregister", None)
        if callable(unregister):
            try:
                unregister()
                _LOGGER.info("[UNLOAD] Unregistered SmartHQ LLM API")
            except Exception as e:  # noqa: BLE001
                _LOGGER.debug("LLM API unregister error: %s", e)
        root.pop("_llm_confirmations", None)

    return ok
