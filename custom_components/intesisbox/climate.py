"""Support for IntesisBox Smart AC Controllers.

For more details about this platform, please refer to the documentation at
https://github.com/rutj87/hass-intesisbox
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.components.climate.const import ATTR_HVAC_MODE
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.exceptions import HomeAssistantError

from . import (
    CONF_COOL_MIN_TEMP,
    CONF_ENABLE_SWING,
    CONF_HEAT_MAX_TEMP,
    CONF_TEMPERATURE_STEP,
    CONF_TWO_STAGE_FAN,
    DEFAULT_HEAT_MAX_TEMP,
    DEFAULT_TEMPERATURE_STEP,
    IntesisBoxConfigEntry,
)
from .entity import IntesisBoxEntity
from .intesisbox import MODES, IntesisBox, IntesisBoxCommandError

_LOGGER = logging.getLogger(__name__)

# Home Assistant 2026.11 introduced native_* temperature properties on
# ClimateEntity and deprecated the non-native overrides for 2027.11. Detect
# support dynamically so the integration stays warning-free on 2026.11+ while
# remaining compatible with earlier 2026.x releases and test harnesses.
_USE_NATIVE_CLIMATE_PROPS = hasattr(ClimateEntity, "native_current_temperature")

# All commands funnel through one TCP socket.
PARALLEL_UPDATES = 1

MAP_OPERATION_MODE_TO_HA = {
    "AUTO": HVACMode.HEAT_COOL,
    "FAN": HVACMode.FAN_ONLY,
    "HEAT": HVACMode.HEAT,
    "DRY": HVACMode.DRY,
    "COOL": HVACMode.COOL,
    "OFF": HVACMode.OFF,
}
MAP_OPERATION_MODE_TO_IB = {v: k for k, v in MAP_OPERATION_MODE_TO_HA.items()}

MAP_STATE_ICONS = {
    HVACMode.HEAT: "mdi:white-balance-sunny",
    HVACMode.HEAT_COOL: "mdi:cached",
    HVACMode.COOL: "mdi:snowflake",
    HVACMode.DRY: "mdi:water-off",
    HVACMode.FAN_ONLY: "mdi:fan",
}

FAN_MODE_I_TO_E = {
    "AUTO": "auto",
    "1": "low",
    "2": "medium",
    "3": "high",
    "4": "ultra high",
}
FAN_MODE_E_TO_I = {v: k for k, v in FAN_MODE_I_TO_E.items()}

SWING_ON = "SWING"
SWING_STOP = "AUTO"

# The device speaks AUTO, 1-9 and SWING on each vane axis. Present those as
# readable labels rather than raw protocol tokens.
VANE_I_TO_E = {"AUTO": "auto", "SWING": "swing"}
VANE_E_TO_I = {v: k for k, v in VANE_I_TO_E.items()}

# The pre-2.3 swing vocabulary drove both axes from one selector. Automations
# written against it still call set_swing_mode with these values; map them to
# per-axis writes rather than sending an unknown token the device will ERR on.
LEGACY_SWING_TO_AXES = {
    "vertical": (SWING_ON, None),
    "horizontal": (SWING_STOP, SWING_ON),
    "both": (SWING_ON, SWING_ON),
}


def vane_to_ha(value: str | None) -> str | None:
    """Map a device vane value to the mode shown in Home Assistant."""
    if value is None:
        return None
    return VANE_I_TO_E.get(value.upper(), value)


def vane_to_device(mode: str) -> str:
    """Map a Home Assistant swing mode back to the device value."""
    return VANE_E_TO_I.get(mode, mode).upper()


def _parse_optional_temp(raw: Any, default: float | None) -> float | None:
    """Parse an optional float option, treating None or <=0 as unset."""
    if raw is None:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else None


async def async_setup_entry(
    hass, entry: IntesisBoxConfigEntry, async_add_entities
) -> None:
    """Add the climate entity for a config entry.

    The entry title is the device's name. With has_entity_name the entity
    takes its name from the device, so a fresh install no longer shows a MAC
    address until the user renames it.
    """
    async_add_entities(
        [IntesisBoxAC(entry.runtime_data, name=entry.title, entry=entry)]
    )


class IntesisBoxAC(IntesisBoxEntity, ClimateEntity):
    """Represents an Intesisbox air conditioning device."""

    if _USE_NATIVE_CLIMATE_PROPS:
        _attr_native_temperature_unit = UnitOfTemperature.CELSIUS

        @property
        def native_current_temperature(self) -> float | None:
            """Return the current temperature."""
            return self._controller.ambient_temperature

        @property
        def native_target_temperature(self) -> float | None:
            """Return the set point the device is reporting."""
            return self._controller.setpoint

    else:
        _attr_temperature_unit = UnitOfTemperature.CELSIUS

        @property
        def current_temperature(self) -> float | None:
            """Return the current temperature."""
            return self._controller.ambient_temperature

        @property
        def target_temperature(self) -> float | None:
            """Return the set point the device is reporting."""
            return self._controller.setpoint

    def __init__(
        self,
        controller: IntesisBox,
        name: str | None = None,
        unique_id: str | None = None,
        entry: ConfigEntry | None = None,
    ):
        """Initialize the thermostat."""
        _LOGGER.debug("Setting up climate device.")
        device_name = name or controller.device_mac_address or "IntesisBox"
        super().__init__(controller, device_name)

        self._entry = entry
        options = entry.options if entry else {}
        self._enable_swing = bool(options.get(CONF_ENABLE_SWING, True))
        self._two_stage_fan = bool(options.get(CONF_TWO_STAGE_FAN, False))
        step = float(options.get(CONF_TEMPERATURE_STEP, DEFAULT_TEMPERATURE_STEP))
        self._temperature_step = (
            step if step in (0.5, 1.0) else DEFAULT_TEMPERATURE_STEP
        )
        self._heat_max_temp = _parse_optional_temp(
            options.get(CONF_HEAT_MAX_TEMP, DEFAULT_HEAT_MAX_TEMP),
            DEFAULT_HEAT_MAX_TEMP,
        )
        self._cool_min_temp = _parse_optional_temp(
            options.get(CONF_COOL_MIN_TEMP), None
        )

        self._attr_unique_id = unique_id or controller.device_mac_address
        self._connected = controller.is_connected

        # Setup fan list. The controller deliberately becomes ready even when
        # the device ignores LIMITS:FANSP, so an empty list is a degraded
        # device, not a race: offer the entity without fan control rather
        # than failing setup forever.
        self._raw_fan_list = [x.upper() for x in self._controller.fan_speed_list]
        self._numeric_fan_speeds = [s for s in self._raw_fan_list if s.isdigit()]
        self._two_stage_low_speeds, self._two_stage_high_speeds = (
            self._build_two_stage_buckets()
        )

        # Setup operation list. A mode the device reports but we cannot map is
        # skipped with a warning rather than raising, so one unrecognised token
        # does not cost the user every other mode on the unit.
        self._operation_list = [HVACMode.OFF]
        for operation in self._controller.operation_list:
            hvac_mode = MAP_OPERATION_MODE_TO_HA.get(operation)
            if hvac_mode is None:
                _LOGGER.warning(
                    "Ignoring unsupported operation mode %r reported by %s",
                    operation,
                    controller.device_mac_address,
                )
                continue
            self._operation_list.append(hvac_mode)
        if len(self._operation_list) == 1:
            # No usable modes reported (LIMITS:MODE ignored, or nothing
            # mapped): degrade to the standard WMP set instead of failing
            # setup forever. The device answers ERR to anything unsupported.
            _LOGGER.warning(
                "%s reported no usable operation modes; offering the standard set",
                controller.device_mac_address,
            )
            self._operation_list += [MAP_OPERATION_MODE_TO_HA[m] for m in MODES]

        # Setup feature support
        self._base_features = (
            ClimateEntityFeature.TARGET_TEMPERATURE
            | ClimateEntityFeature.TURN_ON
            | ClimateEntityFeature.TURN_OFF
        )
        if self._raw_fan_list:
            self._base_features |= ClimateEntityFeature.FAN_MODE

        # Swing control is not snapshotted here at all: the position lists and
        # the features are both read live from the controller (see swing_modes
        # and supported_features), because a unit that reports a vane position
        # but refuses to be commanded to one is only discovered when it
        # rejects a write, and a device may reveal an axis only after setup.
        _LOGGER.debug("Finished setting up climate entity!")

    def _build_two_stage_buckets(self) -> tuple[set[str], set[str]]:
        """Partition numeric fan speeds into low and high buckets."""
        numeric = self._numeric_fan_speeds
        if len(numeric) < 2:
            return set(numeric), set()
        if len(numeric) == 2:
            return {numeric[0]}, {numeric[1]}
        midpoint = len(numeric) // 2
        return set(numeric[:midpoint]), set(numeric[midpoint:])

    def _two_stage_command(self, fan_mode: str) -> str:
        """Map a two-stage HA fan mode to the concrete protocol speed token."""
        if fan_mode == "auto":
            return "AUTO"
        if fan_mode == "low" and self._numeric_fan_speeds:
            return self._numeric_fan_speeds[0]
        if fan_mode == "high" and self._numeric_fan_speeds:
            if len(self._numeric_fan_speeds) == 2:
                return self._numeric_fan_speeds[1]
            if "3" in self._two_stage_high_speeds:
                return "3"
            return self._numeric_fan_speeds[-1]
        return FAN_MODE_E_TO_I.get(fan_mode, fan_mode).upper()

    def _on_controller_update(self) -> None:
        """Log connection transitions and push live state to Home Assistant."""
        if self._connected != self._controller.is_connected:
            self._connected = self._controller.is_connected
            if self._connected:
                _LOGGER.info("Connection to IntesisBox was restored.")
            else:
                _LOGGER.warning("Lost connection to IntesisBox.")
        super()._on_controller_update()

    @property
    def name(self) -> None:
        """No entity-level name: with has_entity_name it is the device's."""
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the device specific state attributes."""
        attrs: dict[str, Any] = {}
        if self._enable_swing:
            vertical = vane_to_ha(self._controller.vertical_swing)
            horizontal = vane_to_ha(self._controller.horizontal_swing)
            if vertical is not None:
                attrs["vertical_swing"] = vertical
            if horizontal is not None:
                attrs["horizontal_swing"] = horizontal

        attrs["ha_update_type"] = "push" if self._controller.is_connected else "poll"
        return attrs

    def _clamp_temperature(
        self, temperature: float, effective_mode: HVACMode | None
    ) -> float:
        """Clamp a commanded temperature to configured mode bounds."""
        if effective_mode == HVACMode.HEAT and self._heat_max_temp is not None:
            temperature = min(temperature, self._heat_max_temp)
        if effective_mode == HVACMode.COOL and self._cool_min_temp is not None:
            temperature = max(temperature, self._cool_min_temp)
        return temperature

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set new target temperature."""
        _LOGGER.debug("async_set_temperature(%r)", kwargs)

        temperature = kwargs.get(ATTR_TEMPERATURE)
        operation_mode = kwargs.get(ATTR_HVAC_MODE)

        if operation_mode is not None:
            await self.async_set_hvac_mode(operation_mode)

        if temperature is not None:
            effective_mode = operation_mode or self.hvac_mode
            clamped = self._clamp_temperature(float(temperature), effective_mode)
            try:
                await self._controller.async_set_temperature(clamped, wait_for_ack=True)
            except IntesisBoxCommandError as exc:
                raise HomeAssistantError(str(exc)) from exc
            self.async_write_ha_state()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set operation mode."""
        _LOGGER.debug("async_set_hvac_mode(%s)", hvac_mode)
        try:
            if hvac_mode == HVACMode.OFF:
                await self._controller.async_set_power_off(wait_for_ack=True)
            else:
                await self._controller.async_set_mode(
                    MAP_OPERATION_MODE_TO_IB[hvac_mode], wait_for_ack=True
                )
        except IntesisBoxCommandError as exc:
            raise HomeAssistantError(str(exc)) from exc
        self.async_write_ha_state()

    async def async_turn_on(self) -> None:
        """Turn thermostat on."""
        try:
            await self._controller.async_set_power_on(wait_for_ack=True)
        except IntesisBoxCommandError as exc:
            raise HomeAssistantError(str(exc)) from exc
        self.async_write_ha_state()

    async def async_turn_off(self) -> None:
        """Turn thermostat off."""
        await self.async_set_hvac_mode(HVACMode.OFF)

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        """Set fan mode."""
        if self._two_stage_fan:
            target = self._two_stage_command(fan_mode.lower())
        else:
            target = FAN_MODE_E_TO_I.get(fan_mode.lower(), fan_mode).upper()
        _LOGGER.debug("async_set_fan_mode(%s) -> fan speed %s", fan_mode, target)
        try:
            await self._controller.async_set_fan_speed(target, wait_for_ack=True)
        except IntesisBoxCommandError as exc:
            raise HomeAssistantError(str(exc)) from exc
        self.async_write_ha_state()

    async def async_set_swing_mode(self, swing_mode: str) -> None:
        """Set the up/down vane position."""
        legacy = LEGACY_SWING_TO_AXES.get(str(swing_mode).lower())
        try:
            if legacy is not None:
                vertical, horizontal = legacy
                await self._controller.async_set_vertical_vane(
                    vertical, wait_for_ack=True
                )
                if horizontal is not None and self._controller.has_horizontal_vane:
                    await self._controller.async_set_horizontal_vane(
                        horizontal, wait_for_ack=True
                    )
                return
            await self._controller.async_set_vertical_vane(
                vane_to_device(swing_mode), wait_for_ack=True
            )
        except IntesisBoxCommandError as exc:
            raise HomeAssistantError(str(exc)) from exc

    async def async_set_swing_horizontal_mode(self, swing_horizontal_mode: str) -> None:
        """Set the left/right vane position."""
        try:
            await self._controller.async_set_horizontal_vane(
                vane_to_device(swing_horizontal_mode), wait_for_ack=True
            )
        except IntesisBoxCommandError as exc:
            raise HomeAssistantError(str(exc)) from exc

    @property
    def icon(self) -> str | None:
        """Return the icon for the current state."""
        if self._controller.is_on:
            current_op = MAP_OPERATION_MODE_TO_HA.get(self._controller.mode or "")
            if current_op is not None:
                return MAP_STATE_ICONS.get(current_op)
        return None

    @property
    def min_temp(self) -> float:
        """Return the minimum temperature for the current mode of operation."""
        device_min = self._controller.min_setpoint
        if self.hvac_mode == HVACMode.COOL and self._cool_min_temp is not None:
            if device_min is None:
                return self._cool_min_temp
            return max(device_min, self._cool_min_temp)
        return device_min if device_min is not None else super().min_temp

    @property
    def max_temp(self) -> float:
        """Return the maximum temperature for the current mode of operation."""
        device_max = self._controller.max_setpoint
        if self.hvac_mode == HVACMode.HEAT and self._heat_max_temp is not None:
            if device_max is None:
                return self._heat_max_temp
            return min(device_max, self._heat_max_temp)
        return device_max if device_max is not None else super().max_temp

    @property
    def target_temperature_step(self) -> float:
        """Return the supported step of target temperature."""
        return self._temperature_step

    @property
    def precision(self) -> float:
        """Return the precision of the system."""
        return self._temperature_step

    @property
    def hvac_modes(self) -> list[HVACMode]:
        """List of available operation modes."""
        return self._operation_list

    @property
    def fan_mode(self) -> str | None:
        """Return the current fan mode, or None before the first update."""
        speed = self._controller.fan_speed
        if speed is None:
            return None
        token = speed.upper()
        if self._two_stage_fan:
            if token == "AUTO":
                return "auto"
            if token in self._two_stage_low_speeds:
                return "low"
            if token in self._two_stage_high_speeds:
                return "high"
        return FAN_MODE_I_TO_E.get(token, token.lower())

    @property
    def swing_mode(self) -> str | None:
        """Return the current up/down vane position."""
        if not self._enable_swing:
            return None
        return vane_to_ha(self._controller.vertical_swing)

    @property
    def swing_horizontal_mode(self) -> str | None:
        """Return the current left/right vane position."""
        if not self._enable_swing:
            return None
        return vane_to_ha(self._controller.horizontal_swing)

    @property
    def fan_modes(self) -> list[str]:
        """List of available fan modes."""
        if self._two_stage_fan:
            modes: list[str] = []
            if "AUTO" in self._raw_fan_list:
                modes.append("auto")
            if self._two_stage_low_speeds:
                modes.append("low")
            if self._two_stage_high_speeds:
                modes.append("high")
            return modes
        return [FAN_MODE_I_TO_E.get(mode, mode.lower()) for mode in self._raw_fan_list]

    @property
    def swing_modes(self) -> list[str]:
        """Available up/down vane positions, read live from the controller."""
        if not self._enable_swing or not self._controller.has_vertical_vane:
            return []
        return [
            mapped
            for v in self._controller.vane_vertical_list
            if (mapped := vane_to_ha(v)) is not None
        ]

    @property
    def swing_horizontal_modes(self) -> list[str]:
        """Available left/right vane positions, read live from the controller."""
        if not self._enable_swing or not self._controller.has_horizontal_vane:
            return []
        return [
            mapped
            for v in self._controller.vane_horizontal_list
            if (mapped := vane_to_ha(v)) is not None
        ]

    @property
    def hvac_mode(self) -> HVACMode | None:
        """Return the current mode of operation if unit is on."""
        if self._controller.is_on:
            return MAP_OPERATION_MODE_TO_HA.get(self._controller.mode or "")
        return HVACMode.OFF

    @property
    def supported_features(self) -> ClimateEntityFeature:
        """Return the currently supported features.

        Swing is evaluated per read rather than cached, because a vane the
        device refuses to set is only discovered from an ERR after the entity
        already exists.
        """
        features = self._base_features
        if self._enable_swing:
            if self._controller.has_vertical_vane:
                features |= ClimateEntityFeature.SWING_MODE
            if self._controller.has_horizontal_vane:
                features |= ClimateEntityFeature.SWING_HORIZONTAL_MODE
        return features
