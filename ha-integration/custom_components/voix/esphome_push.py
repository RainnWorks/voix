"""Call a Voice PE's ESPHome API action without going through the HA event bus.

`hass.services.async_call("esphome", "<dev>_voix_set_server", {...token})`
fires a `call_service` event whose payload includes the token. The
recorder stores `call_service` events by default, so every adoption push
wrote the WS token into the HA database (and into backups of it).

This module looks up the ESPHome config entry that owns the action and
calls its API client directly, which sends the same native-API message
without an event. It relies on ESPHome integration internals
(`entry.runtime_data.{client,services,device_info}`), so every lookup is
defensive: if anything is missing, `async_execute_esphome_action`
returns False and the caller decides what to do.
"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


def _service_name(device_name: str, action: str) -> str:
    # Mirrors homeassistant.components.esphome.manager.build_service_name.
    return f"{device_name.replace('-', '_')}_{action}"


def find_esphome_action(hass: HomeAssistant, service_name: str) -> tuple[Any, Any] | None:
    """Return (api_client, user_service) for `esphome.<service_name>`, or None."""
    for entry in hass.config_entries.async_entries("esphome"):
        runtime = getattr(entry, "runtime_data", None)
        if runtime is None:
            continue
        client = getattr(runtime, "client", None)
        device_info = getattr(runtime, "device_info", None)
        services = getattr(runtime, "services", None) or {}
        name = getattr(device_info, "name", None)
        if client is None or not name:
            continue
        for svc in services.values():
            svc_name = getattr(svc, "name", None)
            if svc_name and _service_name(name, svc_name) == service_name:
                return client, svc
    return None


async def async_execute_esphome_action(
    hass: HomeAssistant, service_name: str, data: dict[str, Any]
) -> bool:
    """Run the action on the device directly. True on success."""
    found = find_esphome_action(hass, service_name)
    if found is None:
        return False
    client, svc = found
    try:
        await client.execute_service(svc, data)
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("voix: direct ESPHome call %s failed: %s", service_name, err)
        return False
    return True
