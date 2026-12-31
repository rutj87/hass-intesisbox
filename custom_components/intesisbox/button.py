"""Diagnostic buttons for an IntesisBox device."""

from __future__ import annotations

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.const import EntityCategory

from . import IntesisBoxConfigEntry
from .entity import IntesisBoxEntity
from .intesisbox import IntesisBox

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass, entry: IntesisBoxConfigEntry, async_add_entities
) -> None:
    """Add diagnostic buttons for a config entry."""
    controller = entry.runtime_data
    async_add_entities(
        [
            IntesisBoxRefreshButton(controller, entry.title),
            IntesisBoxReconnectButton(controller, entry.title),
        ]
    )


class IntesisBoxRefreshButton(IntesisBoxEntity, ButtonEntity):
    """Force an immediate full status refresh (GET,1:*) from the gateway."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "refresh_state"

    def __init__(self, controller: IntesisBox, device_name: str) -> None:
        """Set up the refresh state button."""
        super().__init__(controller, device_name)
        self._attr_unique_id = f"{controller.device_mac_address}-refresh_state"

    async def async_press(self) -> None:
        """Request an immediate status refresh."""
        await self._controller.async_refresh()


class IntesisBoxReconnectButton(IntesisBoxEntity, ButtonEntity):
    """Force the controller to close and re-establish its TCP socket."""

    _attr_device_class = ButtonDeviceClass.RESTART
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "reconnect"

    def __init__(self, controller: IntesisBox, device_name: str) -> None:
        """Set up the reconnect button."""
        super().__init__(controller, device_name)
        self._attr_unique_id = f"{controller.device_mac_address}-reconnect"

    @property
    def available(self) -> bool:
        """Always available so the user can force a reconnect when offline."""
        return True

    async def async_press(self) -> None:
        """Trigger an immediate reconnect."""
        await self._controller.async_reconnect()
