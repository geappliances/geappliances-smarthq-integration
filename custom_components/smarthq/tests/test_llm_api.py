"""Tests for the SmartHQ LLM tools, run against a loaded config entry."""

import asyncio
import copy
import os
from collections.abc import AsyncGenerator, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from types import SimpleNamespace
from unittest.mock import create_autospec, patch

import pytest
import yaml
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er, llm
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry, MockUser, async_mock_service

from custom_components.smarthq import llm_security
from custom_components.smarthq.api import SmartHQApi, SmartHQError
from custom_components.smarthq.const import DEFAULT_OPTIONS, DOMAIN, LLM_API_ID
from custom_components.smarthq.dispatcher import SIGNAL_DEVICE_UPDATED
from custom_components.smarthq.llm_automation import async_add_automation, build_completion_automation
from custom_components.smarthq.ws_client import SmartHQWebsocket

from .const import MOCK_CONFIG

RUN = "cloud.smarthq.type.runstatus."
END_ALERT = "cloud.smarthq.alert.endofcycle"
OPTIONAL = "cloud.smarthq.type.parameter.optional"


def _svc(sid, stype, domain, sdev, state=None, commands=(), config=None):
    return {
        "serviceId": sid,
        "serviceType": f"cloud.smarthq.service.{stype}",
        "domainType": f"cloud.smarthq.domain.{domain}",
        "serviceDeviceType": f"cloud.smarthq.device.{sdev}",
        "supportedCommands": [f"cloud.smarthq.command.{c}" for c in commands],
        "state": state or {},
        "config": config or {},
    }


def _toggle(sid, domain, sdev):
    return _svc(sid, "toggle", domain, sdev, {"on": False}, ["toggle.set"])


def _mode(sid, sdev):
    return _svc(
        sid,
        "mode",
        "volume",
        sdev,
        {"mode": "cloud.smarthq.type.mode.low"},
        ["mode.set"],
        {"supportedModes": ["cloud.smarthq.type.mode.low", "cloud.smarthq.type.mode.high"]},
    )


def _device(did, dtype, name, services, alerts=()):
    return {
        "deviceId": did,
        "deviceType": f"cloud.smarthq.device.{dtype}",
        "nickname": name,
        "model": "TEST",
        "alertTypes": list(alerts),
        "services": services,
    }


_COOK_CONFIG = {
    "cavityTemperatureSupported": OPTIONAL,
    "cavityTemperatureFahrenheitMinimum": 200,
    "cavityTemperatureFahrenheitMaximum": 450,
}

DEVICES = {
    "fridge1": _device(
        "fridge1",
        "refrigerator",
        "Fridge",
        [
            _toggle("turbo", "turbo", "refrigerator.freezer"),
            _toggle("lock", "controls.lock", "refrigerator"),
            _mode("vol", "refrigerator"),
            _svc(
                "num", "integer", "boost", "refrigerator", {"value": 5}, ["integer.set"], {"minimum": 0, "maximum": 10}
            ),
            _svc(
                "hot",
                "temperature",
                "setpoint",
                "refrigerator.hotwater",
                {"fahrenheit": 150},
                ["temperature.set"],
                {"fahrenheitMinimum": 90, "fahrenheitMaximum": 185},
            ),
            _svc("glow", "color", "light", "refrigerator", {"rgb": "#FF0000"}),
            _svc("unlock", "trigger", "door.unlock", "refrigerator", {}, ["trigger.do"]),
        ],
    ),
    # The name gives no hint that this is an oven.
    "oven1": _device(
        "oven1",
        "oven",
        "Kitchen Helper",
        [
            _svc("state", "cooking.state.v1", "cooking", "oven", {"runStatus": RUN + "off", "remoteEnable": True}),
            _svc("bake", "cooking.mode.v1", "cooking.bake", "oven", {}, ["cooking.mode.v1.set"], _COOK_CONFIG),
            _svc("roast", "cooking.mode.v1", "cooking.roast", "oven", {}, ["cooking.mode.v1.set"], _COOK_CONFIG),
            _toggle("power", "power", "oven"),
            _mode("ovol", "oven"),
        ],
    ),
    "washer1": _device(
        "washer1",
        "washer",
        "Washer",
        [
            _svc("lstate", "laundry.state.v1", "laundry", "washer", {"runStatus": RUN + "idle", "cycle": "x.y.normal"}),
            _toggle("steam", "laundry.powersteam", "washer"),
        ],
        [END_ALERT],
    ),
    "coffee1": _device(
        "coffee1",
        "coffeebrewer",
        "Coffee",
        [
            _svc("descale", "descale.v1", "descale", "coffeebrewer", {"runStatus": RUN + "off"}),
            _svc("brew", "coffeebrewer.v2", "brew", "coffeebrewer", {"runStatus": RUN + "off", "strength": 1}),
        ],
    ),
    "dish1": _device("dish1", "dishwasher", "Dishes", [_toggle("sound", "sound", "dishwasher")], [END_ALERT]),
    "dish2": _device(
        "dish2",
        "dishdrawer",
        "Drawers",
        [
            _svc(
                "top",
                "dishwasher.state.v1",
                "dishwasher",
                "dishdrawer",
                {"runStatus": RUN + "off"},
                ["dishwasher.state.v1.start"],
            ),
            _svc("bottom", "dishwasher.state.v1", "dishwasher", "dishdrawer", {"runStatus": RUN + "off"}),
        ],
    ),
}

SETTINGS = {"oven1": [{"id": "rule_1", "type": "BOOLEAN", "title": "Preheat Done", "current": True}]}


@pytest.fixture
def hass_config_dir(hass_tmp_config_dir: str) -> str:
    return hass_tmp_config_dir


class Home:
    """A loaded SmartHQ entry and helpers to call its tools."""

    def __init__(self, hass: HomeAssistant, entry: MockConfigEntry, api, ws) -> None:
        self.hass, self.entry, self.api, self.ws = hass, entry, api, ws
        self.bucket = hass.data[DOMAIN][entry.entry_id]

    def eid(self, domain: str, uid: str) -> str:
        entity_id = er.async_get(self.hass).async_get_entity_id(domain, DOMAIN, uid)
        assert entity_id, uid
        return entity_id

    def hide(self, entity_id: str) -> None:
        async_expose_entity(self.hass, "conversation", entity_id, False)

    async def call(self, tool: str, context: Context | None = None, platform: str = "test", **args):
        ctx = llm.LLMContext(
            platform=platform,
            context=context or Context(),
            language="en",
            assistant="conversation",
            device_id=None,
        )
        api = await llm.async_get_api(self.hass, LLM_API_ID, ctx)
        found = next(t for t in api.tools if t.name == f"smarthq_{tool}")
        result = await found.async_call(self.hass, llm.ToolInput(tool_name=found.name, tool_args=args), ctx)
        return result.data if hasattr(result, "data") else result

    async def control(self, entity_id: str, value="on", token: str | None = None, **kwargs):
        args = {"entity_id": entity_id, "value": value}
        if token is not None:
            args["confirm_token"] = token
        return await self.call("control_appliance", **args, **kwargs)

    async def automate(self, target: str, actions=None, **kwargs):
        actions = actions if actions is not None else [_on("light.lamp")]
        return await self.call(
            "create_completion_automation", name="When done", completion_entity=target, actions=actions, **kwargs
        )

    async def run_status(self, did: str, sid: str, status: str) -> None:
        self.bucket["store"][did]["snapshot"]["services"][sid]["runStatus"] = RUN + status
        async_dispatcher_send(self.hass, SIGNAL_DEVICE_UPDATED.format(device_id=did))
        await self.hass.async_block_till_done()

    def saved(self) -> list[dict]:
        path = self.hass.config.path("automations.yaml")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as handle:
            return yaml.safe_load(handle) or []


def _on(entity_id: str, **data) -> dict:
    step = {"action": f"{entity_id.split('.')[0]}.turn_on", "target": {"entity_id": entity_id}}
    if data:
        step["data"] = data
    return step


@pytest.fixture
async def home(hass: HomeAssistant) -> AsyncGenerator[Home]:
    assert await async_setup_component(hass, "homeassistant", {})
    devices = copy.deepcopy(DEVICES)
    api = create_autospec(SmartHQApi, instance=True)
    api.async_list_devices.return_value = list(devices.values())
    api.async_get_device_item.side_effect = lambda did: devices[did]
    api.get_device_settings.side_effect = lambda did: copy.deepcopy(SETTINGS.get(did, []))
    api.async_get_presence.return_value = {"presence": "ONLINE"}
    api.async_set_setting.return_value = True
    ws = create_autospec(SmartHQWebsocket, instance=True)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**MOCK_CONFIG, "token": {"access_token": "a", "refresh_token": "r", "expires_at": 9999999999}},
        options=DEFAULT_OPTIONS,
    )
    entry.add_to_hass(hass)
    with (
        patch("custom_components.smarthq.api.SmartHQApi", return_value=api),
        patch("custom_components.smarthq.ws_client.SmartHQWebsocket", return_value=ws),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield Home(hass, entry, api, ws)
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.fixture
async def lamp(hass: HomeAssistant, home: Home) -> list:
    """Automations loaded from automations.yaml, and a light to switch on."""
    with open(hass.config.path("configuration.yaml"), "w", encoding="utf-8") as handle:
        handle.write("automation: !include automations.yaml\n")
    with open(hass.config.path("automations.yaml"), "w", encoding="utf-8") as handle:
        handle.write("[]\n")
    assert await async_setup_component(hass, "automation", {"automation": []})
    hass.states.async_set("light.lamp", "off")
    async_expose_entity(hass, "conversation", "light.lamp", True)
    return async_mock_service(hass, "light", "turn_on")


class Conversation:
    """Stands in for Home Assistant's chat log, which CI can't import."""

    def __init__(self, conversation_id: str = "conv-1") -> None:
        self.log = SimpleNamespace(conversation_id=conversation_id, content=[SimpleNamespace(role="system")])
        self.var: ContextVar = ContextVar("current_chat_log", default=None)

    @contextmanager
    def turn(self) -> Generator[None]:
        self.log.content.append(SimpleNamespace(role="user"))
        token = self.var.set(self.log)
        try:
            yield
        finally:
            self.var.reset(token)
            self.log.content.append(SimpleNamespace(role="assistant"))


@pytest.fixture
def chat() -> Generator[Conversation]:
    conversation = Conversation()
    real = llm_security._current

    def current(module: str, name: str):
        return conversation.var.get() if name == "current_chat_log" else real(module, name)

    with patch.object(llm_security, "_current", current):
        yield conversation


# ---------------------------------------------------------------------------
# Discovery and exposure
# ---------------------------------------------------------------------------


async def test_list_and_status(home: Home) -> None:
    listed = await home.call("list_appliances")
    assert {a["name"] for a in listed["appliances"]} == {d["nickname"] for d in DEVICES.values()}
    assert "note" not in listed

    status = await home.call("get_appliance_status", appliance="fridge")
    entities = {e["entity_id"]: e for e in status["entities"]}
    assert entities[home.eid("switch", "fridge1_turbo_toggle")]["controllable"] is True
    assert entities[home.eid("select", "fridge1_vol_mode_select")]["options"] == ["Low", "High"]
    assert entities[home.eid("number", "fridge1_num_int_number")]["max"] == 10
    assert entities[home.eid("button", "fridge1_hot_hotwater_preset_tea")]["needs_confirmation"] is True
    assert entities[home.eid("light", "fridge1_glow_color_light")]["controllable"] is False
    assert entities[home.eid("button", "fridge1_unlock_trigger")]["controllable"] is False
    assert status["completion_entities"] == []


async def test_tool_result_marks_errors(hass: HomeAssistant, home: Home) -> None:
    ctx = llm.LLMContext(platform="test", context=Context(), language="en", assistant="conversation", device_id=None)
    api = await llm.async_get_api(hass, LLM_API_ID, ctx)
    tool = next(t for t in api.tools if t.name == "smarthq_get_appliance_status")
    result = await tool.async_call(hass, llm.ToolInput(tool_name=tool.name, tool_args={"appliance": "nope"}), ctx)
    assert isinstance(result, llm.ToolResult)
    assert result.error is True


async def test_hidden_entities_are_out_of_reach(home: Home) -> None:
    turbo = home.eid("switch", "fridge1_turbo_toggle")
    home.hide(turbo)

    status = await home.call("get_appliance_status", appliance="Fridge")
    assert turbo not in {e["entity_id"] for e in status["entities"]}
    services = {s["service_id"] for s in status["services"]}
    assert "turbo" not in services and "vol" in services

    result = await home.control(turbo)
    assert result["success"] is False and "not exposed" in result["error"]
    home.ws.async_set_toggle.assert_not_called()


async def test_hidden_aggregate_hides_its_services(home: Home) -> None:
    home.hide(home.eid("select", "oven1_bake_cooking_mode"))
    status = await home.call("get_appliance_status", appliance="Kitchen Helper")
    services = {s["service_id"] for s in status["services"]}
    assert not services & {"bake", "roast"}
    assert "state" in services


async def test_fully_hidden_appliance_disappears(hass: HomeAssistant, home: Home) -> None:
    for ent in er.async_entries_for_config_entry(er.async_get(hass), home.entry.entry_id):
        if "washer1" in ent.unique_id:
            home.hide(ent.entity_id)
    listed = await home.call("list_appliances")
    assert "Washer" not in {a["name"] for a in listed["appliances"]}
    assert "note" in listed
    assert (await home.call("get_appliance_status", appliance="Washer"))["success"] is False


# ---------------------------------------------------------------------------
# Control
# ---------------------------------------------------------------------------


async def test_control(home: Home) -> None:
    assert (await home.control(home.eid("switch", "fridge1_turbo_toggle"), "on"))["success"] is True
    home.ws.async_set_toggle.assert_awaited_once_with(device_id="fridge1", service_id="turbo", on=True)

    assert (await home.control(home.eid("select", "fridge1_vol_mode_select"), "high"))["success"] is True
    home.ws.async_set_mode.assert_awaited_once_with("fridge1", "vol", "cloud.smarthq.type.mode.high")

    number = home.eid("number", "fridge1_num_int_number")
    assert (await home.control(number, 7))["success"] is True
    for bad in (11, "nan", "lots", None):
        assert (await home.control(number, bad))["success"] is False
    assert home.ws.async_send_service_command.await_count == 1


async def test_control_refuses_other_entities(hass: HomeAssistant, home: Home) -> None:
    hass.states.async_set("switch.other", "off")
    for entity_id in (
        "switch.other",
        home.eid("light", "fridge1_glow_color_light"),
        home.eid("button", "fridge1_unlock_trigger"),
        home.eid("sensor", "washer1_lstate_laundry_run_status"),
    ):
        assert (await home.control(entity_id))["success"] is False
    assert (await home.call("control_appliance", entity_id=5))["success"] is False


async def test_unavailable_entity_is_an_error(hass: HomeAssistant, home: Home) -> None:
    turbo = home.eid("switch", "fridge1_turbo_toggle")
    hass.states.async_set(turbo, "unavailable")
    result = await home.control(turbo)
    assert result["success"] is False and "unavailable" in result["error"]


async def test_failed_commands_are_reported(home: Home) -> None:
    home.ws.async_dishwasher_state_command.side_effect = SmartHQError("boom")
    home.ws.async_set_toggle.side_effect = SmartHQError("boom")
    home.api.async_set_setting.return_value = False
    for entity_id in (
        home.eid("button", "dish2_top_dw_start"),
        home.eid("switch", "fridge1_turbo_toggle"),
        home.eid("switch", "oven1_rule_1_setting"),
    ):
        result = await home.control(entity_id, "off")
        assert result["success"] is False and "Failed to control" in result["error"], entity_id


async def test_command_rejected_in_a_200_response(hass: HomeAssistant) -> None:
    api = SmartHQApi(hass, MockConfigEntry(domain=DOMAIN))
    reply = {"success": False, "outcome": "cloud.smarthq.outcome.timeout"}
    with patch.object(api, "_request_json", return_value=reply), pytest.raises(SmartHQError, match="timeout"):
        await api.async_send_command("d", "s", "m", "t", {"commandType": "c"})
    with patch.object(api, "_request_json", return_value={"success": True}):
        assert await api.async_send_command("d", "s", "m", "t", {"commandType": "c"}) == {"success": True}


# ---------------------------------------------------------------------------
# Confirmation
# ---------------------------------------------------------------------------


def test_danger_detection() -> None:
    def device(dtype="appliance", **service):
        return {"info": {"deviceType": f"cloud.smarthq.device.{dtype}"}, "snapshot": {"services": {"s": service}}}

    assert llm_security.is_dangerous_appliance(device("microwave"))
    assert llm_security.is_dangerous_appliance(device(serviceType="cloud.smarthq.service.cooktop.sousvide"))
    assert llm_security.is_dangerous_appliance(device(domainType="cloud.smarthq.domain.cooking.cavity.upper"))
    assert llm_security.is_dangerous_appliance(device(serviceDeviceType="cloud.smarthq.device.oven.upper"))
    assert not llm_security.is_dangerous_appliance(
        device("washer", serviceType="cloud.smarthq.service.laundry.state.v1")
    )


async def test_confirmation_needs_a_later_turn(home: Home, chat: Conversation) -> None:
    power = home.eid("switch", "oven1_power_toggle")
    with chat.turn():
        first = await home.control(power)
        assert first["needs_confirmation"] is True
        token = first["confirm_token"]
        again = await home.control(power, token=token)
        assert again["needs_confirmation"] is True and again["confirm_token"] == token
    home.ws.async_set_toggle.assert_not_called()

    with chat.turn():
        assert (await home.control(power, token=token))["success"] is True
        # Single use.
        assert (await home.control(power, token=token))["needs_confirmation"] is True
    home.ws.async_set_toggle.assert_awaited_once()


async def test_token_is_bound_to_action_and_caller(home: Home, chat: Conversation) -> None:
    power = home.eid("switch", "oven1_power_toggle")
    volume = home.eid("select", "oven1_ovol_mode_select")
    with chat.turn():
        token = (await home.control(power, "on"))["confirm_token"]
    with chat.turn():
        assert (await home.control(power, "off", token))["needs_confirmation"] is True
        assert (await home.control(volume, "High", token))["needs_confirmation"] is True
        assert (await home.control(power, "on", token, context=Context(user_id="someone")))["needs_confirmation"]
        assert (await home.control(power, "on", token, platform="other"))["needs_confirmation"] is True
    # Outside the conversation, and in another one.
    assert (await home.control(power, "on", token))["needs_confirmation"] is True
    chat.log.conversation_id = "conv-2"
    with chat.turn():
        assert (await home.control(power, "on", token))["needs_confirmation"] is True
    home.ws.async_set_toggle.assert_not_called()
    home.ws.async_set_mode.assert_not_called()


async def test_token_expires(home: Home) -> None:
    power = home.eid("switch", "oven1_power_toggle")
    token = (await home.control(power))["confirm_token"]
    later = llm_security.time.monotonic() + llm_security.CONFIRMATION_TTL_SECONDS + 1
    with patch.object(llm_security, "time", SimpleNamespace(monotonic=lambda: later)):
        assert (await home.control(power, token=token))["needs_confirmation"] is True


async def test_invalid_value_is_rejected_before_confirming(home: Home) -> None:
    result = await home.control(home.eid("select", "oven1_ovol_mode_select"), "loud")
    assert "needs_confirmation" not in result
    assert result["options"] == ["Low", "High"]


async def test_confirmation_outside_conversations(home: Home) -> None:
    tea = home.eid("button", "fridge1_hot_hotwater_preset_tea")
    token = (await home.control(tea, "press"))["confirm_token"]
    home.ws.async_send_service_command.assert_not_called()
    assert (await home.control(tea, "go", token))["success"] is True
    home.ws.async_send_service_command.assert_awaited_once()


async def test_agents_without_chat_log_need_a_later_turn(home: Home) -> None:
    power = home.eid("switch", "oven1_power_toggle")
    trace = {"id": "t1"}

    def current(module: str, name: str):
        return SimpleNamespace(trace_id=trace["id"]) if name == "_current_trace" else None

    with patch.object(llm_security, "_current", current):
        token = (await home.control(power))["confirm_token"]
        assert (await home.control(power, token=token))["needs_confirmation"] is True
        trace["id"] = "t2"
        assert (await home.control(power, token=token))["success"] is True


async def test_start_cooking_confirms_staged_settings(home: Home, chat: Conversation) -> None:
    start = home.eid("button", "oven1_oven1_start_cooking")
    mode = home.eid("select", "oven1_bake_cooking_mode")
    temp = home.eid("select", "oven1_oven1_smoker_temp")

    assert "cook mode" in (await home.control(start))["error"]

    with chat.turn():
        assert (await home.control(mode, "Bake"))["success"] is True
        first = await home.control(start)
        assert first["settings"]["mode"] == "bake"
        assert "temperature" in first["settings"]

    with chat.turn():
        # Changing a staged value voids the earlier confirmation.
        options = home.hass.states.get(temp).attributes["options"]
        assert (await home.control(temp, options[-1]))["success"] is True
        second = await home.control(start, token=first["confirm_token"])
        assert second["needs_confirmation"] is True
        assert second["settings"]["temperature"] == options[-1]
    home.ws.async_set_cooking_mode.assert_not_called()

    with chat.turn():
        assert (await home.control(start, token=second["confirm_token"]))["success"] is True
    kwargs = home.ws.async_set_cooking_mode.await_args.kwargs
    assert kwargs["mode_token"] == "cloud.smarthq.domain.cooking.bake"
    assert kwargs["cavity_temp_f"] >= 449


async def test_notification_settings_need_no_confirmation(home: Home) -> None:
    assert (await home.control(home.eid("switch", "oven1_rule_1_setting"), "off"))["success"] is True


# ---------------------------------------------------------------------------
# Completion automations
# ---------------------------------------------------------------------------


async def test_laundry_completion_fires_once_per_cycle(home: Home, lamp: list) -> None:
    result = await home.automate("Washer")
    assert result["success"] is True, result
    assert result["trigger_entity"] == home.eid("sensor", "washer1_lstate_laundry_run_status")
    assert home.hass.states.get(result["automation_entity"]).state == "on"
    assert home.saved()[0]["id"] == result["automation_id"]

    for status in ("delayed", "idle", "endofcycle", "idle", "active", "paused"):
        await home.run_status("washer1", "lstate", status)
    assert len(lamp) == 0
    for status in ("active", "endofcycle", "idle"):
        await home.run_status("washer1", "lstate", status)
    assert len(lamp) == 1


async def test_cooking_and_coffee_completion(home: Home, lamp: list) -> None:
    oven = home.eid("sensor", "oven1_state_run_status")
    assert (await home.automate(oven))["trigger_entity"] == oven
    coffee = home.eid("sensor", f"{DOMAIN}:coffee1:sensor:brew:runStatus")
    status = await home.call("get_appliance_status", appliance="Coffee")
    assert status["completion_entities"] == [coffee]
    # Any other entity of the appliance resolves to its run status.
    assert (await home.automate(home.eid("button", "coffee1_brew_brew_start")))["trigger_entity"] == coffee

    for did, sid in (("oven1", "state"), ("coffee1", "brew")):
        await home.run_status(did, sid, "active")
        await home.run_status(did, sid, "off")
    assert len(lamp) == 2


async def test_several_run_statuses(home: Home, lamp: list) -> None:
    result = await home.automate("Drawers")
    assert len(result["trigger_entities"]) == 2
    await home.run_status("dish2", "bottom", "active")
    await home.run_status("dish2", "bottom", "complete")
    assert len(lamp) == 1


async def test_end_of_cycle_alert_fallback(hass: HomeAssistant, home: Home, lamp: list) -> None:
    result = await home.automate("Dishes")
    assert result["trigger_entity"] == home.eid("event", f"{DOMAIN}:dish1:alert_event")

    for minute, alert in enumerate(("startofcycle", "endofcycle.minutesleft.5", "endofcycle", "endofcycle")):
        hass.bus.async_fire(
            "smarthq_alert",
            {
                "device_id": "dish1",
                "alert_type": f"cloud.smarthq.alert.{alert}",
                "active": True,
                "data": {"lastAlertTime": f"2026-10-27T13:0{minute}:00Z"},
            },
        )
        await hass.async_block_till_done()
        await asyncio.sleep(0.005)  # Event states have millisecond resolution.
    assert len(lamp) == 2


async def test_trigger_must_be_an_exposed_completion_signal(hass: HomeAssistant, home: Home, lamp: list) -> None:
    hass.states.async_set("binary_sensor.front_door", "off")
    for target in ("binary_sensor.front_door", "Fridge", "", "nothing"):
        assert (await home.automate(target))["success"] is False, target

    sensor = home.eid("sensor", "washer1_lstate_laundry_run_status")
    home.hide(sensor)
    for target in ("Washer", sensor):
        assert "exposed" in (await home.automate(target))["error"]
    assert home.saved() == []


async def test_only_admins_create_automations(
    home: Home, lamp: list, hass_admin_user: MockUser, hass_read_only_user: MockUser
) -> None:
    for user_id in (hass_read_only_user.id, "unknown-user"):
        result = await home.automate("Washer", context=Context(user_id=user_id))
        assert "administrator" in result["error"]
    assert home.saved() == []
    assert (await home.automate("Washer", context=Context(user_id=hass_admin_user.id)))["success"] is True


async def test_allowed_actions_are_normalized(hass: HomeAssistant, home: Home, lamp: list) -> None:
    for domain, service in (
        ("light", "turn_off"),
        ("media_player", "turn_on"),
        ("media_player", "volume_set"),
        ("notify", "mobile_app_phone"),
        ("notify", "send_message"),
        ("persistent_notification", "create"),
        ("script", "turn_on"),
        ("scene", "turn_on"),
        ("tts", "speak"),
        ("assist_satellite", "announce"),
    ):
        async_mock_service(hass, domain, service)
    for entity_id in ("media_player.tv", "script.party", "scene.evening"):
        hass.states.async_set(entity_id, "off")
        async_expose_entity(hass, "conversation", entity_id, True)
    for entity_id in ("notify.phone", "tts.cloud", "assist_satellite.kitchen"):
        hass.states.async_set(entity_id, "unknown")

    steam = home.eid("switch", "washer1_steam_toggle")
    blink = {
        "repeat": {
            "count": 5,
            "sequence": [
                {"service": "light.turn_on", "target": {"entity_id": "light.lamp"}},
                {"delay": {"seconds": 0.5}},
                {"service": "light.turn_off", "entity_id": "light.lamp"},
                {"delay": "00:00:01"},
            ],
        }
    }
    actions = [
        blink,
        {"action": "homeassistant.turn_on", "data": {"entity_id": f"media_player.tv, {steam}"}},
        _on("light.lamp", brightness_pct=50, rgb_color=[255, 0, 0]),
        {
            "action": "media_player.volume_set",
            "target": {"entity_id": ["media_player.tv"]},
            "data": {"volume_level": 0.3},
        },
        {"action": "notify.mobile_app_phone", "data": {"message": "Laundry done", "title": "Washer"}},
        {"action": "notify.send_message", "target": {"entity_id": "notify.phone"}, "data": {"message": "Done"}},
        {"action": "persistent_notification.create", "data": {"message": "Done"}},
        {"action": "script.party"},
        {"scene": "scene.evening"},
        {
            "action": "tts.speak",
            "target": {"entity_id": "tts.cloud"},
            "data": {"media_player_entity_id": "media_player.tv", "message": "Done"},
        },
        {
            "action": "assist_satellite.announce",
            "target": {"entity_id": "assist_satellite.kitchen"},
            "data": {"message": "Done"},
        },
    ]
    result = await home.automate("Washer", actions)
    assert result["success"] is True, result
    saved = home.saved()[0]["actions"]
    assert saved[0]["repeat"]["sequence"][2] == {"action": "light.turn_off", "target": {"entity_id": "light.lamp"}}
    assert saved[1:3] == [_on("media_player.tv"), _on(steam)]
    assert saved[8:10] == [_on("script.party"), _on("scene.evening")]


DISALLOWED_STEPS = [
    {"action": "lock.unlock", "target": {"entity_id": "lock.front"}},
    {"action": "lock.unlock", "target": {"area_id": "hall"}},
    {"action": "light.turn_on", "target": {"device_id": "abc"}},
    {"action": "light.turn_on", "target": {"entity_id": "all"}},
    {"action": "light.turn_on"},
    {"action": "light.turn_on", "target": {"entity_id": "lock.front"}},
    {"action": "light.turn_on", "target": {"entity_id": "light.missing"}},
    {"action": "light.turn_on", "target": {"entity_id": "light.hidden"}},
    {"action": "light.turn_on", "target": {"entity_id": "light.lamp"}, "data": {"area_id": "hall"}},
    {"action": "light.turn_on", "target": {"entity_id": "light.lamp"}, "data": {"color_name": "{{ 'red' }}"}},
    {"action": "homeassistant.turn_on", "target": {"entity_id": "cover.garage"}},
    {"action": "homeassistant.restart"},
    {"action": "shell_command.wipe"},
    {"action": "{{ 'lock.unlock' }}"},
    {"action": "scene.apply", "data": {"entities": {"lock.front": "unlocked"}}},
    {"action": "script.turn_on", "target": {"entity_id": "script.party"}, "data": {"variables": {"a": 1}}},
    {"action": "script.reload"},
    {"action": "notify.mobile_app_phone", "data": {"message": "command_dnd", "data": {"command": "off"}}},
    {"action": "notify.mobile_app_phone", "data": {"message": "command_screen_on"}},
    {"action": "notify.mobile_app_phone", "data": {"message": "{{ states('sensor.secret') }}"}},
    {"action": "notify.mobile_app_phone", "data": {"message": "hi", "target": "x"}},
    {"action": "notify.mobile_app_phone", "data": {}},
    {"action": "notify.unknown", "data": {"message": "hi"}},
    {"action": "tts.speak", "target": {"entity_id": "tts.cloud"}, "data": {"message": "hi"}},
    {"event": "something"},
    {"device_id": "abc", "domain": "lock", "type": "unlock"},
    {"choose": []},
    {"delay": "{{ 5 }}"},
    {"delay": "soon"},
    {"delay": 7200},
    {"repeat": {"while": [], "sequence": [{"delay": 1}]}},
    {"repeat": {"count": 1000, "sequence": [{"delay": 1}]}},
    {"repeat": {"count": 2, "sequence": [{"repeat": {"count": 2, "sequence": [{"delay": 1}]}}]}},
    {"repeat": {"count": 2, "sequence": [{"action": "lock.unlock", "entity_id": "lock.front"}]}},
    "light.turn_on",
]


async def test_disallowed_actions(hass: HomeAssistant, home: Home, lamp: list) -> None:
    for domain, service in (
        ("lock", "unlock"),
        ("cover", "turn_on"),
        ("shell_command", "wipe"),
        ("scene", "apply"),
        ("script", "turn_on"),
        ("script", "reload"),
        ("notify", "mobile_app_phone"),
        ("tts", "speak"),
    ):
        async_mock_service(hass, domain, service)
    for entity_id in ("lock.front", "cover.garage", "script.party", "tts.cloud", "light.hidden"):
        hass.states.async_set(entity_id, "off")
        async_expose_entity(hass, "conversation", entity_id, entity_id != "light.hidden")

    for actions in [*([step] for step in DISALLOWED_STEPS), [{"delay": 1}] * 21]:
        result = await home.automate("Washer", actions)
        assert result["success"] is False, actions
        # Everything else is refused by the allowlist itself.
        if "does not exist" in result["error"]:
            assert "notify.unknown" in str(actions) or "light.missing" in str(actions), actions
    assert home.saved() == []


async def test_sensitive_appliance_controls_cannot_be_automated(hass: HomeAssistant, home: Home, lamp: list) -> None:
    power = home.eid("switch", "oven1_power_toggle")
    hass.states.async_set("switch.group", "off", {"entity_id": [power]})
    hass.states.async_set("scene.dinner", "unknown", {"entity_id": [power]})
    async_mock_service(hass, "scene", "turn_on")
    for target in (power, "switch.group", "scene.dinner", home.eid("switch", "fridge1_lock_toggle")):
        result = await home.automate("Washer", [_on(target)])
        assert "safety-sensitive" in result["error"], target


async def test_invalid_service_data_is_rejected(hass: HomeAssistant, home: Home, lamp: list) -> None:
    assert await async_setup_component(hass, "fan", {})
    hass.states.async_set("fan.ceiling", "off")
    result = await home.automate("Washer", [_on("fan.ceiling", percentage=500)])
    assert "Invalid data for fan.turn_on" in result["error"]
    assert (await home.automate("Washer", [_on("fan.ceiling", percentage=50)]))["success"]


async def test_failed_reload_rolls_back(hass: HomeAssistant, home: Home, lamp: list) -> None:
    async_mock_service(hass, "automation", "reload", raise_exception=HomeAssistantError("broken"))
    result = await home.automate("Washer")
    assert "broken" in result["error"]
    assert home.saved() == []

    # A reload that loads nothing, as when configuration.yaml omits the file.
    async_mock_service(hass, "automation", "reload")
    result = await home.automate("Washer")
    assert "did not load" in result["error"]
    assert home.saved() == []


async def test_invalid_config_is_not_saved(hass: HomeAssistant, home: Home, lamp: list) -> None:
    config = build_completion_automation("x", "x", ["sensor.x"], [{"nonsense": True}])
    with pytest.raises(Exception):  # noqa: B017
        await async_add_automation(hass, config)
    assert home.saved() == []
