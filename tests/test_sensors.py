"""Tests for sensors, binary sensors, and diagnostic buttons."""

from __future__ import annotations

from custom_components.intesisbox import DOMAIN, binary_sensor, button, sensor
from custom_components.intesisbox.binary_sensor import IntesisBoxFault
from custom_components.intesisbox.button import (
    IntesisBoxReconnectButton,
    IntesisBoxRefreshButton,
)
from custom_components.intesisbox.climate import IntesisBoxAC
from custom_components.intesisbox.sensor import (
    IntesisBoxAmbientTemperature,
    IntesisBoxFaultCode,
    IntesisBoxSignalStrength,
    IntesisBoxTargetTemperature,
)
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.button import ButtonDeviceClass
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import EntityCategory, UnitOfTemperature
from homeassistant.helpers import device_registry as dr

from .test_climate import FakeController, FakeHass


def _attach(entity):
    entity.hass = FakeHass()
    return entity


def test_ambient_and_target_temperature_sensors():
    controller = FakeController()
    controller.ambient_temperature = 21.5
    controller.setpoint = 23.0

    ambient = _attach(IntesisBoxAmbientTemperature(controller, "Study Air Con"))
    assert ambient.native_value == 21.5
    assert ambient.device_class is SensorDeviceClass.TEMPERATURE
    assert ambient.native_unit_of_measurement == UnitOfTemperature.CELSIUS
    assert ambient.entity_registry_enabled_default is True

    target = _attach(IntesisBoxTargetTemperature(controller, "Study Air Con"))
    assert target.native_value == 23.0
    assert target.device_class is SensorDeviceClass.TEMPERATURE
    assert target.entity_category is EntityCategory.DIAGNOSTIC
    assert target.entity_registry_enabled_default is False


def test_fault_is_off_while_the_unit_reports_ok():
    controller = FakeController()
    fault = _attach(IntesisBoxFault(controller, "Study Air Con"))
    assert fault.is_on is False
    assert fault.device_class is BinarySensorDeviceClass.PROBLEM
    assert fault.entity_category is EntityCategory.DIAGNOSTIC


def test_fault_turns_on_when_the_unit_reports_err():
    controller = FakeController()
    fault = _attach(IntesisBoxFault(controller, "Study Air Con"))
    controller.error_status = "ERR"
    assert fault.is_on is True


def test_fault_is_unknown_until_the_device_has_said():
    controller = FakeController()
    controller.error_status = None
    fault = _attach(IntesisBoxFault(controller, "Study Air Con"))
    assert fault.is_on is None


def test_fault_code_is_reported_verbatim():
    controller = FakeController()
    controller.error_code = "E7"
    code = _attach(IntesisBoxFaultCode(controller, "Study Air Con"))
    assert code.native_value == "E7"
    assert code.entity_category is EntityCategory.DIAGNOSTIC


def test_signal_strength_is_an_integer_in_dbm():
    controller = FakeController()
    rssi = _attach(IntesisBoxSignalStrength(controller, "Study Air Con"))
    assert rssi.native_value == -54
    assert rssi.native_unit_of_measurement == "dBm"
    assert rssi.device_class is SensorDeviceClass.SIGNAL_STRENGTH
    assert rssi.entity_registry_enabled_default is False


def test_signal_strength_tolerates_garbage():
    controller = FakeController()
    controller.rssi = "n/a"
    rssi = _attach(IntesisBoxSignalStrength(controller, "Study Air Con"))
    assert rssi.native_value is None
    controller.rssi = None
    assert rssi.native_value is None


async def test_diagnostic_buttons_press_and_availability():
    controller = FakeController(connected=False)
    refresh = _attach(IntesisBoxRefreshButton(controller, "Study Air Con"))
    reconnect = _attach(IntesisBoxReconnectButton(controller, "Study Air Con"))

    assert refresh.available is False
    assert reconnect.available is True
    assert reconnect.device_class is ButtonDeviceClass.RESTART

    await reconnect.async_press()
    controller.is_connected = True
    assert refresh.available is True
    await refresh.async_press()

    assert controller.calls == [("reconnect", None), ("refresh", None)]


def test_diagnostics_are_unavailable_when_the_socket_is_down():
    controller = FakeController(connected=False)
    fault = _attach(IntesisBoxFault(controller, "Study Air Con"))
    assert fault.available is False
    controller.is_connected = True
    assert fault.available is True


def test_all_entities_land_on_the_same_device_with_mac_connection():
    """All entities share one device with MAC network connection & INFO metadata."""
    controller = FakeController()
    climate = IntesisBoxAC(controller, name="Study Air Con")
    ambient = IntesisBoxAmbientTemperature(controller, "Study Air Con")
    target = IntesisBoxTargetTemperature(controller, "Study Air Con")
    fault = IntesisBoxFault(controller, "Study Air Con")
    code = IntesisBoxFaultCode(controller, "Study Air Con")
    refresh = IntesisBoxRefreshButton(controller, "Study Air Con")
    reconnect = IntesisBoxReconnectButton(controller, "Study Air Con")

    expected = {(DOMAIN, controller.device_mac_address)}
    expected_conn = {
        (dr.CONNECTION_NETWORK_MAC, dr.format_mac(controller.device_mac_address))
    }
    for ent in (climate, ambient, target, fault, code, refresh, reconnect):
        assert ent.device_info["identifiers"] == expected
        assert ent.device_info["connections"] == expected_conn
        assert ent.device_info["serial_number"] == "999K0021"
        assert ent.device_info["hw_version"] == "1.0.0"

    assert (
        len(
            {
                climate.unique_id,
                ambient.unique_id,
                target.unique_id,
                fault.unique_id,
                code.unique_id,
                refresh.unique_id,
                reconnect.unique_id,
            }
        )
        == 7
    )


def test_platform_parallel_updates():
    assert sensor.PARALLEL_UPDATES == 0
    assert binary_sensor.PARALLEL_UPDATES == 0
    assert button.PARALLEL_UPDATES == 1


def test_entities_use_translation_keys():
    controller = FakeController()
    assert IntesisBoxFault(controller, "x").translation_key == "fault"
    assert IntesisBoxFaultCode(controller, "x").translation_key == "fault_code"
    assert (
        IntesisBoxSignalStrength(controller, "x").translation_key == "signal_strength"
    )
    assert (
        IntesisBoxAmbientTemperature(controller, "x").translation_key
        == "ambient_temperature"
    )
    assert (
        IntesisBoxTargetTemperature(controller, "x").translation_key
        == "target_temperature"
    )
    assert IntesisBoxRefreshButton(controller, "x").translation_key == "refresh_state"
    assert IntesisBoxReconnectButton(controller, "x").translation_key == "reconnect"


async def test_diagnostic_entity_unsubscribes_on_remove():
    controller = FakeController()
    fault = _attach(IntesisBoxFault(controller, "x"))
    await fault.async_added_to_hass()
    assert len(controller._update_callbacks) == 1
    fault._call_on_remove_callbacks()
    assert controller._update_callbacks == []
    assert controller.stopped is False
