"""Set up a config entry end-to-end through Home Assistant's loader.

The controller is faked at the single point __init__ creates it; everything
downstream - platform forwarding, runtime_data, the device registry, entity
naming, availability, services, learned-vane persistence, unload - is Home
Assistant's own code running against this integration's real modules.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.intesisbox import (
    ATTR_MAX_TEMP,
    ATTR_MIN_TEMP,
    DOMAIN,
    SERVICE_REFRESH_STATE,
    SERVICE_SET_TEMPERATURE_LIMITS,
    _learned_store,
)
from custom_components.intesisbox.intesisbox import IntesisBoxCommandError
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PORT, STATE_UNAVAILABLE
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .test_climate import FakeController

MAC = "001DC9A2C911"


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations):
    """Let the harness load custom_components/intesisbox."""


async def _set_up(hass, fake, *, port: int | None = None):
    data: dict[str, object] = {CONF_HOST: "ac-study.internal"}
    if port is not None:
        data[CONF_PORT] = port
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MAC,
        title="Study Air Con",
        data=data,
    )
    entry.add_to_hass(hass)
    with patch(
        "custom_components.intesisbox.IntesisBox", return_value=fake
    ) as mock_cls:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry, mock_cls


async def test_entry_sets_up_every_platform_on_one_device(hass):
    """Climate, sensors, fault, and buttons all attach to one device."""
    fake = FakeController(vertical_vane_list=["AUTO", "1", "2", "SWING"])
    fake.ambient_temperature = 21.5
    fake.setpoint = 22.0
    entry, mock_cls = await _set_up(hass, fake, port=3315)

    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data is fake
    assert fake.connect_timeouts == [30]
    assert mock_cls.call_args.kwargs["port"] == 3315

    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, MAC)})
    assert device is not None
    assert device.name == "Study Air Con"
    assert device.model == "TO-RC-WMP-1"
    assert device.sw_version == "v1.3.3"
    assert device.hw_version == "1.0.0"
    assert device.serial_number == "999K0021"
    assert (dr.CONNECTION_NETWORK_MAC, dr.format_mac(MAC)) in device.connections

    climate = hass.states.get("climate.study_air_con")
    assert climate is not None
    assert climate.attributes["friendly_name"] == "Study Air Con"

    ambient = hass.states.get("sensor.study_air_con_ambient_temperature")
    assert ambient is not None
    assert ambient.state == "21.5"

    fault = hass.states.get("binary_sensor.study_air_con_fault")
    assert fault is not None
    assert fault.state == "off"

    code = hass.states.get("sensor.study_air_con_fault_code")
    assert code is not None
    assert code.state == "0"

    assert hass.states.get("button.study_air_con_refresh_state") is not None
    assert hass.states.get("button.study_air_con_reconnect") is not None

    registry = er.async_get(hass)
    for disabled_id in (
        "sensor.study_air_con_signal_strength",
        "sensor.study_air_con_target_temperature",
    ):
        reg_entry = registry.async_get(disabled_id)
        assert reg_entry is not None
        assert reg_entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
        assert hass.states.get(disabled_id) is None

    for entity_id in (
        "climate.study_air_con",
        "sensor.study_air_con_ambient_temperature",
        "sensor.study_air_con_target_temperature",
        "binary_sensor.study_air_con_fault",
        "sensor.study_air_con_fault_code",
        "sensor.study_air_con_signal_strength",
        "button.study_air_con_refresh_state",
        "button.study_air_con_reconnect",
    ):
        assert registry.async_get(entity_id).device_id == device.id


async def test_a_push_from_the_device_reaches_the_entities(hass):
    """State written on the controller's callback, not on a poll."""
    fake = FakeController()
    await _set_up(hass, fake)

    fake.error_status = "ERR"
    fake.error_code = "E7"
    fake.ambient_temperature = 24.5
    fake.push()
    await hass.async_block_till_done()

    assert hass.states.get("binary_sensor.study_air_con_fault").state == "on"
    assert hass.states.get("sensor.study_air_con_fault_code").state == "E7"
    assert hass.states.get("sensor.study_air_con_ambient_temperature").state == "24.5"


async def test_losing_the_socket_makes_entities_unavailable_except_reconnect(hass):
    fake = FakeController()
    await _set_up(hass, fake)

    fake.is_connected = False
    fake.push()
    await hass.async_block_till_done()

    assert hass.states.get("climate.study_air_con").state == STATE_UNAVAILABLE
    assert (
        hass.states.get("binary_sensor.study_air_con_fault").state == STATE_UNAVAILABLE
    )
    assert (
        hass.states.get("button.study_air_con_refresh_state").state == STATE_UNAVAILABLE
    )
    assert hass.states.get("button.study_air_con_reconnect").state != STATE_UNAVAILABLE


async def test_services_set_limits_and_refresh_and_unregister_on_unload(hass):
    """Domain services target devices/entities and clean up on last unload."""
    fake = FakeController()
    entry, _ = await _set_up(hass, fake)
    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, MAC)})
    assert device is not None

    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_TEMPERATURE_LIMITS,
        {
            "entity_id": "climate.study_air_con",
            ATTR_MIN_TEMP: 19.0,
            ATTR_MAX_TEMP: 26.5,
        },
        blocking=True,
    )
    assert ("limits", (19.0, 26.5)) in fake.calls

    await hass.services.async_call(
        DOMAIN,
        SERVICE_REFRESH_STATE,
        {"device_id": device.id},
        blocking=True,
    )
    assert ("refresh", None) in fake.calls

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_TEMPERATURE_LIMITS,
            {ATTR_MIN_TEMP: 28.0, ATTR_MAX_TEMP: 26.0},
            blocking=True,
        )

    fake.command_error = IntesisBoxCommandError("ERR")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_TEMPERATURE_LIMITS,
            {ATTR_MIN_TEMP: 18.0, ATTR_MAX_TEMP: 27.0},
            blocking=True,
        )

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert not hass.services.has_service(DOMAIN, SERVICE_SET_TEMPERATURE_LIMITS)
    assert not hass.services.has_service(DOMAIN, SERVICE_REFRESH_STATE)


async def test_learned_readonly_vanes_persist_across_reload_and_clean_on_remove(hass):
    """Read-only vanes learned via ERR are persisted and reloaded automatically."""
    fake1 = FakeController(vertical_vane_list=["AUTO", "1", "SWING"])
    entry, _ = await _set_up(hass, fake1)

    fake1.trigger_vane_readonly("VANEUD")
    await hass.async_block_till_done()

    stored = await _learned_store(hass, entry.entry_id).async_load()
    assert stored == {"readonly_vanes": ["VANEUD"]}

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    fake2 = FakeController(vertical_vane_list=["AUTO", "1", "SWING"])
    with patch(
        "custom_components.intesisbox.IntesisBox", return_value=fake2
    ) as mock_cls:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert mock_cls.call_args.kwargs["readonly_vanes"] == {"VANEUD"}

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert await _learned_store(hass, entry.entry_id).async_load() is None


async def test_unload_stops_the_controller(hass):
    fake = FakeController()
    entry, _ = await _set_up(hass, fake)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.NOT_LOADED
    assert fake.stopped is True
    assert hass.states.get("climate.study_air_con").state == STATE_UNAVAILABLE


async def test_a_failed_handshake_leaves_the_entry_retrying(hass):
    """ConfigEntryNotReady, and the controller it opened is stopped."""
    fake = FakeController()
    fake.connect_result = False
    entry = MockConfigEntry(domain=DOMAIN, unique_id=MAC, data={CONF_HOST: "192.0.2.1"})
    entry.add_to_hass(hass)

    with patch("custom_components.intesisbox.IntesisBox", return_value=fake):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert fake.stopped is True


async def test_a_failed_platform_unload_keeps_the_controller_running(hass):
    fake = FakeController()
    entry, _ = await _set_up(hass, fake)
    with patch.object(
        hass.config_entries, "async_unload_platforms", new=AsyncMock(return_value=False)
    ):
        assert not await hass.config_entries.async_unload(entry.entry_id)
    assert fake.stopped is False
