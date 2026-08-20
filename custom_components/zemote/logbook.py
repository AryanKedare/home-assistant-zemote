"""Describe Zemote lock-access events in Home Assistant Activity."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.components.logbook import (
    LOGBOOK_ENTRY_ENTITY_ID,
    LOGBOOK_ENTRY_MESSAGE,
    LOGBOOK_ENTRY_NAME,
)
from homeassistant.core import Event, HomeAssistant, callback

from .const import DOMAIN, EVENT_LOCK_ACCESS


@callback
def async_describe_events(
    hass: HomeAssistant,
    async_describe_event: Callable[
        [str, str, Callable[[Event], dict[str, Any]]],
        None,
    ],
) -> None:
    """Register Zemote access events with Home Assistant Logbook."""

    @callback
    def async_describe_lock_access(event: Event) -> dict[str, Any]:
        """Describe one Zemote lock access event."""
        data = event.data
        entity_id = data.get("entity_id")
        actor = str(data.get("actor") or data.get("subject") or "Unknown").strip()

        state = hass.states.get(entity_id) if entity_id else None
        name = state.name if state is not None else "Zemote Lock"

        result: dict[str, Any] = {
            LOGBOOK_ENTRY_NAME: name,
            LOGBOOK_ENTRY_MESSAGE: f"unlocked by {actor or 'Unknown'}",
        }
        if entity_id:
            result[LOGBOOK_ENTRY_ENTITY_ID] = entity_id
        return result

    async_describe_event(DOMAIN, EVENT_LOCK_ACCESS, async_describe_lock_access)
