"""Build and persist LLM-generated appliance-completion automations.

This module lets an LLM tool create a *persistent* Home Assistant automation
that runs when a SmartHQ appliance finishes its current cycle/run. The
automation is appended to the instance's ``automations.yaml`` (the same file the
UI automation editor manages) and then reloaded, so it shows up in the UI and
survives restarts.

Actions proposed by the LLM are never stored as given. Each step is checked
against an allowlist and rebuilt from the accepted values only.

Writing is done off the event loop (executor), with a backup copy and an atomic
replace, so a malformed write cannot corrupt the existing automations file.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import math
import os
import re
import shutil
from collections.abc import Callable
from typing import Any

import yaml
from homeassistant.core import Context, HomeAssistant, valid_entity_id
from homeassistant.helpers import config_validation as cv, entity_registry as er, llm

from .const import DOMAIN
from .llm_security import is_exposed

_LOGGER = logging.getLogger(__name__)

AUTOMATIONS_FILE = "automations.yaml"
_BACKUP_SUFFIX = ".llmbak"

# ---------------------------------------------------------------------------
# Completion trigger
# ---------------------------------------------------------------------------

RUN_STATUS_PREFIX = "cloud.smarthq.type.runstatus."
# A cycle is over when the run status goes from one of these...
RUNNING_STATUSES = ("active", "in.progress", "paused")
# ...to one of these. "delayed" is in neither list: cancelling a delayed start
# is not a finished cycle.
FINISHED_STATUSES = ("endofcycle", "complete", "off", "idle", "standby", "stopped")
COMPLETION_EVENT = "endofcycle"


def _run_states(statuses: tuple[str, ...], raw: bool) -> list[str]:
    """Spell run statuses the way the sensor reports them."""
    if raw:
        return [RUN_STATUS_PREFIX + status for status in statuses]
    return [status.rsplit(".", 1)[-1].upper() for status in statuses]


def build_completion_automation(
    auto_id: str,
    alias: str,
    trigger_entities: list[str],
    actions: list[Any],
    *,
    raw_status: bool = False,
) -> dict[str, Any]:
    """Build a standard HA automation dict triggered by appliance completion.

    ``trigger_entities`` are run-status sensors, or a single alert event entity.
    ``raw_status`` says the sensors report full SmartHQ tokens.
    """
    entity_id: str | list[str] = trigger_entities[0] if len(trigger_entities) == 1 else list(trigger_entities)
    conditions: list[dict[str, Any]] = []
    if trigger_entities[0].startswith("event."):
        trigger: dict[str, Any] = {
            "trigger": "state",
            "entity_id": entity_id,
            "not_from": "unavailable",
            "not_to": ["unavailable", "unknown"],
        }
        conditions.append(
            {
                "condition": "template",
                "value_template": (
                    "{{ trigger.from_state is not none and "
                    f"trigger.to_state.attributes.get('event_type') == '{COMPLETION_EVENT}' }}}}"
                ),
            }
        )
    else:
        trigger = {
            "trigger": "state",
            "entity_id": entity_id,
            "from": _run_states(RUNNING_STATUSES, raw_status),
            "to": _run_states(FINISHED_STATUSES, raw_status),
        }
    return {
        "id": auto_id,
        "alias": alias,
        "description": "Created automatically from a natural-language request.",
        "triggers": [trigger],
        "conditions": conditions,
        "actions": actions,
    }


# ---------------------------------------------------------------------------
# Action allowlist
# ---------------------------------------------------------------------------

MAX_STEPS = 20
MAX_TARGETS = 20
MAX_REPEAT = 60
MAX_EXECUTED_STEPS = 300
MAX_TOTAL_DELAY_SECONDS = 3600
MAX_TEXT_LENGTH = 500

_TEMPLATE_RE = re.compile(r"\{[{%#]")
# The companion apps treat these messages as commands to the phone.
_NOTIFY_COMMAND_RE = re.compile(r"^(command_|clear_notification$|remove_channel$|request_location_update$)", re.I)


class ActionNotAllowed(ValueError):
    """An action step is outside what an LLM-created automation may do."""


def check_text(value: Any, what: str, max_length: int = MAX_TEXT_LENGTH) -> str:
    """Return a plain, template-free string."""
    if not isinstance(value, str) or not value.strip():
        raise ActionNotAllowed(f"{what} must be a non-empty string.")
    value = value.strip()
    if len(value) > max_length:
        raise ActionNotAllowed(f"{what} is longer than {max_length} characters.")
    if _TEMPLATE_RE.search(value):
        raise ActionNotAllowed(f"{what} cannot contain templates.")
    return value


_text = check_text


def _message(value: Any, what: str) -> str:
    value = check_text(value, what)
    if _NOTIFY_COMMAND_RE.match(value):
        raise ActionNotAllowed(f"{what} cannot be a device command.")
    return value


def _number(value: Any, what: str) -> int | float:
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            raise ActionNotAllowed(f"{what} must be a number.") from None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ActionNotAllowed(f"{what} must be a number.")
    if isinstance(value, float) and not math.isfinite(value) or abs(value) > 1_000_000:
        raise ActionNotAllowed(f"{what} is out of range.")
    return value


def _boolean(value: Any, what: str) -> bool:
    if isinstance(value, str) and value.lower() in ("true", "false"):
        return value.lower() == "true"
    if not isinstance(value, bool):
        raise ActionNotAllowed(f"{what} must be true or false.")
    return value


def _numbers(value: Any, what: str) -> list[int | float]:
    if not isinstance(value, (list, tuple)) or not 1 <= len(value) <= 5:
        raise ActionNotAllowed(f"{what} must be a short list of numbers.")
    return [_number(item, what) for item in value]


_Field = Callable[[Any, str], Any]
_Fields = dict[str, _Field]

_LIGHT_OFF: _Fields = {"transition": _number, "flash": _text}
_LIGHT_ON: _Fields = {
    **_LIGHT_OFF,
    "brightness": _number,
    "brightness_pct": _number,
    "color_name": _text,
    "color_temp_kelvin": _number,
    "rgb_color": _numbers,
    "rgbw_color": _numbers,
    "rgbww_color": _numbers,
    "hs_color": _numbers,
    "xy_color": _numbers,
    "effect": _text,
}
_FAN_ON: _Fields = {"percentage": _number, "preset_mode": _text}
_NOTIFICATION: _Fields = {"message": _message, "title": _text}
_SWITCHING: dict[str, _Fields] = {"turn_on": {}, "turn_off": {}, "toggle": {}}

# Actions on entities, with the data fields each accepts.
_ENTITY_ACTIONS: dict[str, dict[str, _Fields]] = {
    "light": {"turn_on": _LIGHT_ON, "toggle": _LIGHT_ON, "turn_off": _LIGHT_OFF},
    "switch": _SWITCHING,
    "input_boolean": _SWITCHING,
    "fan": {
        "turn_on": _FAN_ON,
        "toggle": {},
        "turn_off": {},
        "set_percentage": {"percentage": _number},
        "set_preset_mode": {"preset_mode": _text},
    },
    "media_player": {
        **_SWITCHING,
        "media_play": {},
        "media_pause": {},
        "media_play_pause": {},
        "media_stop": {},
        "media_next_track": {},
        "media_previous_track": {},
        "volume_up": {},
        "volume_down": {},
        "volume_set": {"volume_level": _number},
        "volume_mute": {"is_volume_muted": _boolean},
        "select_source": {"source": _text},
    },
    "scene": {"turn_on": {"transition": _number}},
    "script": _SWITCHING,
    "notify": {"send_message": _NOTIFICATION},
    "tts": {"speak": {"message": _text, "language": _text, "cache": _boolean}},
    "assist_satellite": {"announce": {"message": _text, "preannounce": _boolean}},
}

# Domains that only deliver a message. Home Assistant doesn't expose them to
# Assist by default, so they are usable without being exposed. For tts.speak
# the media player that speaks still has to be exposed.
_DELIVERY_DOMAINS = frozenset({"notify", "tts", "assist_satellite"})

_REQUIRED_FIELDS = {
    "notify.send_message": "message",
    "tts.speak": "message",
    "assist_satellite.announce": "message",
}

ALLOWED_ACTIONS_SUMMARY = (
    "turn_on/turn_off/toggle for light, switch, fan, media_player, input_boolean and script; "
    "scene.turn_on; media_player playback, volume and select_source; "
    "notify.<service> and persistent_notification.create with only 'message' and 'title'; "
    "tts.speak (with media_player_entity_id); assist_satellite.announce; "
    f"'delay'; and 'repeat' with a 'count' up to {MAX_REPEAT}"
)

_IGNORED_STEP_KEYS = {"alias", "metadata"}
_CALL_STEP_KEYS = {"action", "service", "target", "data", "entity_id"} | _IGNORED_STEP_KEYS


def _reject_unknown(mapping: dict[str, Any], allowed: set[str] | frozenset[str], what: str) -> None:
    unknown = sorted(str(key) for key in mapping if key not in allowed)
    if unknown:
        accepted = ", ".join(sorted(allowed)) or "nothing"
        raise ActionNotAllowed(f"Unsupported {what}: {', '.join(unknown)}. Accepted: {accepted}.")


def _as_mapping(value: Any, what: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ActionNotAllowed(f"{what} must be an object.")
    return dict(value)


class _ActionChecker:
    """Validates and rebuilds the action list of one automation."""

    def __init__(
        self,
        hass: HomeAssistant,
        llm_context: llm.LLMContext,
        forbidden: Callable[[str], bool],
    ) -> None:
        self._hass = hass
        self._llm_context = llm_context
        self._forbidden = forbidden
        self._steps = 0
        self._executed = 0
        self._delay = 0.0

    def check(self, actions: Any) -> list[dict[str, Any]]:
        return self._sequence(actions, multiplier=1, nested=False)

    def _sequence(self, actions: Any, *, multiplier: int, nested: bool) -> list[dict[str, Any]]:
        if isinstance(actions, dict):
            actions = [actions]
        if not isinstance(actions, list) or not actions:
            raise ActionNotAllowed("Actions must be a non-empty list of action steps.")
        self._steps += len(actions)
        if self._steps > MAX_STEPS:
            raise ActionNotAllowed(f"At most {MAX_STEPS} action steps are allowed.")
        result: list[dict[str, Any]] = []
        for step in actions:
            if not isinstance(step, dict):
                raise ActionNotAllowed("Each action step must be an object.")
            if "repeat" in step:
                if nested:
                    raise ActionNotAllowed("Repeat steps cannot be nested.")
                result.append(self._repeat(step))
                continue
            self._executed += multiplier
            if self._executed > MAX_EXECUTED_STEPS:
                raise ActionNotAllowed(f"The automation would run more than {MAX_EXECUTED_STEPS} steps.")
            if "delay" in step:
                result.append(self._delay_step(step, multiplier))
            elif "scene" in step:
                _reject_unknown(step, {"scene"} | _IGNORED_STEP_KEYS, "key in a scene step")
                result.extend(self._call({"action": "scene.turn_on", "entity_id": step["scene"]}))
            elif "action" in step or "service" in step:
                result.extend(self._call(step))
            else:
                raise ActionNotAllowed(
                    f"Unsupported action step with keys: {', '.join(map(str, step)) or 'none'}. "
                    f"Allowed: {ALLOWED_ACTIONS_SUMMARY}."
                )
        return result

    def _repeat(self, step: dict[str, Any]) -> dict[str, Any]:
        _reject_unknown(step, {"repeat"} | _IGNORED_STEP_KEYS, "key in a repeat step")
        repeat = _as_mapping(step["repeat"], "'repeat'")
        _reject_unknown(repeat, {"count", "sequence"}, "key in 'repeat'")
        count = _number(repeat.get("count"), "Repeat 'count'")
        if count != int(count) or not 1 <= count <= MAX_REPEAT:
            raise ActionNotAllowed(f"Repeat 'count' must be a whole number from 1 to {MAX_REPEAT}.")
        count = int(count)
        sequence = self._sequence(repeat.get("sequence"), multiplier=count, nested=True)
        return {"repeat": {"count": count, "sequence": sequence}}

    def _delay_step(self, step: dict[str, Any], multiplier: int) -> dict[str, Any]:
        _reject_unknown(step, {"delay"} | _IGNORED_STEP_KEYS, "key in a delay step")
        delay = step["delay"]
        if isinstance(delay, dict):
            _reject_unknown(delay, {"hours", "minutes", "seconds", "milliseconds"}, "key in 'delay'")
            delay = {key: _number(value, f"Delay '{key}'") for key, value in delay.items()}
        elif isinstance(delay, str):
            delay = check_text(delay, "'delay'", 20)
        else:
            delay = _number(delay, "'delay'")
        try:
            seconds = cv.positive_time_period(delay).total_seconds()
        except Exception:  # noqa: BLE001 - any parse failure is an invalid delay
            raise ActionNotAllowed(f"Invalid delay: {delay!r}.") from None
        self._delay += seconds * multiplier
        if self._delay > MAX_TOTAL_DELAY_SECONDS:
            raise ActionNotAllowed(f"Delays add up to more than {MAX_TOTAL_DELAY_SECONDS // 60} minutes.")
        return {"delay": delay}

    def _call(self, step: dict[str, Any]) -> list[dict[str, Any]]:
        _reject_unknown(step, _CALL_STEP_KEYS, "key in an action step")
        if "action" in step and "service" in step:
            raise ActionNotAllowed("Give either 'action' or 'service', not both.")
        action = check_text(step.get("action", step.get("service")), "The action name", 255).lower()
        if not valid_entity_id(action):
            raise ActionNotAllowed(f"'{action}' is not a valid action name.")
        domain, service = action.split(".", 1)

        target = _as_mapping(step.get("target"), "'target'")
        if set(target) - {"entity_id"}:
            raise ActionNotAllowed("Only 'entity_id' targets are supported. List the entities to control explicitly.")
        data = _as_mapping(step.get("data"), "'data'")
        given = [source["entity_id"] for source in (step, target, data) if source.get("entity_id") is not None]
        data.pop("entity_id", None)
        if len(given) > 1:
            raise ActionNotAllowed("Give 'entity_id' in one place only.")
        entities = given[0] if given else None

        if action == "persistent_notification.create" or (domain == "notify" and service != "send_message"):
            if entities is not None:
                raise ActionNotAllowed(f"{action} takes no target. Use notify.send_message for notify entities.")
            self._require_service(domain, service)
            fields = self._fields(action, data, _NOTIFICATION, required="message")
            self._check_schema(domain, service, fields)
            return [{"action": action, "data": fields}]

        if domain == "homeassistant" and service in _SWITCHING:
            # Rewrite to the domain's own action so the allowlist applies.
            by_domain: dict[str, list[str]] = {}
            for entity_id in self._entity_ids(entities, action):
                by_domain.setdefault(entity_id.split(".", 1)[0], []).append(entity_id)
            return [self._entity_call(target_domain, service, ids, data) for target_domain, ids in by_domain.items()]

        if domain == "script" and service not in (*_SWITCHING, "reload"):
            # script.<name> runs that script.
            if entities is not None:
                raise ActionNotAllowed(f"{action} takes no target.")
            return [self._entity_call("script", "turn_on", [action], data)]

        if service not in _ENTITY_ACTIONS.get(domain, {}):
            raise ActionNotAllowed(f"Action '{action}' is not allowed. Allowed: {ALLOWED_ACTIONS_SUMMARY}.")
        return [self._entity_call(domain, service, self._entity_ids(entities, action), data)]

    def _entity_call(self, domain: str, service: str, entity_ids: list[str], data: dict[str, Any]) -> dict[str, Any]:
        action = f"{domain}.{service}"
        allowed = _ENTITY_ACTIONS.get(domain, {}).get(service)
        if allowed is None:
            raise ActionNotAllowed(f"Action '{action}' is not allowed. Allowed: {ALLOWED_ACTIONS_SUMMARY}.")
        self._require_service(domain, service)
        for entity_id in entity_ids:
            self._check_target(entity_id, domain)

        data = dict(data)
        players: list[str] | None = None
        if action == "tts.speak":
            players = self._entity_ids(data.pop("media_player_entity_id", None), action)
            for player in players:
                self._check_target(player, "media_player")
        fields = self._fields(action, data, allowed, required=_REQUIRED_FIELDS.get(action))
        if players is not None:
            fields["media_player_entity_id"] = players[0] if len(players) == 1 else players

        self._check_schema(domain, service, {**fields, "entity_id": entity_ids})
        step: dict[str, Any] = {
            "action": action,
            "target": {"entity_id": entity_ids[0] if len(entity_ids) == 1 else entity_ids},
        }
        if fields:
            step["data"] = fields
        return step

    def _fields(self, action: str, data: dict[str, Any], allowed: _Fields, *, required: str | None) -> dict[str, Any]:
        _reject_unknown(data, set(allowed), f"data for {action}")
        if required and required not in data:
            raise ActionNotAllowed(f"{action} needs '{required}' in 'data'.")
        return {key: allowed[key](value, f"'{key}'") for key, value in data.items()}

    def _require_service(self, domain: str, service: str) -> None:
        if not self._hass.services.has_service(domain, service):
            raise ActionNotAllowed(f"Action '{domain}.{service}' does not exist.")

    def _check_schema(self, domain: str, service: str, data: dict[str, Any]) -> None:
        registered = self._hass.services.async_services().get(domain, {}).get(service)
        schema = getattr(registered, "schema", None)
        if schema is None:
            return
        try:
            schema(copy.deepcopy(data))
        except Exception as err:  # noqa: BLE001 - report any validation failure
            raise ActionNotAllowed(f"Invalid data for {domain}.{service}: {err}") from None

    @staticmethod
    def _entity_ids(value: Any, action: str) -> list[str]:
        if value is None:
            raise ActionNotAllowed(f"{action} needs an explicit 'entity_id' target.")
        if isinstance(value, str):
            value = value.split(",")
        if not isinstance(value, (list, tuple)) or not value:
            raise ActionNotAllowed(f"{action} needs an explicit 'entity_id' target.")
        if len(value) > MAX_TARGETS:
            raise ActionNotAllowed(f"At most {MAX_TARGETS} entities can be targeted in one step.")
        entity_ids: list[str] = []
        for item in value:
            entity_id = check_text(item, "'entity_id'", 255).lower()
            if not valid_entity_id(entity_id):
                raise ActionNotAllowed(f"'{entity_id}' is not an entity_id. List the entities explicitly.")
            if entity_id not in entity_ids:
                entity_ids.append(entity_id)
        return entity_ids

    def _check_target(self, entity_id: str, domain: str) -> None:
        if entity_id.split(".", 1)[0] != domain:
            raise ActionNotAllowed(f"'{entity_id}' is not a {domain} entity.")
        if self._hass.states.get(entity_id) is None:
            raise ActionNotAllowed(f"Entity '{entity_id}' does not exist.")
        if domain not in _DELIVERY_DOMAINS and not is_exposed(self._hass, self._llm_context, entity_id):
            raise ActionNotAllowed(f"Entity '{entity_id}' is not exposed to voice assistants.")
        if any(self._forbidden(member) for member in self._with_members(entity_id)):
            raise ActionNotAllowed(
                f"'{entity_id}' controls a safety-sensitive appliance and cannot be automated by this tool."
            )

    def _with_members(self, entity_id: str) -> set[str]:
        """The entity and everything it controls through groups, scenes or wrappers."""
        registry = er.async_get(self._hass)
        seen: set[str] = set()
        todo = [entity_id]
        while todo:
            current = todo.pop()
            if current in seen:
                continue
            seen.add(current)
            state = self._hass.states.get(current)
            if state is not None:
                for key in ("entity_id", "group_entities"):
                    members = state.attributes.get(key)
                    if isinstance(members, (list, tuple, set, frozenset)):
                        todo.extend(member for member in members if isinstance(member, str))
            entry = registry.async_get(current)
            if entry is not None and entry.platform == "switch_as_x" and entry.config_entry_id:
                config_entry = self._hass.config_entries.async_get_entry(entry.config_entry_id)
                wrapped = config_entry.options.get("entity_id") if config_entry else None
                if isinstance(wrapped, str):
                    try:
                        todo.append(er.async_validate_entity_id(registry, wrapped))
                    except Exception:  # noqa: BLE001 - the wrapped entity is gone
                        pass
        return seen


def check_actions(
    hass: HomeAssistant,
    llm_context: llm.LLMContext,
    actions: Any,
    forbidden: Callable[[str], bool],
) -> list[dict[str, Any]]:
    """Return a clean copy of the actions, or raise ActionNotAllowed.

    ``forbidden`` names entities that must not be automated, directly or
    through a group or scene.
    """
    return _ActionChecker(hass, llm_context, forbidden).check(actions)


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def _load_automations(path: str) -> list[Any]:
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle)
    if data is None:
        return []
    if not isinstance(data, list):
        raise ValueError("automations.yaml does not contain a list")
    return data


def _save_automations(path: str, data: list[Any], backup: bool = True) -> None:
    if backup and os.path.exists(path):
        shutil.copy2(path, path + _BACKUP_SUFFIX)
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        yaml.safe_dump(data, handle, allow_unicode=True, sort_keys=False)
    os.replace(tmp_path, path)


def _remove_automation(path: str, auto_id: str) -> None:
    data = _load_automations(path)
    _save_automations(
        path, [item for item in data if not (isinstance(item, dict) and item.get("id") == auto_id)], False
    )


def _write_lock(hass: HomeAssistant) -> asyncio.Lock:
    root = hass.data.setdefault(DOMAIN, {})
    lock = root.get("_llm_automation_lock")
    if lock is None:
        lock = root["_llm_automation_lock"] = asyncio.Lock()
    return lock


async def async_add_automation(
    hass: HomeAssistant, automation_config: dict[str, Any], context: Context | None = None
) -> str:
    """Append an automation to automations.yaml, load it and return its entity_id."""
    from homeassistant.components.automation.config import async_validate_config_item  # noqa: PLC0415

    if not hass.services.has_service("automation", "reload"):
        raise ValueError("Home Assistant automations are not set up")

    new_id = automation_config["id"]
    # Validate a copy: the stored config keeps its plain form, as the editor does.
    await async_validate_config_item(hass, new_id, copy.deepcopy(automation_config))

    path = hass.config.path(AUTOMATIONS_FILE)
    async with _write_lock(hass):
        data = await hass.async_add_executor_job(_load_automations, path)
        if any(isinstance(item, dict) and item.get("id") == new_id for item in data):
            raise ValueError(f"An automation with id '{new_id}' already exists")

        data.append(automation_config)
        await hass.async_add_executor_job(_save_automations, path, data)
        try:
            await hass.services.async_call("automation", "reload", {}, blocking=True, context=context)
            entity_id = er.async_get(hass).async_get_entity_id("automation", "automation", new_id)
            if entity_id is None:
                raise ValueError(
                    "Home Assistant did not load the automation. "
                    "Check that configuration.yaml includes automations.yaml"
                )
        except Exception:
            await hass.async_add_executor_job(_remove_automation, path, new_id)
            raise
    _LOGGER.info("Created automation id=%s alias=%s", new_id, automation_config.get("alias"))
    return entity_id
