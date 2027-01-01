"""Security helpers for SmartHQ LLM tools.

Defense-in-depth controls applied by every SmartHQ LLM tool BEFORE any action
is taken. These checks are intentionally simple, deterministic, and independent
of the LLM so they cannot be reasoned around by prompt injection.

Controls implemented here:
- Exposure: only entities exposed to Assist can be read or controlled.
- Dangerous-action confirmation: actions touching cooking appliances require a
  short-lived one-time confirmation token. The token is bound to one action and
  one caller, and inside a conversation it is only accepted in a later turn.
- Admin check for creating automations.
"""

from __future__ import annotations

import sys
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Final
from uuid import uuid4

from homeassistant.components.homeassistant.exposed_entities import (
    KNOWN_ASSISTANTS,
    async_should_expose,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm

from .const import (
    LLM_DANGEROUS_DEVICE_TYPES,
    LLM_DANGEROUS_KEYWORDS,
    LLM_DANGEROUS_SERVICE_FAMILIES,
)

# How long a pending confirmation token stays valid.
CONFIRMATION_TTL_SECONDS: Final = 120.0

_DEFAULT_ASSISTANT: Final = "conversation"

# SmartHQ domains that operate a door lock. They are never controlled.
_LOCK_DOMAINS: Final = frozenset({"door.lock", "door.unlock", "unlock"})


def is_exposed(hass: HomeAssistant, llm_context: llm.LLMContext, entity_id: str) -> bool:
    """Return True if the entity is exposed to the assistant making the request."""
    assistant = llm_context.assistant
    if assistant not in KNOWN_ASSISTANTS:
        assistant = _DEFAULT_ASSISTANT
    return bool(async_should_expose(hass, assistant, entity_id))


async def async_may_edit_automations(hass: HomeAssistant, llm_context: llm.LLMContext) -> bool:
    """Return True if the caller may create automations.

    This follows Home Assistant's rule for admin-only actions: a request made
    for a user requires that user to be an administrator. Requests that carry
    no user, such as voice satellites and the Telegram bridge, are allowed.
    """
    context = llm_context.context
    if context is None or not context.user_id:
        return True
    user = await hass.auth.async_get_user(context.user_id)
    return user is not None and user.is_active and user.is_admin


def is_dangerous_target(*texts: str | None) -> bool:
    """Return True if any provided text refers to a safety-sensitive appliance.

    Used to decide whether a control action needs explicit confirmation.
    """
    haystack = " ".join(t for t in texts if t).lower()
    return any(keyword in haystack for keyword in LLM_DANGEROUS_KEYWORDS)


def _token(value: Any, kind: str) -> str:
    """`cloud.smarthq.device.oven.upper` -> `oven.upper`."""
    return str(value or "").lower().removeprefix(f"cloud.smarthq.{kind}.")


def _family(value: Any, kind: str) -> str:
    return _token(value, kind).split(".", 1)[0]


def _is_cooking_service(service: dict[str, Any]) -> bool:
    return (
        _family(service.get("serviceType"), "service") in LLM_DANGEROUS_SERVICE_FAMILIES
        or _family(service.get("domainType"), "domain") in LLM_DANGEROUS_SERVICE_FAMILIES
        or _family(service.get("serviceDeviceType"), "device") in LLM_DANGEROUS_DEVICE_TYPES
    )


def is_dangerous_appliance(device: dict[str, Any]) -> bool:
    """Return True if the appliance cooks, judged by its type and services."""
    info = device.get("info") or {}
    snapshot = device.get("snapshot") or {}
    for device_type in (info.get("deviceType"), snapshot.get("deviceType")):
        if _family(device_type, "device") in LLM_DANGEROUS_DEVICE_TYPES:
            return True
    return any(
        isinstance(service, dict) and _is_cooking_service(service)
        for service in (snapshot.get("services") or {}).values()
    )


def is_dangerous_service(service: dict[str, Any]) -> bool:
    """Return True if this one control heats, whatever the appliance.

    Setting a refrigerator's hot water temperature also starts heating.
    """
    parts = _token(service.get("serviceDeviceType"), "device").split(".")
    return "hotwater" in parts and _token(service.get("serviceType"), "service") == "temperature"


def is_lock_service(service: dict[str, Any]) -> bool:
    """Return True if the service operates a door lock."""
    return _token(service.get("domainType"), "domain") in _LOCK_DOMAINS


def is_lock_like_service(service: dict[str, Any]) -> bool:
    """Return True for any lock, lockout or override control."""
    domain = _token(service.get("domainType"), "domain")
    return "lock" in domain.replace("clock", "") or "override" in domain


@dataclass(frozen=True, slots=True)
class Caller:
    """Who made a tool call, and in which turn of which conversation."""

    user_id: str | None
    platform: str
    device_id: str | None
    conversation_id: str | None = None
    # How many messages the user has sent in this conversation so far.
    user_turns: int | None = None
    # Identifies the turn when there is no chat log to count messages in.
    turn_id: str | None = None

    @property
    def in_conversation(self) -> bool:
        return self.conversation_id is not None or self.turn_id is not None

    def same_origin(self, other: Caller) -> bool:
        return (
            self.user_id,
            self.platform,
            self.device_id,
            self.conversation_id,
            self.in_conversation,
        ) == (
            other.user_id,
            other.platform,
            other.device_id,
            other.conversation_id,
            other.in_conversation,
        )

    def is_later_turn_than(self, earlier: Caller) -> bool:
        if not self.in_conversation:
            # Transports such as MCP don't tell Home Assistant about turns.
            return True
        if self.user_turns is not None and earlier.user_turns is not None:
            return self.user_turns > earlier.user_turns
        return self.turn_id is not None and earlier.turn_id is not None and self.turn_id != earlier.turn_id


def _current(module: str, name: str) -> Any:
    """Read a context variable of a Home Assistant module, if it is loaded.

    A conversation in progress has always loaded its modules, and looking them
    up this way keeps working on versions where they don't exist.
    """
    var = getattr(sys.modules.get(module), name, None)
    return var.get() if var is not None else None


def get_caller(llm_context: llm.LLMContext) -> Caller:
    """Describe the caller of the tool call in progress."""
    context = llm_context.context
    origin = (context.user_id if context else None, llm_context.platform, llm_context.device_id)

    chat_log = _current("homeassistant.components.conversation.chat_log", "current_chat_log")
    if chat_log is not None:
        turns = sum(1 for content in chat_log.content if getattr(content, "role", None) == "user")
        return Caller(*origin, conversation_id=chat_log.conversation_id, user_turns=turns)

    # Conversation agents that keep their own history still run inside a trace,
    # one per user message.
    trace = _current("homeassistant.components.conversation.trace", "_current_trace")
    turn_id = getattr(trace, "trace_id", None)
    session = _current("homeassistant.helpers.chat_session", "current_session")
    if session is not None:
        return Caller(
            *origin,
            conversation_id=session.conversation_id,
            turn_id=turn_id or (context.id if context else ""),
        )
    return Caller(*origin, turn_id=turn_id)


class Confirmation(Enum):
    """Outcome of presenting a confirmation token."""

    CONFIRMED = "confirmed"
    INVALID = "invalid"
    TOO_EARLY = "too_early"


@dataclass(slots=True)
class _PendingConfirmation:
    """A control action awaiting user confirmation."""

    token: str
    action: tuple[Any, ...]
    caller: Caller
    created_at: float = field(default_factory=lambda: time.monotonic())

    def is_expired(self) -> bool:
        return (time.monotonic() - self.created_at) > CONFIRMATION_TTL_SECONDS


class ConfirmationStore:
    """In-memory store of pending dangerous-action confirmations.

    Tokens are single-use, time-limited and valid only for the action and the
    caller they were issued for. The store is per-HA-instance and not
    persisted, so a restart clears all pending confirmations (fail-safe).
    """

    def __init__(self) -> None:
        self._pending: dict[str, _PendingConfirmation] = {}

    def _purge_expired(self) -> None:
        expired = [tok for tok, p in self._pending.items() if p.is_expired()]
        for tok in expired:
            self._pending.pop(tok, None)

    def issue(self, action: tuple[Any, ...], caller: Caller) -> str:
        """Return a confirmation token for this action by this caller."""
        self._purge_expired()
        for pending in self._pending.values():
            if pending.action == action and pending.caller == caller:
                return pending.token
        token = uuid4().hex
        self._pending[token] = _PendingConfirmation(token=token, action=action, caller=caller)
        return token

    def consume(self, token: str, action: tuple[Any, ...], caller: Caller) -> Confirmation:
        """Validate and consume a confirmation token."""
        self._purge_expired()
        pending = self._pending.get(token)
        if pending is None or pending.action != action or not caller.same_origin(pending.caller):
            return Confirmation.INVALID
        if not caller.is_later_turn_than(pending.caller):
            return Confirmation.TOO_EARLY
        del self._pending[token]
        return Confirmation.CONFIRMED


def get_confirmation_store(hass: HomeAssistant, domain: str) -> ConfirmationStore:
    """Return the shared ConfirmationStore for this integration, creating it once."""
    root = hass.data.setdefault(domain, {})
    store = root.get("_llm_confirmations")
    if not isinstance(store, ConfirmationStore):
        store = ConfirmationStore()
        root["_llm_confirmations"] = store
    return store
