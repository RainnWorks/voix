"""Call a Voice PE's ESPHome API action without going through the HA event bus.

`hass.services.async_call("esphome", "<dev>_voix_set_server", {...token})`
fires a `call_service` event whose payload includes the token. The
recorder stores `call_service` events by default, so a push through the
service layer writes the WS token into the HA database (and into backups
of it). When the device is offline the ESPHome service handler also
raises, and HA logs the failed call at ERROR with the call data, which
again contains the token.

So the token only ever travels through this module: it looks up the
ESPHome config entry that owns the action and calls its API client
directly, which sends the native-API message with no event and no log.
There is deliberately no service-call fallback.

This relies on ESPHome integration internals
(`entry.runtime_data.{client,services,device_info,available}`), so every
lookup is defensive and the result says what happened; the caller decides
whether to retry later.
"""
from __future__ import annotations

from dataclasses import dataclass
import enum
import logging
from typing import Any

from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


class PushResult(enum.Enum):
    """Outcome of `async_execute_esphome_action`."""

    SENT = "sent"
    # The ESPHome entry exists but the device is not connected (or the
    # send failed). Retry when the device comes back online.
    OFFLINE = "offline"
    # No loaded ESPHome entry exposes this action (not adopted yet, ESPHome
    # not loaded yet, or ESPHome internals changed).
    NO_ACTION = "no_action"


@dataclass(frozen=True)
class EsphomeAction:
    """An ESPHome API action and the entry that can execute it."""

    entry_id: str
    device_name: str
    runtime: Any
    client: Any
    service: Any

    @property
    def available(self) -> bool:
        # Missing attribute (internals changed): assume connected and let
        # the send itself tell us otherwise.
        return bool(getattr(self.runtime, "available", True))


def _service_name(device_name: str, action: str) -> str:
    # Mirrors homeassistant.components.esphome.manager.build_service_name.
    return f"{device_name.replace('-', '_')}_{action}"


def find_esphome_action(hass: HomeAssistant, service_name: str) -> EsphomeAction | None:
    """Return the ESPHome action behind `esphome.<service_name>`, or None."""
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
                return EsphomeAction(entry.entry_id, name, runtime, client, svc)
    return None


def _redact(text: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


async def async_execute_esphome_action(
    hass: HomeAssistant,
    service_name: str,
    data: dict[str, Any],
    *,
    secrets: tuple[str, ...] = (),
) -> PushResult:
    """Run the action on the device through its ESPHome API client.

    Never logs `data`. `secrets` are additionally scrubbed from any error
    text that is logged, in case a library echoes the payload back.
    """
    found = find_esphome_action(hass, service_name)
    if found is None:
        return PushResult.NO_ACTION
    if not found.available:
        return PushResult.OFFLINE
    try:
        await found.client.execute_service(found.service, data)
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning(
            "voix: ESPHome action %s on %s failed (%s: %s); will retry when "
            "the device reconnects",
            service_name,
            found.device_name,
            type(err).__name__,
            _redact(str(err), secrets),
        )
        return PushResult.OFFLINE
    return PushResult.SENT
