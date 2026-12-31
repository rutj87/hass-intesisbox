"""Tests for the climate entity layer.

These exercise IntesisBoxAC directly against a fake controller. They need
Home Assistant importable (unlike the transport tests, which deliberately do
not), because the entity subclasses ClimateEntity and the bugs worth catching
live in how Home Assistant reads its properties.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.intesisbox import (
    CONF_COOL_MIN_TEMP,
    CONF_ENABLE_SWING,
    CONF_HEAT_MAX_TEMP,
    CONF_TEMPERATURE_STEP,
    CONF_TWO_STAGE_FAN,
    DOMAIN,
)
from custom_components.intesisbox.climate import IntesisBoxAC
from custom_components.intesisbox.intesisbox import IntesisBoxCommandError
from homeassistant.components.climate import ClimateEntityFeature, HVACMode
from homeassistant.components.climate.const import ATTR_HVAC_MODE
from homeassistant.const import ATTR_TEMPERATURE
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.unit_system import METRIC_SYSTEM


class FakeHass:
    """Just enough of HomeAssistant for ClimateEntity.state_attributes."""

    class _Config:
        units = METRIC_SYSTEM

    config = _Config()


class FakeController:
    """Stands in for IntesisBox, recording the commands it is asked to send."""

    def __init__(
        self,
        *,
        operation_list=None,
        fan_speed_list=None,
        vertical_vane_list=None,
        horizontal_vane_list=None,
        connected=True,
    ):
        """Build a controller that has already completed its handshake."""
        self.operation_list = (
            operation_list
            if operation_list is not None
            else ["AUTO", "HEAT", "DRY", "COOL", "FAN"]
        )
        self.fan_speed_list = (
            fan_speed_list if fan_speed_list is not None else ["AUTO", "1", "2", "3"]
        )
        self.vane_vertical_list = vertical_vane_list or []
        self.vane_horizontal_list = horizontal_vane_list or []
        self.is_connected = connected

        self.device_mac_address = "001DC9A2C911"
        self.device_model = "TO-RC-WMP-1"
        self.device_name = "StudyAC"
        self.firmware_version = "v1.3.3"
        self.hw_version = "1.0.0"
        self.serial_number = "999K0021"
        self.min_setpoint = 18.0
        self.max_setpoint = 29.0

        self.mode: str | None = None
        self.fan_speed: str | None = None
        self.setpoint: float | None = None
        self.ambient_temperature: float | None = None
        self.vertical_swing: str | None = None
        self.horizontal_swing: str | None = None
        self.is_on = False

        # Diagnostic channel, as a healthy unit reports it.
        self.error_status: str | None = "OK"
        self.error_code: str | None = "0"
        self.rssi: str | None = "-54"

        self.calls: list[tuple[str, object]] = []
        self._update_callbacks: list[Any] = []
        self._vane_readonly_callbacks: list[Any] = []
        self.connect_timeouts: list[float] = []
        self.connect_result = True
        self.stopped = False
        self.command_error: Exception | None = None

        self.vane_settable = {"VANEUD": True, "VANELR": True}

    @property
    def has_vertical_vane(self) -> bool:
        """Mirror the real controller's capability test."""
        return len(self.vane_vertical_list) > 1 and self.vane_settable["VANEUD"]

    @property
    def has_horizontal_vane(self) -> bool:
        """Mirror the real controller's capability test."""
        return len(self.vane_horizontal_list) > 1 and self.vane_settable["VANELR"]

    def add_update_callback(self, method):
        """Record the entity's callback."""
        self._update_callbacks.append(method)

    def remove_update_callback(self, method):
        """Forget the entity's callback."""
        self._update_callbacks.remove(method)

    def add_vane_readonly_callback(self, method):
        """Record a read-only vane listener."""
        self._vane_readonly_callbacks.append(method)

    def trigger_vane_readonly(self, function: str) -> None:
        """Simulate the controller learning a vane axis is read-only."""
        self.vane_settable[function] = False
        for method in list(self._vane_readonly_callbacks):
            method(function)

    async def async_connect(self, timeout: float = 30) -> bool:
        """Pretend to complete the handshake."""
        self.connect_timeouts.append(timeout)
        return self.connect_result

    def stop(self) -> None:
        """Record the shutdown."""
        self.stopped = True

    def push(self) -> None:
        """Fire every registered update callback, as the device would."""
        for method in list(self._update_callbacks):
            method()

    def _maybe_raise(self) -> None:
        if self.command_error is not None:
            raise self.command_error

    async def async_set_temperature(self, value, *, wait_for_ack: bool = False):
        """Record a set point write."""
        self._maybe_raise()
        self.calls.append(("temperature", value))
        self.setpoint = value

    async def async_set_mode(self, mode, *, wait_for_ack: bool = False):
        """Record a mode write."""
        self._maybe_raise()
        self.calls.append(("mode", mode))
        self.mode = mode

    async def async_set_fan_speed(self, speed, *, wait_for_ack: bool = False):
        """Record a fan speed write."""
        self._maybe_raise()
        self.calls.append(("fan_speed", speed))
        self.fan_speed = speed

    async def async_set_power_on(self, *, wait_for_ack: bool = False):
        """Record a power on."""
        self._maybe_raise()
        self.calls.append(("power", "ON"))
        self.is_on = True

    async def async_set_power_off(self, *, wait_for_ack: bool = False):
        """Record a power off."""
        self._maybe_raise()
        self.calls.append(("power", "OFF"))
        self.is_on = False

    async def async_set_vertical_vane(self, value, *, wait_for_ack: bool = False):
        """Record a vertical vane write."""
        self._maybe_raise()
        self.calls.append(("vane_ud", value))
        self.vertical_swing = value

    async def async_set_horizontal_vane(self, value, *, wait_for_ack: bool = False):
        """Record a horizontal vane write."""
        self._maybe_raise()
        self.calls.append(("vane_lr", value))
        self.horizontal_swing = value

    async def async_set_temperature_limits(
        self, min_temp: float, max_temp: float, *, wait_for_ack: bool = True
    ):
        """Record a hardware limits write."""
        self._maybe_raise()
        self.calls.append(("limits", (min_temp, max_temp)))
        self.min_setpoint = min_temp
        self.max_setpoint = max_temp

    async def async_refresh(self):
        """Record a manual state refresh."""
        self.calls.append(("refresh", None))

    async def async_reconnect(self):
        """Record a manual reconnect."""
        self.calls.append(("reconnect", None))


def make_entity(controller: Any = None, **kwargs) -> IntesisBoxAC:
    """Build an entity with a stub hass and inert state writes."""
    fake: Any = controller if controller is not None else FakeController()
    entity = IntesisBoxAC(fake, **kwargs)
    entity_any: Any = entity
    entity_any.hass = FakeHass()
    entity_any.async_write_ha_state = lambda: None
    return entity


# --------------------------------------------------------------------------
# Regression: entity added before its first update
# --------------------------------------------------------------------------


def test_fan_mode_before_first_update_does_not_raise():
    """fan_mode must not blow up while the speed is still unknown."""
    entity = make_entity()
    assert entity.fan_mode is None


def test_state_attributes_before_first_update():
    """The full attribute dict Home Assistant builds on add must not raise."""
    entity = make_entity()
    attrs = entity.state_attributes
    assert attrs["fan_mode"] is None
    assert attrs["temperature"] is None


def test_fan_mode_maps_numeric_speeds_and_high_speeds():
    """Numeric device speeds map to named modes; 5-9 pass through cleanly."""
    controller = FakeController(fan_speed_list=["AUTO", "1", "2", "3", "4", "5"])
    entity = make_entity(controller)
    assert entity.fan_modes == ["auto", "low", "medium", "high", "ultra high", "5"]
    for device_value, expected in [
        ("Auto", "auto"),
        ("1", "low"),
        ("2", "medium"),
        ("3", "high"),
        ("4", "ultra high"),
        ("5", "5"),
    ]:
        controller.fan_speed = device_value
        assert entity.fan_mode == expected


# --------------------------------------------------------------------------
# Set point survives power off & null set point
# --------------------------------------------------------------------------


def test_target_temperature_reported_while_off():
    """A powered-off unit still has a set point, and should report it."""
    controller = FakeController()
    controller.is_on = False
    controller.setpoint = 21.0
    entity = make_entity(controller)
    assert entity.target_temperature == 21.0


def test_target_temperature_none_when_device_reports_null():
    """In FAN mode the device sends the null set point, which becomes None."""
    controller = FakeController()
    controller.is_on = True
    controller.mode = "FAN"
    controller.setpoint = None
    entity = make_entity(controller)
    assert entity.target_temperature is None


# --------------------------------------------------------------------------
# Mode changes and temperature commands
# --------------------------------------------------------------------------


async def test_mode_change_does_not_resend_setpoint():
    """Changing mode must not write a cached set point back to the device."""
    controller = FakeController()
    controller.setpoint = 21.0
    entity = make_entity(controller)

    await entity.async_set_hvac_mode(HVACMode.HEAT)

    assert ("mode", "HEAT") in controller.calls
    assert not [c for c in controller.calls if c[0] == "temperature"]


async def test_explicit_set_temperature_still_writes():
    """An explicit set point request must still reach the device."""
    controller = FakeController()
    entity = make_entity(controller)

    await entity.async_set_temperature(**{ATTR_TEMPERATURE: 22.5})

    assert ("temperature", 22.5) in controller.calls


async def test_turn_off_sends_power_off_not_mode():
    """Turning off must not cycle the mode."""
    controller = FakeController()
    entity = make_entity(controller)

    await entity.async_set_hvac_mode(HVACMode.OFF)

    assert controller.calls == [("power", "OFF")]


async def test_command_errors_raise_home_assistant_error():
    """Rejected commands surface as HomeAssistantError across all controls."""
    controller = FakeController(
        vertical_vane_list=["AUTO", "1", "SWING"],
        horizontal_vane_list=["AUTO", "1", "SWING"],
    )
    controller.command_error = IntesisBoxCommandError("Device rejected command")
    entity = make_entity(controller)

    with pytest.raises(HomeAssistantError):
        await entity.async_set_temperature(**{ATTR_TEMPERATURE: 22.0})
    with pytest.raises(HomeAssistantError):
        await entity.async_set_hvac_mode(HVACMode.COOL)
    with pytest.raises(HomeAssistantError):
        await entity.async_turn_on()
    with pytest.raises(HomeAssistantError):
        await entity.async_set_fan_mode("low")
    with pytest.raises(HomeAssistantError):
        await entity.async_set_swing_mode("auto")
    with pytest.raises(HomeAssistantError):
        await entity.async_set_swing_horizontal_mode("auto")


# --------------------------------------------------------------------------
# Unmappable modes / empty fan list degradation
# --------------------------------------------------------------------------


def test_unknown_operation_mode_is_skipped(caplog):
    """One unrecognised mode must not cost the user every other mode."""
    controller = FakeController(operation_list=["HEAT", "WIBBLE", "COOL"])
    with caplog.at_level(logging.WARNING):
        entity = make_entity(controller)

    assert entity.hvac_modes == [HVACMode.OFF, HVACMode.HEAT, HVACMode.COOL]
    assert "WIBBLE" in caplog.text


def test_no_usable_modes_falls_back_to_the_standard_set(caplog):
    """A device with no mappable modes degrades instead of failing setup."""
    controller = FakeController(operation_list=["WIBBLE"])
    with caplog.at_level(logging.WARNING):
        entity = make_entity(controller)

    assert HVACMode.OFF in entity.hvac_modes
    assert HVACMode.HEAT in entity.hvac_modes
    assert HVACMode.COOL in entity.hvac_modes


def test_empty_fan_list_degrades_instead_of_raising():
    """A device that ignores LIMITS:FANSP still gets an entity, minus fan."""
    controller = FakeController(fan_speed_list=[])
    entity = make_entity(controller)
    assert not entity.supported_features & ClimateEntityFeature.FAN_MODE
    assert entity.fan_mode is None


# --------------------------------------------------------------------------
# Capability reporting
# --------------------------------------------------------------------------


def test_no_swing_feature_when_unit_has_no_vanes():
    """A unit that reports no vane function at all gets no swing control."""
    entity = make_entity(FakeController())
    assert not entity.supported_features & ClimateEntityFeature.SWING_MODE
    assert not entity.supported_features & ClimateEntityFeature.SWING_HORIZONTAL_MODE
    assert entity.swing_modes == []


def test_vertical_only_unit_gets_vertical_swing_only():
    """Real units report VANEUD and no VANELR, so only one axis is offered."""
    controller = FakeController(
        vertical_vane_list=["AUTO", "1", "2", "3", "4", "5", "SWING"],
    )
    entity = make_entity(controller)
    assert entity.supported_features & ClimateEntityFeature.SWING_MODE
    assert not entity.supported_features & ClimateEntityFeature.SWING_HORIZONTAL_MODE
    assert entity.swing_modes == ["auto", "1", "2", "3", "4", "5", "swing"]
    assert entity.swing_horizontal_modes == []


def test_both_axes_when_unit_reports_both():
    """A unit with both vanes gets both, mapped to separate HA features."""
    controller = FakeController(
        vertical_vane_list=["AUTO", "1", "SWING"],
        horizontal_vane_list=["AUTO", "1", "SWING"],
    )
    entity = make_entity(controller)
    assert entity.supported_features & ClimateEntityFeature.SWING_MODE
    assert entity.supported_features & ClimateEntityFeature.SWING_HORIZONTAL_MODE
    assert entity.swing_horizontal_modes == ["auto", "1", "swing"]


async def test_setting_a_vane_position_writes_the_device_value():
    """Position 3 must reach the device as 3, and auto as AUTO."""
    controller = FakeController(vertical_vane_list=["AUTO", "1", "2", "3", "SWING"])
    entity = make_entity(controller)

    await entity.async_set_swing_mode("3")
    await entity.async_set_swing_mode("auto")
    await entity.async_set_swing_mode("swing")

    assert controller.calls == [
        ("vane_ud", "3"),
        ("vane_ud", "AUTO"),
        ("vane_ud", "SWING"),
    ]


async def test_horizontal_axis_writes_the_other_function():
    """The left/right axis must not be written to the up/down function."""
    controller = FakeController(horizontal_vane_list=["AUTO", "1", "SWING"])
    entity = make_entity(controller)

    await entity.async_set_swing_horizontal_mode("1")

    assert controller.calls == [("vane_lr", "1")]


def test_current_vane_position_is_reported():
    """A discrete position must be reported live from the controller."""
    controller = FakeController(vertical_vane_list=["AUTO", "1", "2", "3", "SWING"])
    controller.vertical_swing = "3"
    entity = make_entity(controller)
    assert entity.swing_mode == "3"


def test_refused_vane_write_drops_the_feature_at_the_entity():
    """The learned read-only latch must reach supported_features live."""
    controller = FakeController(vertical_vane_list=["AUTO", "1", "2", "3", "SWING"])
    entity = make_entity(controller)
    assert entity.supported_features & ClimateEntityFeature.SWING_MODE
    assert entity.swing_modes == ["auto", "1", "2", "3", "swing"]

    controller.vane_settable["VANEUD"] = False

    assert not entity.supported_features & ClimateEntityFeature.SWING_MODE
    assert entity.swing_modes == []


async def test_legacy_swing_vocabulary_maps_to_axis_writes():
    """Pre-2.3 automations sending Both/Vertical/Horizontal must not ERR."""
    controller = FakeController(
        vertical_vane_list=["AUTO", "1", "SWING"],
        horizontal_vane_list=["AUTO", "1", "SWING"],
    )
    entity = make_entity(controller)

    await entity.async_set_swing_mode("Both")
    await entity.async_set_swing_mode("Vertical")
    await entity.async_set_swing_mode("Horizontal")

    assert controller.calls == [
        ("vane_ud", "SWING"),
        ("vane_lr", "SWING"),
        ("vane_ud", "SWING"),
        ("vane_ud", "AUTO"),
        ("vane_lr", "SWING"),
    ]


def test_turn_on_off_features_advertised():
    """Home Assistant needs these declared for the turn_on/turn_off actions."""
    entity = make_entity()
    assert entity.supported_features & ClimateEntityFeature.TURN_ON
    assert entity.supported_features & ClimateEntityFeature.TURN_OFF
    assert entity.supported_features & ClimateEntityFeature.FAN_MODE


# --------------------------------------------------------------------------
# Availability & lifecycle
# --------------------------------------------------------------------------


def test_unavailable_when_controller_disconnected():
    """Availability must track the socket, not a slow retry counter."""
    controller = FakeController(connected=False)
    entity = make_entity(controller)
    assert entity.available is False

    controller.is_connected = True
    assert entity.available is True


def test_entity_does_not_poll():
    """The controller pushes changes, so Home Assistant should not poll."""
    assert make_entity().should_poll is False


def test_yaml_platform_is_gone():
    """Config entries only."""
    from custom_components.intesisbox import climate

    assert not hasattr(climate, "async_setup_platform")
    assert not hasattr(climate, "PLATFORM_SCHEMA")


def test_entity_takes_its_name_from_the_device():
    """With has_entity_name the device carries the name and the entity has none."""
    entity = make_entity(FakeController(), name="Study Air Con")
    assert entity.has_entity_name is True
    assert entity.name is None
    assert entity.device_info["name"] == "Study Air Con"


async def test_climate_subscribes_on_add_and_unsubscribes_on_remove():
    """The controller is shared and entry-owned; the entity only listens."""
    controller = FakeController()
    entity = make_entity(controller)
    assert controller._update_callbacks == []

    await entity.async_added_to_hass()
    assert controller._update_callbacks == [entity._on_controller_update]

    entity._call_on_remove_callbacks()
    assert controller._update_callbacks == []
    assert controller.stopped is False


# --------------------------------------------------------------------------
# Attributes, controls, options
# --------------------------------------------------------------------------


def test_attributes_report_both_vanes_and_the_update_type():
    controller = FakeController()
    controller.vertical_swing = "3"
    controller.horizontal_swing = "SWING"
    entity = make_entity(controller)
    attrs = entity.extra_state_attributes
    assert attrs["vertical_swing"] == "3"
    assert attrs["horizontal_swing"] == "swing"
    assert attrs["ha_update_type"] == "push"
    controller.is_connected = False
    assert entity.extra_state_attributes["ha_update_type"] == "poll"


async def test_set_temperature_with_a_mode_sets_the_mode_first():
    controller = FakeController()
    entity = make_entity(controller)
    await entity.async_set_temperature(
        **{ATTR_HVAC_MODE: HVACMode.COOL, ATTR_TEMPERATURE: 21.0}
    )
    assert controller.calls == [("mode", "COOL"), ("temperature", 21.0)]


async def test_turn_on_and_turn_off():
    controller = FakeController()
    entity = make_entity(controller)
    await entity.async_turn_on()
    await entity.async_turn_off()
    assert controller.calls == [("power", "ON"), ("power", "OFF")]


async def test_set_fan_mode_maps_to_the_device_speed():
    controller = FakeController()
    entity = make_entity(controller)
    await entity.async_set_fan_mode("medium")
    await entity.async_set_fan_mode("auto")
    assert controller.calls == [("fan_speed", "2"), ("fan_speed", "AUTO")]


def test_icon_and_hvac_mode_follow_power_and_mode():
    controller = FakeController()
    controller.mode = "HEAT"
    controller.is_on = False
    entity = make_entity(controller)
    assert entity.hvac_mode == HVACMode.OFF
    assert entity.icon is None
    controller.is_on = True
    assert entity.hvac_mode == HVACMode.HEAT
    assert entity.icon == "mdi:white-balance-sunny"


def test_on_controller_update_logs_connection_changes_and_guards_entity_id(caplog):
    controller = FakeController(connected=True)
    entity = make_entity(controller)
    writes: list[bool] = []
    entity.async_write_ha_state = lambda: writes.append(True)  # type: ignore[method-assign]
    entity.entity_id = None
    controller.is_connected = False
    with caplog.at_level(logging.INFO):
        entity._on_controller_update()
        assert writes == []
        entity.entity_id = "climate.study"
        controller.is_connected = True
        entity._on_controller_update()
    assert writes == [True]
    assert "Lost connection" in caplog.text
    assert "restored" in caplog.text


def test_temperature_step_and_precision_options():
    """Verify temperature step defaults to 0.5 and supports 1.0 via options."""
    assert make_entity().target_temperature_step == 0.5
    assert make_entity().precision == 0.5

    entry = MockConfigEntry(domain=DOMAIN, options={CONF_TEMPERATURE_STEP: 1.0})
    entity = make_entity(entry=entry)
    assert entity.target_temperature_step == 1.0
    assert entity.precision == 1.0


def test_heat_and_cool_temperature_clamps_from_options():
    """Verify configurable HEAT max and COOL min clamps (0 disables clamp)."""
    controller = FakeController()
    controller.min_setpoint = 16.0
    controller.max_setpoint = 31.0

    # Default heat clamp is 28.0
    entity = make_entity(controller)
    assert entity.max_temp == 31.0
    controller.mode = "HEAT"
    controller.is_on = True
    assert entity.max_temp == 28.0

    # Setting heat_max_temp = 0 disables the extra clamp
    no_cap_entry = MockConfigEntry(domain=DOMAIN, options={CONF_HEAT_MAX_TEMP: 0.0})
    assert make_entity(controller, entry=no_cap_entry).max_temp == 31.0

    # Custom heat max & cool min
    custom_entry = MockConfigEntry(
        domain=DOMAIN,
        options={CONF_HEAT_MAX_TEMP: 26.0, CONF_COOL_MIN_TEMP: 20.0},
    )
    custom = make_entity(controller, entry=custom_entry)
    assert custom.max_temp == 26.0
    controller.mode = "COOL"
    assert custom.min_temp == 20.0
    assert custom.max_temp == 31.0


async def test_async_set_temperature_clamps_in_heat_and_cool_modes():
    """Verify async_set_temperature enforces configured heat/cool bounds."""
    controller = FakeController()
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={CONF_HEAT_MAX_TEMP: 28.0, CONF_COOL_MIN_TEMP: 19.5},
    )
    entity = make_entity(controller, entry=entry)

    controller.mode = "HEAT"
    controller.is_on = True
    await entity.async_set_temperature(**{ATTR_TEMPERATURE: 30.0})
    assert controller.calls[-1] == ("temperature", 28.0)

    await entity.async_set_temperature(
        **{ATTR_TEMPERATURE: 17.0, ATTR_HVAC_MODE: HVACMode.COOL}
    )
    assert controller.calls[-1] == ("temperature", 19.5)


def test_swing_disabled_via_options():
    """Verify swing feature can be disabled via entry options."""
    entry = MockConfigEntry(domain=DOMAIN, options={CONF_ENABLE_SWING: False})
    controller = FakeController(
        vertical_vane_list=["AUTO", "1", "2", "3", "SWING"],
        horizontal_vane_list=["AUTO", "1", "SWING"],
    )
    controller.vertical_swing = "3"
    controller.horizontal_swing = "SWING"
    entity = make_entity(controller, entry=entry)

    assert not entity.supported_features & ClimateEntityFeature.SWING_MODE
    assert not entity.supported_features & ClimateEntityFeature.SWING_HORIZONTAL_MODE
    assert entity.swing_mode is None
    assert entity.swing_horizontal_mode is None
    assert entity.swing_modes == []
    assert entity.swing_horizontal_modes == []

    attrs = entity.extra_state_attributes
    assert "vertical_swing" not in attrs
    assert "horizontal_swing" not in attrs


async def test_two_stage_fan_option_for_four_speed_and_two_speed_units():
    """Two-stage fan works cleanly for both 4-speed and 2-speed units."""
    entry = MockConfigEntry(domain=DOMAIN, options={CONF_TWO_STAGE_FAN: True})

    # 4-speed unit: 1/2 -> low, 3/4 -> high
    ctrl4 = FakeController(fan_speed_list=["AUTO", "1", "2", "3", "4"])
    entity4 = make_entity(ctrl4, entry=entry)
    assert entity4.fan_modes == ["auto", "low", "high"]
    for raw, expected in [
        ("1", "low"),
        ("2", "low"),
        ("3", "high"),
        ("4", "high"),
        ("AUTO", "auto"),
    ]:
        ctrl4.fan_speed = raw
        assert entity4.fan_mode == expected
    await entity4.async_set_fan_mode("low")
    await entity4.async_set_fan_mode("high")
    assert ctrl4.calls == [("fan_speed", "1"), ("fan_speed", "3")]

    # 2-speed unit: 1 -> low, 2 -> high (must not drop high!)
    ctrl2 = FakeController(fan_speed_list=["AUTO", "1", "2"])
    entity2 = make_entity(ctrl2, entry=entry)
    assert entity2.fan_modes == ["auto", "low", "high"]
    ctrl2.fan_speed = "2"
    assert entity2.fan_mode == "high"
    await entity2.async_set_fan_mode("high")
    assert ctrl2.calls == [("fan_speed", "2")]


def test_two_stage_fan_without_auto():
    """Verify two-stage fan option on a unit without auto fan."""
    entry = MockConfigEntry(domain=DOMAIN, options={CONF_TWO_STAGE_FAN: True})
    controller = FakeController(fan_speed_list=["1", "2", "3", "4"])
    entity = make_entity(controller, entry=entry)
    assert entity.fan_modes == ["low", "high"]
