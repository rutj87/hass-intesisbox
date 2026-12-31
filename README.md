# IntesisBox for Home Assistant

Local control of Intesis IntesisBox and WMP air-conditioning gateways over TCP, with no cloud in the path.

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz)
[![GitHub release](https://img.shields.io/github/v/release/rutj87/hass-intesisbox)](https://github.com/rutj87/hass-intesisbox/releases)

This is an actively maintained fork of [jackmcintyre/hass-intesisbox](https://github.com/jackmcintyre/hass-intesisbox) (originally forked from [jnimmo/hass-intesisbox](https://github.com/jnimmo/hass-intesisbox)). It speaks the Intesis WMP protocol (ASCII over TCP, default port 3310) directly to the gateway on your LAN, so state changes are pushed to Home Assistant as they happen rather than polled. One config entry is one gateway is one device.

## Supported hardware

Any Intesis gateway that implements the WMP protocol. The integration reads the gateway's capabilities (modes, fan speeds, set point range, vane positions, and `INFO` metadata) from the device at connect time rather than assuming them, so it adapts to what each unit reports.

Real-world hardware quirks handled automatically:

- Gateways that ignore `LIMITS:VANEUD` or `LIMITS:VANELR` fall back to status-dump inference with default positions.
- Gateways that report vane positions but reject writes with `ERR` automatically mark the axis read-only and persist that learned state across Home Assistant restarts.
- Gateways that answer `PING` with `PONG:<rssi>` feed live Wi-Fi RSSI to the signal-strength sensor.
- Indoor units with slow serial confirmation (1.5–3.5s) are protected by a command-coalescing outbound queue and a 5-second optimistic lease window (with automatic `GET` rollback if the device responds `ERR`).

## Installation

### HACS

1. In HACS, open the three-dot menu and choose **Custom repositories**.
2. Add `https://github.com/rutj87/hass-intesisbox` with category **Integration**.
3. Search for **IntesisBox** in HACS and install it.
4. Restart Home Assistant.

### Manual

Copy the `custom_components/intesisbox` directory into the `custom_components` directory of your Home Assistant configuration, then restart Home Assistant.

## Configuration

Setup is through the UI only. YAML platform configuration was removed in 2.4.0.

1. Go to **Settings → Devices & services → Add integration** and choose **IntesisBox**.
2. The flow broadcasts a WMP UDP `DISCOVER` probe on port `3310`. If unconfigured gateways respond on your LAN, pick one from the list—or choose **Enter host manually** to provide a hostname/IP and custom TCP port.

The flow connects to the gateway and completes the WMP handshake before creating an entry. The gateway's MAC address becomes the entry's unique identity (and links the device to your network tracker), and the gateway's configured `DeviceName` is used as the default title when reported.

### Changing the address or port

If the gateway moves to a new IP, hostname, or TCP port, use **Reconfigure** from the entry's menu on the integration page. Entity IDs, names, areas, and history are preserved, and the MAC is verified so an entry cannot accidentally be pointed at a different gateway.

### Options

Click **Configure** on any IntesisBox entry to adjust per-device options (reloads the entry automatically without restarting Home Assistant):

| Option | Default | Description |
| --- | --- | --- |
| Enable Swing Mode | `true` | Enable or disable vertical/horizontal vane controls and attributes. Re-enabling also clears any persisted read-only vane latch so you can retry after hardware/firmware changes. |
| Two-stage fan unit | `false` | Restricts fan modes to `auto`, `low`, and `high`, mapping 2-, 3-, and 4+ speed protocol lists cleanly. |
| Target temperature step | `0.5 °C` | Choose `0.5 °C` or `1.0 °C` target temperature stepping and precision. |
| Maximum heating setpoint | `28.0 °C` | Optional upper clamp in `HEAT` mode (`0` uses the gateway's reported limit). |
| Minimum cooling setpoint | `0.0 °C` | Optional lower clamp in `COOL` mode (`0` uses the gateway's reported limit). |

## Entities

Each gateway is one device with the following entities:

| Entity | Platform | Notes |
| --- | --- | --- |
| Climate | `climate` | HVAC modes `off`, `heat`, `cool`, `dry`, `fan_only`, `heat_cool`, fan speeds, target temperature, and per-axis vertical/horizontal swing. |
| Ambient temperature | `sensor` | Live room temperature (`AMBTEMP`) in °C. Enabled by default. |
| Target temperature | `sensor` | Live setpoint (`SETPTEMP`) in °C. Diagnostic category, **disabled by default**. |
| Fault | `binary_sensor` | Problem class. On while the indoor unit reports `ERRSTATUS` other than `OK`. Diagnostic category. |
| Fault code | `sensor` | Raw `ERRCODE` token from the device. Diagnostic category. |
| Signal strength | `sensor` | Gateway Wi-Fi RSSI in dBm, refreshed on every keepalive. Diagnostic category, **disabled by default**. |
| Refresh state | `button` | Sends `GET,1:*` immediately to resync all functions. Diagnostic category. |
| Reconnect | `button` | Closes and re-establishes the TCP connection immediately (remains available while offline). Diagnostic category. |

All entities (except **Reconnect**) become unavailable while the TCP connection is down and recover automatically when it reconnects.

## Actions (Services)

- **`intesisbox.set_temperature_limits`**: Writes hardware-enforced setpoint limits directly to the gateway via `LIMITS:SETPTEMP,[min,max]` so limits are respected even from wall controllers. Target any IntesisBox device or entity and pass `min_temp` and `max_temp` in °C.
- **`intesisbox.refresh_state`**: Requests an immediate full state refresh (`GET,1:*`) for the targeted IntesisBox device(s).

## Diagnostics

The entry supports Home Assistant's diagnostics download (**Settings → Devices & services → IntesisBox → three-dot menu → Download diagnostics**). It includes the entry options, device model, firmware/hardware version, negotiated limits, learned read-only vanes, active leases, state snapshot, and running tasks. Host address, MAC, unique ID, and serial number are redacted automatically.

## Behaviour and limitations

- **Keepalive & dead-socket detection.** Sends `PING` every 45 seconds and closes/reconnects the socket if no inbound traffic arrives within 15 seconds, preventing half-open Wi-Fi sockets from wedging the integration. Reconnection uses exponential backoff (1.5s to 60s).
- **Two connections only.** A WMP gateway allows at most two simultaneous TCP connections. Avoid running multiple WMP clients against the same box.
- **Serialised writes with coalescing.** Commands are serialised with at most one write awaiting `ACK`/`ERR` at a time. Rapid adjustments to the same function coalesce in the outbound queue so only the latest target is transmitted. Rejected commands raise a Home Assistant error and automatically resync state via `GET`.
- **Legacy swing values.** Automations written against versions before 2.3 that call `climate.set_swing_mode` with `vertical`, `horizontal`, or `both` continue to work.

## Development

The project is managed with [uv](https://docs.astral.sh/uv/) and requires Python 3.14.2 or newer.

```sh
uv sync --group dev
uv run python -m pytest tests/ -q
```

Linting, formatting, spellcheck, and typing are enforced via `pre-commit` (`ruff`, `codespell`, `mypy`):

```sh
pre-commit run --all-files
```

## Credits

- [jnimmo/hass-intesisbox](https://github.com/jnimmo/hass-intesisbox) — original integration.
- [jackmcintyre/hass-intesisbox](https://github.com/jackmcintyre/hass-intesisbox) — transport rewrite, config flow, diagnostics, and test harness.
- The WMP protocol is specified by Intesis (HMS Industrial Networks); specification included as `wmp-protocol-specs-v1-9.pdf`.
