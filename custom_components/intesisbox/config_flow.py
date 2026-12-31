"""Config flow to configure the Intesisbox integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant, callback

from . import (
    CONF_COOL_MIN_TEMP,
    CONF_ENABLE_SWING,
    CONF_HEAT_MAX_TEMP,
    CONF_TEMPERATURE_STEP,
    CONF_TWO_STAGE_FAN,
    DEFAULT_HEAT_MAX_TEMP,
    DEFAULT_TEMPERATURE_STEP,
    DOMAIN,
    SETUP_TIMEOUT,
    _learned_store,
)
from .intesisbox import (
    DEFAULT_PORT,
    DiscoveredDevice,
    IntesisBox,
    async_discover_devices,
)

_LOGGER = logging.getLogger(__name__)

CONF_DEVICE = "device"
MANUAL_ENTRY = "manual"

STEP_HOST_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Optional(CONF_PORT, default=DEFAULT_PORT): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=65535)
        ),
    }
)


async def _async_identify(
    hass: HomeAssistant, host: str, port: int = DEFAULT_PORT
) -> tuple[str | None, str | None]:
    """Connect to a device, complete the handshake, and return (MAC, name).

    Returns (None, None) if the device cannot be reached or does not finish the
    handshake in time. The connection is always closed afterwards; the entry's
    own controller opens its own.
    """
    controller = IntesisBox(host, port=port, loop=hass.loop)
    try:
        if not await controller.async_connect(timeout=SETUP_TIMEOUT):
            return None, None
        return controller.device_mac_address, controller.device_name
    finally:
        controller.stop()


async def _async_discover(hass: HomeAssistant) -> list[DiscoveredDevice]:
    """Discover unconfigured IntesisBox gateways via WMP UDP broadcast."""
    return await async_discover_devices(loop=hass.loop)


class IntesisboxFlowHandler(ConfigFlow, domain=DOMAIN):  # type: ignore[call-arg]
    """Handle a config flow."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize flow state."""
        self._discovered: dict[str, DiscoveredDevice] = {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlowWithReload:
        """Get the options flow for this handler."""
        return IntesisboxOptionsFlowHandler()

    async def _async_try_host(
        self, host: str, port: int, errors: dict[str, str]
    ) -> tuple[str | None, str | None]:
        """Identify the device at host:port, recording a form error on failure."""
        try:
            mac, device_name = await _async_identify(self.hass, host, port)
        except Exception:  # noqa: BLE001 - anything else is a bug worth seeing
            _LOGGER.exception(
                "Unexpected error connecting to IntesisBox at %s:%s", host, port
            )
            errors["base"] = "unknown"
            return None, None
        if mac is None:
            errors["base"] = "cannot_connect"
        return mac, device_name

    async def _async_create_for_host(
        self, host: str, port: int, errors: dict[str, str]
    ) -> ConfigFlowResult | None:
        """Connect, deduplicate by MAC, and return a create/abort result."""
        mac, device_name = await self._async_try_host(host, port, errors)
        if mac is None:
            return None
        await self.async_set_unique_id(mac)
        self._abort_if_unique_id_configured(updates={CONF_HOST: host, CONF_PORT: port})
        title = device_name or host
        return self.async_create_entry(
            title=title, data={CONF_HOST: host, CONF_PORT: port}
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle a flow initiated by the user.

        Runs a brief UDP DISCOVER scan first so LAN gateways can be picked from
        a list. Falls back immediately to manual host/port entry if nothing
        answers or if the user chooses manual configuration.
        """
        errors: dict[str, str] = {}
        if user_input is None and not self._discovered:
            configured_macs = {
                entry.unique_id
                for entry in self._async_current_entries()
                if entry.unique_id
            }
            discovered = [
                dev
                for dev in await _async_discover(self.hass)
                if dev.mac not in configured_macs
            ]
            if discovered:
                self._discovered = {dev.mac: dev for dev in discovered}
                return await self.async_step_pick_device()

        if user_input is not None:
            host = user_input[CONF_HOST]
            port = int(user_input.get(CONF_PORT, DEFAULT_PORT))
            result = await self._async_create_for_host(host, port, errors)
            if result is not None:
                return result

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                STEP_HOST_SCHEMA, user_input
            ),
            errors=errors,
        )

    async def async_step_pick_device(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user choose a UDP-discovered gateway or enter a host manually."""
        errors: dict[str, str] = {}
        if user_input is not None:
            selection = user_input[CONF_DEVICE]
            if selection == MANUAL_ENTRY:
                return self.async_show_form(
                    step_id="user",
                    data_schema=STEP_HOST_SCHEMA,
                )
            device = self._discovered[selection]
            result = await self._async_create_for_host(device.ip, DEFAULT_PORT, errors)
            if result is not None:
                return result

        options = {
            mac: f"{dev.model} ({dev.ip})" for mac, dev in self._discovered.items()
        }
        options[MANUAL_ENTRY] = "Enter host manually"
        return self.async_show_form(
            step_id="pick_device",
            data_schema=vol.Schema({vol.Required(CONF_DEVICE): vol.In(options)}),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the host or port of an existing entry in place.

        Deleting and re-adding an entry destroys its registry records - entity
        ids, names, areas, history. This keeps them. The MAC is checked so the
        entry cannot silently be pointed at a different device.
        """
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST]
            port = int(user_input.get(CONF_PORT, DEFAULT_PORT))
            mac, _ = await self._async_try_host(host, port, errors)
            if mac is not None:
                await self.async_set_unique_id(mac)
                if entry.unique_id is None:
                    # An entry that never completed a handshake has no
                    # identity yet; adopt this one unless another entry
                    # already owns it.
                    other = self.hass.config_entries.async_entry_for_domain_unique_id(
                        DOMAIN, mac
                    )
                    if other is not None and other.entry_id != entry.entry_id:
                        return self.async_abort(reason="already_configured")
                else:
                    self._abort_if_unique_id_mismatch()
                return self.async_update_reload_and_abort(
                    entry,
                    unique_id=mac,
                    data_updates={CONF_HOST: host, CONF_PORT: port},
                )

        suggested = user_input or {
            CONF_HOST: entry.data.get(CONF_HOST, ""),
            CONF_PORT: entry.data.get(CONF_PORT, DEFAULT_PORT),
        }
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                STEP_HOST_SCHEMA, suggested
            ),
            errors=errors,
        )


class IntesisboxOptionsFlowHandler(OptionsFlowWithReload):
    """Handle Intesisbox options."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the options."""
        if user_input is not None:
            cleaned = dict(user_input)
            cleaned[CONF_TEMPERATURE_STEP] = float(
                cleaned.get(CONF_TEMPERATURE_STEP, DEFAULT_TEMPERATURE_STEP)
            )
            if cleaned.get(CONF_ENABLE_SWING, True):
                await _learned_store(
                    self.hass, self.config_entry.entry_id
                ).async_remove()
            return self.async_create_entry(title="", data=cleaned)

        options = self.config_entry.options
        current_step = str(
            float(options.get(CONF_TEMPERATURE_STEP, DEFAULT_TEMPERATURE_STEP))
        )
        if current_step not in ("0.5", "1.0"):
            current_step = str(DEFAULT_TEMPERATURE_STEP)

        current_heat_max = float(options.get(CONF_HEAT_MAX_TEMP, DEFAULT_HEAT_MAX_TEMP))
        current_cool_min = float(options.get(CONF_COOL_MIN_TEMP, 0.0))

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_ENABLE_SWING,
                        default=options.get(CONF_ENABLE_SWING, True),
                    ): bool,
                    vol.Optional(
                        CONF_TWO_STAGE_FAN,
                        default=options.get(CONF_TWO_STAGE_FAN, False),
                    ): bool,
                    vol.Optional(
                        CONF_TEMPERATURE_STEP,
                        default=current_step,
                    ): vol.In({"0.5": "0.5 °C", "1.0": "1.0 °C"}),
                    vol.Optional(
                        CONF_HEAT_MAX_TEMP,
                        default=current_heat_max,
                    ): vol.All(vol.Coerce(float), vol.Range(min=0.0, max=35.0)),
                    vol.Optional(
                        CONF_COOL_MIN_TEMP,
                        default=current_cool_min,
                    ): vol.All(vol.Coerce(float), vol.Range(min=0.0, max=35.0)),
                }
            ),
        )
