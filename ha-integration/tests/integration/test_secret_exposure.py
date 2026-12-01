"""Regression: voix secrets must never reach anything HA exposes.

Older voix versions held the OpenAI API key in `text.voix_openai_api_key`
and the WS token in `sensor.voix_ws_token` — as entity *state*, which
every HA user, the REST/WS API, history, the recorder DB and backups can
read. These tests set up an install that still carries that legacy
baggage and assert that after setup:

  • no entity state or attribute anywhere contains either secret,
  • the legacy entities are gone from the registry,
  • the OpenAI/OpenRouter keys are gone from the config entry,
  • the recorder was asked to purge the legacy entities' history (once),
  • no log line contains either secret,
  • the adoption push hands the token to the Voice PE without a
    `call_service` event (which the recorder would store).
"""
from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from custom_components.voix.const import (
    CONF_DAEMON_URL,
    CONF_OPENAI_API_KEY,
    CONF_OPENROUTER_API_KEY,
    CONF_WS_TOKEN,
    DOMAIN,
)
from custom_components.voix.secrets_hygiene import CONF_SECRETS_SCRUBBED

pytestmark = pytest.mark.enable_custom_integrations

OPENAI_KEY = "sk-proj-REGRESSION-openai-key-0123456789"
OPENROUTER_KEY = "sk-or-REGRESSION-openrouter-key-9876"
WS_TOKEN = "REGRESSION-ws-token-abcdefghijklmnop"
SECRETS = (OPENAI_KEY, OPENROUTER_KEY, WS_TOKEN)

DEVICE = "home-assistant-voice-aaaaaa"
SET_SERVER_SVC = "home_assistant_voice_aaaaaa_voix_set_server"


def _legacy_entry():
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.voix.const import CONF_DEFAULT_MODE, CONF_MODES, DEFAULT_MODES

    return MockConfigEntry(
        domain=DOMAIN,
        title="voix",
        data={CONF_OPENAI_API_KEY: OPENAI_KEY, CONF_WS_TOKEN: WS_TOKEN},
        options={
            CONF_MODES: dict(DEFAULT_MODES),
            CONF_DEFAULT_MODE: "default-realtime",
            CONF_OPENAI_API_KEY: OPENAI_KEY,
            CONF_OPENROUTER_API_KEY: OPENROUTER_KEY,
            CONF_DAEMON_URL: "ws://homeassistant.local:8765/ws",
            "discovered_devices": {DEVICE: {"friendly_name": "Office"}},
        },
        unique_id=DOMAIN,
    )


def _seed_legacy_entities(hass: Any, entry: Any) -> None:
    """Registry entries + states exactly as the old version left them."""
    from homeassistant.helpers import entity_registry as er

    reg = er.async_get(hass)
    reg.async_get_or_create(
        "text", DOMAIN, f"{entry.entry_id}-voix-openai-key",
        config_entry=entry, suggested_object_id="voix_openai_api_key",
    )
    reg.async_get_or_create(
        "sensor", DOMAIN, f"{entry.entry_id}-voix-ws-token",
        config_entry=entry, suggested_object_id="voix_ws_token",
    )
    hass.states.async_set("text.voix_openai_api_key", OPENAI_KEY, {"mode": "password"})
    hass.states.async_set("sensor.voix_ws_token", WS_TOKEN)


def _register_fake_recorder(hass: Any) -> list[dict]:
    calls: list[dict] = []

    async def _purge(call):
        calls.append(dict(call.data))

    hass.services.async_register("recorder", "purge_entities", _purge)
    return calls


def _assert_no_secret_in_states(hass: Any) -> None:
    for st in hass.states.async_all():
        blob = f"{st.state} {st.attributes!r}"
        for secret in SECRETS:
            assert secret not in blob, f"secret leaked via {st.entity_id}"


async def test_legacy_secrets_scrubbed_on_setup(hass: Any, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    entry = _legacy_entry()
    entry.add_to_hass(hass)
    _seed_legacy_entities(hass, entry)
    purge_calls = _register_fake_recorder(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    # Nothing in the state machine carries a secret.
    _assert_no_secret_in_states(hass)
    assert hass.states.get("text.voix_openai_api_key") is None
    assert hass.states.get("sensor.voix_ws_token") is None

    # Legacy entities removed from the registry.
    from homeassistant.helpers import entity_registry as er

    reg = er.async_get(hass)
    uids = {e.unique_id for e in er.async_entries_for_config_entry(reg, entry.entry_id)}
    assert f"{entry.entry_id}-voix-openai-key" not in uids
    assert f"{entry.entry_id}-voix-ws-token" not in uids

    # Provider keys gone from the config entry; WS token kept in data only.
    for store in (entry.data, entry.options):
        assert CONF_OPENAI_API_KEY not in store
        assert CONF_OPENROUTER_API_KEY not in store
    assert entry.data[CONF_WS_TOKEN] == WS_TOKEN
    assert CONF_WS_TOKEN not in entry.options

    # Recorder history purged for both legacy entities.
    assert len(purge_calls) == 1
    assert set(purge_calls[0]["entity_id"]) == {
        "text.voix_openai_api_key",
        "sensor.voix_ws_token",
    }
    assert purge_calls[0]["keep_days"] == 0
    assert entry.data[CONF_SECRETS_SCRUBBED] is True

    # No log line carries a secret.
    for secret in SECRETS:
        assert secret not in caplog.text

    # Reload: no second purge, still nothing exposed.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert len(purge_calls) == 1
    _assert_no_secret_in_states(hass)


async def test_new_entry_generated_token_never_exposed(hass: Any, caplog) -> None:
    """A fresh install generates a token; it must not show up anywhere either."""
    caplog.set_level(logging.DEBUG)
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    entry = MockConfigEntry(domain=DOMAIN, title="voix", data={}, options={}, unique_id=DOMAIN)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    token = entry.data[CONF_WS_TOKEN]
    assert token
    for st in hass.states.async_all():
        assert token not in f"{st.state} {st.attributes!r}", st.entity_id
    assert token not in caplog.text


async def test_adoption_push_keeps_token_off_the_event_bus(hass: Any, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    # A fake ESPHome config entry exposing the voix_set_server action.
    client = SimpleNamespace(execute_service=AsyncMock())
    set_server = SimpleNamespace(name="voix_set_server", key=1, args=[])
    esphome_entry = MockConfigEntry(domain="esphome", title=DEVICE, data={})
    esphome_entry.add_to_hass(hass)
    esphome_entry.runtime_data = SimpleNamespace(
        client=client,
        services={1: set_server},
        device_info=SimpleNamespace(name=DEVICE),
    )
    # The HA-side service exists too (voix uses it to detect voix-capable
    # devices); it must NOT be the path the token travels.
    service_calls: list[dict] = []

    async def _svc(call):
        service_calls.append(dict(call.data))

    hass.services.async_register("esphome", SET_SERVER_SVC, _svc)

    bus_payloads: list[str] = []
    hass.bus.async_listen("call_service", lambda ev: bus_payloads.append(repr(ev.data)))

    entry = _legacy_entry()
    entry.add_to_hass(hass)
    _register_fake_recorder(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    # The device got the token, through the direct client.
    client.execute_service.assert_awaited()
    svc_arg, data_arg = client.execute_service.await_args.args
    assert svc_arg is set_server
    assert data_arg == {"url": "ws://homeassistant.local:8765/ws", "token": WS_TOKEN}
    assert service_calls == []

    # No call_service event (recorded by the recorder) carried it.
    for payload in bus_payloads:
        assert WS_TOKEN not in payload
    assert WS_TOKEN not in caplog.text
