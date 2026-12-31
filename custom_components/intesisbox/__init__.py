"""IntesisBox Climate Platform."""

from __future__ import annotations

import logging

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import (
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.storage import Store

from .intesisbox import DEFAULT_PORT, IntesisBox, IntesisBoxCommandError

_LOGGER = logging.getLogger(__name__)

DOMAIN = "intesisbox"
CONF_ENABLE_SWING = "enable_swing"
CONF_TWO_STAGE_FAN = "two_stage_fan"
CONF_TEMPERATURE_STEP = "temperature_step"
CONF_HEAT_MAX_TEMP = "heat_max_temp"
CONF_COOL_MIN_TEMP = "cool_min_temp"

DEFAULT_TEMPERATURE_STEP = 0.5
DEFAULT_HEAT_MAX_TEMP = 28.0

SERVICE_SET_TEMPERATURE_LIMITS = "set_temperature_limits"
SERVICE_REFRESH_STATE = "refresh_state"

ATTR_MIN_TEMP = "min_temp"
ATTR_MAX_TEMP = "max_temp"

STORAGE_VERSION = 1

# climate first: it is the entity people look for. The sensors, fault indicator,
# and diagnostic buttons attach to the same device.
PLATFORMS = ["climate", "binary_sensor", "sensor", "button"]

# Seconds to wait for the device to answer ID and every LIMITS query before
# giving up and letting Home Assistant retry the entry.
SETUP_TIMEOUT = 30

# The controller lives on the entry for the entry's lifetime. Every platform
# reads it from here, so there is no hand-maintained dict in hass.data to keep
# in step with setup and unload.
type IntesisBoxConfigEntry = ConfigEntry[IntesisBox]

SET_LIMITS_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_MIN_TEMP): vol.Coerce(float),
        vol.Required(ATTR_MAX_TEMP): vol.Coerce(float),
    },
    extra=vol.ALLOW_EXTRA,
)

REFRESH_STATE_SCHEMA = vol.Schema({}, extra=vol.ALLOW_EXTRA)


def _learned_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, list[str]]]:
    """Return the storage helper for learned per-entry device quirks."""
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.learned")


def _resolve_target_entries(
    hass: HomeAssistant, call: ServiceCall
) -> list[IntesisBoxConfigEntry]:
    """Resolve targeted entity_ids / device_ids to loaded IntesisBox entries."""
    entry_ids: set[str] = set()

    raw_entities = call.data.get("entity_id")
    if isinstance(raw_entities, str):
        entity_ids = [raw_entities]
    elif isinstance(raw_entities, list):
        entity_ids = [e for e in raw_entities if isinstance(e, str)]
    else:
        entity_ids = []

    ent_reg = er.async_get(hass)
    for entity_id in entity_ids:
        ent = ent_reg.async_get(entity_id)
        if ent and ent.config_entry_id:
            entry_ids.add(ent.config_entry_id)

    raw_devices = call.data.get("device_id")
    if isinstance(raw_devices, str):
        device_ids = [raw_devices]
    elif isinstance(raw_devices, list):
        device_ids = [d for d in raw_devices if isinstance(d, str)]
    else:
        device_ids = []

    dev_reg = dr.async_get(hass)
    for device_id in device_ids:
        dev = dev_reg.async_get(device_id)
        if dev:
            entry_ids.update(dev.config_entries)

    loaded: list[IntesisBoxConfigEntry] = [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED
        and (not entry_ids or entry.entry_id in entry_ids)
    ]

    if entry_ids and not loaded:
        raise ServiceValidationError(
            "No loaded IntesisBox device matched the specified target."
        )
    if not loaded:
        raise ServiceValidationError("No loaded IntesisBox devices are available.")
    return loaded


def _async_register_services(hass: HomeAssistant) -> None:
    """Register domain services once."""

    async def _handle_set_limits(call: ServiceCall) -> None:
        min_temp: float = call.data[ATTR_MIN_TEMP]
        max_temp: float = call.data[ATTR_MAX_TEMP]
        if min_temp >= max_temp:
            raise ServiceValidationError(
                "Minimum temperature must be less than maximum temperature."
            )
        entries = _resolve_target_entries(hass, call)
        for entry in entries:
            try:
                await entry.runtime_data.async_set_temperature_limits(
                    min_temp, max_temp
                )
            except (IntesisBoxCommandError, ValueError) as exc:
                raise HomeAssistantError(str(exc)) from exc

    async def _handle_refresh(call: ServiceCall) -> None:
        entries = _resolve_target_entries(hass, call)
        for entry in entries:
            await entry.runtime_data.async_refresh()

    if not hass.services.has_service(DOMAIN, SERVICE_SET_TEMPERATURE_LIMITS):
        hass.services.async_register(
            DOMAIN,
            SERVICE_SET_TEMPERATURE_LIMITS,
            _handle_set_limits,
            schema=SET_LIMITS_SCHEMA,
        )
    if not hass.services.has_service(DOMAIN, SERVICE_REFRESH_STATE):
        hass.services.async_register(
            DOMAIN,
            SERVICE_REFRESH_STATE,
            _handle_refresh,
            schema=REFRESH_STATE_SCHEMA,
        )


def _async_unregister_services_if_unused(
    hass: HomeAssistant, unloading_entry_id: str
) -> None:
    """Remove domain services when the last config entry unloads."""
    remaining = [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.entry_id != unloading_entry_id
        and entry.state is ConfigEntryState.LOADED
    ]
    if remaining:
        return
    if hass.services.has_service(DOMAIN, SERVICE_SET_TEMPERATURE_LIMITS):
        hass.services.async_remove(DOMAIN, SERVICE_SET_TEMPERATURE_LIMITS)
    if hass.services.has_service(DOMAIN, SERVICE_REFRESH_STATE):
        hass.services.async_remove(DOMAIN, SERVICE_REFRESH_STATE)


async def async_setup_entry(hass: HomeAssistant, entry: IntesisBoxConfigEntry) -> bool:
    """Connect to the device and load its platforms."""
    host = entry.data[CONF_HOST]
    port = int(entry.data.get(CONF_PORT, DEFAULT_PORT))

    store = _learned_store(hass, entry.entry_id)
    stored = await store.async_load() or {}
    readonly_vanes = set(stored.get("readonly_vanes", []))

    controller = IntesisBox(
        host, port=port, loop=hass.loop, readonly_vanes=readonly_vanes
    )

    # Wait for the full handshake, not just the TCP connection: the climate
    # entity needs the LIMITS replies to build its mode and fan lists.
    if not await controller.async_connect(timeout=SETUP_TIMEOUT):
        controller.stop()
        raise ConfigEntryNotReady(
            f"Timed out connecting to IntesisBox at {host}:{port}"
        )

    def _on_vane_readonly(function: str) -> None:
        if function in readonly_vanes:
            return
        readonly_vanes.add(function)
        hass.async_create_task(
            store.async_save({"readonly_vanes": sorted(readonly_vanes)})
        )

    controller.add_vane_readonly_callback(_on_vane_readonly)
    entry.runtime_data = controller

    if entry.unique_id is None and controller.device_mac_address is not None:
        hass.config_entries.async_update_entry(
            entry, unique_id=controller.device_mac_address
        )

    _async_register_services(hass)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: IntesisBoxConfigEntry) -> bool:
    """Unload a config entry and close its connection."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        entry.runtime_data.stop()
        _async_unregister_services_if_unused(hass, entry.entry_id)
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: IntesisBoxConfigEntry) -> None:
    """Clean up persisted learned state when a config entry is deleted."""
    await _learned_store(hass, entry.entry_id).async_remove()
