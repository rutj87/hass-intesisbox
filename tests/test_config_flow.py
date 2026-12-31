"""Tests for the config flow.

These run against a real Home Assistant instance from the test harness, so
the unique-id, abort, discovery, reconfigure, and options machinery is Home
Assistant's own rather than a stand-in.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.intesisbox import (
    CONF_COOL_MIN_TEMP,
    CONF_ENABLE_SWING,
    CONF_HEAT_MAX_TEMP,
    CONF_TEMPERATURE_STEP,
    CONF_TWO_STAGE_FAN,
    DOMAIN,
    _learned_store,
)
from custom_components.intesisbox.config_flow import CONF_DEVICE, MANUAL_ENTRY
from custom_components.intesisbox.intesisbox import DEFAULT_PORT, DiscoveredDevice
from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.data_entry_flow import FlowResultType

MAC = "001DC9A2C911"
OTHER_MAC = "001DC9FFFFFF"


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations):
    """Let the harness load custom_components/intesisbox."""


@pytest.fixture(autouse=True)
def _skip_entry_setup():
    """Creating an entry must not try to reach a device."""
    with patch("custom_components.intesisbox.async_setup_entry", return_value=True):
        yield


@pytest.fixture(autouse=True)
def _no_discovery_by_default():
    """Keep UDP discovery quiet unless a test explicitly supplies devices."""
    with patch(
        "custom_components.intesisbox.config_flow._async_discover", return_value=[]
    ):
        yield


def _device(mac: str | None, name: str | None = None):
    """Stand in for the device the flow would contact."""
    return patch(
        "custom_components.intesisbox.config_flow._async_identify",
        return_value=(mac, name),
    )


async def _start_user_flow(hass):
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )


# --------------------------------------------------------------------------
# Manual setup & naming
# --------------------------------------------------------------------------


async def test_user_flow_creates_entry_keyed_on_mac(hass):
    """A reachable device becomes an entry whose identity is its MAC."""
    result = await _start_user_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    with _device(MAC, "StudyAC"):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "ac-study.internal", CONF_PORT: 3311}
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "StudyAC"
    assert result["data"] == {CONF_HOST: "ac-study.internal", CONF_PORT: 3311}
    assert result["result"].unique_id == MAC


async def test_user_flow_falls_back_to_host_when_device_has_no_name(hass):
    """If ID omits DeviceName, the entered host is used as the title."""
    result = await _start_user_flow(hass)
    with _device(MAC, None):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "ac-study.internal"}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "ac-study.internal"
    assert result["data"] == {CONF_HOST: "ac-study.internal", CONF_PORT: DEFAULT_PORT}


async def test_user_flow_reports_an_unreachable_host(hass):
    """A host that never completes the handshake stays on the form."""
    result = await _start_user_flow(hass)

    with _device(None):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "192.0.2.1"}
        )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    assert not hass.config_entries.async_entries(DOMAIN)


# --------------------------------------------------------------------------
# UDP discovery picker
# --------------------------------------------------------------------------


async def test_user_flow_offers_udp_discovered_devices(hass):
    """Unconfigured LAN gateways appear in pick_device and can be added in one click."""
    discovered = [
        DiscoveredDevice("TO-RC-WMP-1", MAC, "192.0.2.20", "ASCII", "v1.3.3", "-50")
    ]
    with patch(
        "custom_components.intesisbox.config_flow._async_discover",
        return_value=discovered,
    ):
        result = await _start_user_flow(hass)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "pick_device"

    with _device(MAC, "LoungeAC"):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_DEVICE: MAC}
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "LoungeAC"
    assert result["data"] == {CONF_HOST: "192.0.2.20", CONF_PORT: DEFAULT_PORT}
    assert result["result"].unique_id == MAC


async def test_pick_device_manual_fallback(hass):
    """Choosing manual entry from pick_device opens the manual host/port form."""
    discovered = [
        DiscoveredDevice("TO-RC-WMP-1", MAC, "192.0.2.20", "ASCII", "v1.3.3", "-50")
    ]
    with patch(
        "custom_components.intesisbox.config_flow._async_discover",
        return_value=discovered,
    ):
        result = await _start_user_flow(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_DEVICE: MANUAL_ENTRY}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"


# --------------------------------------------------------------------------
# Deduplication & reconfigure
# --------------------------------------------------------------------------


async def test_same_device_under_a_new_host_updates_the_entry(hass):
    """Re-adding a known box by another name must not open a second socket."""
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=MAC, data={CONF_HOST: "192.0.2.50"}
    )
    entry.add_to_hass(hass)

    result = await _start_user_flow(hass)
    with _device(MAC):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "ac-study.internal", CONF_PORT: 3310}
        )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1
    assert entry.data[CONF_HOST] == "ac-study.internal"


async def test_reconfigure_moves_the_same_device_and_port(hass):
    """A new address or port for the same MAC is accepted in place."""
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=MAC, data={CONF_HOST: "192.0.2.50", CONF_PORT: 3310}
    )
    entry.add_to_hass(hass)

    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"

    with _device(MAC):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "192.0.2.77", CONF_PORT: 3312}
        )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == {CONF_HOST: "192.0.2.77", CONF_PORT: 3312}
    assert entry.unique_id == MAC


async def test_reconfigure_refuses_a_different_device(hass):
    """Pointing an entry at some other box is a mistake, not a move."""
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=MAC, data={CONF_HOST: "192.0.2.50"}
    )
    entry.add_to_hass(hass)

    result = await entry.start_reconfigure_flow(hass)
    with _device(OTHER_MAC):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "192.0.2.77"}
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "unique_id_mismatch"
    assert entry.data[CONF_HOST] == "192.0.2.50"


async def test_reconfigure_adopts_an_identity_for_a_never_connected_entry(hass):
    """An entry that never finished a handshake has no MAC yet; it gains one."""
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=None, data={CONF_HOST: "192.0.2.1"}
    )
    entry.add_to_hass(hass)

    result = await entry.start_reconfigure_flow(hass)
    with _device(MAC):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "192.0.2.77"}
        )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.unique_id == MAC
    assert entry.data[CONF_HOST] == "192.0.2.77"


async def test_reconfigure_does_not_steal_another_entry_identity(hass):
    """A never-connected entry cannot be pointed at a box another entry owns."""
    owner = MockConfigEntry(
        domain=DOMAIN, unique_id=MAC, data={CONF_HOST: "192.0.2.50"}
    )
    owner.add_to_hass(hass)
    orphan = MockConfigEntry(
        domain=DOMAIN, unique_id=None, data={CONF_HOST: "192.0.2.1"}
    )
    orphan.add_to_hass(hass)

    result = await orphan.start_reconfigure_flow(hass)
    with _device(MAC):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "192.0.2.50"}
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert orphan.unique_id is None


# --------------------------------------------------------------------------
# Identify helper & unexpected errors
# --------------------------------------------------------------------------


async def test_identify_returns_mac_and_name_and_always_closes_socket(hass):
    from custom_components.intesisbox import config_flow

    class FakeBox:
        instances: list = []
        ok = True
        device_mac_address = MAC
        device_name = "HallwayAC"

        def __init__(self, host, port=DEFAULT_PORT, loop=None):
            self.port = port
            self.stopped = False
            FakeBox.instances.append(self)

        async def async_connect(self, timeout=30):
            return FakeBox.ok

        def stop(self):
            self.stopped = True

    with patch.object(config_flow, "IntesisBox", FakeBox):
        assert await config_flow._async_identify(hass, "a-host", 3315) == (
            MAC,
            "HallwayAC",
        )
        FakeBox.ok = False
        assert await config_flow._async_identify(hass, "a-host") == (None, None)
    assert len(FakeBox.instances) == 2
    assert FakeBox.instances[0].port == 3315
    assert all(box.stopped for box in FakeBox.instances)


async def test_user_flow_reports_an_unexpected_error(hass):
    result = await _start_user_flow(hass)
    with patch(
        "custom_components.intesisbox.config_flow._async_identify",
        side_effect=RuntimeError("boom"),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "x"}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "unknown"}


async def test_options_flow_and_clears_learned_vanes_on_enable_swing(hass):
    """Test options flow updates all options and clears persisted read-only vanes."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MAC,
        data={CONF_HOST: "192.0.2.10"},
        options={CONF_ENABLE_SWING: False, CONF_TWO_STAGE_FAN: False},
    )
    entry.add_to_hass(hass)

    store = _learned_store(hass, entry.entry_id)
    await store.async_save({"readonly_vanes": ["VANEUD"]})

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_ENABLE_SWING: True,
            CONF_TWO_STAGE_FAN: True,
            CONF_TEMPERATURE_STEP: "1.0",
            CONF_HEAT_MAX_TEMP: 26.5,
            CONF_COOL_MIN_TEMP: 19.0,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {
        CONF_ENABLE_SWING: True,
        CONF_TWO_STAGE_FAN: True,
        CONF_TEMPERATURE_STEP: 1.0,
        CONF_HEAT_MAX_TEMP: 26.5,
        CONF_COOL_MIN_TEMP: 19.0,
    }
    assert await store.async_load() is None
