"""Regression: the WS token reaches a Voice PE only over its ESPHome API client.

0.2.0 and 0.2.1 fell back to `hass.services.async_call("esphome",
"<dev>_voix_set_server", {..token..})` whenever the direct push failed,
which it always did while the device was offline (ESPHome restores the
device's actions from storage, so the HA service exists, but there is no
connection). That fallback wrote the token into the recorder's
`call_service` events, and the ESPHome handler's failure was logged by HA
Core at ERROR with the call data, token included.

These tests pin the new behaviour:
  • offline device → no service call, no event, no token in the logs;
  • it comes back online (entity available / ESPHome entry reloaded) →
    one push over the API client;
  • a failing send never logs the token;
  • no ESPHome API client → no push at all, still no service call;
  • setup raises no ERROR lines and no debug notifications;
  • duplicate device records are merged and orphaned text entities go.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from custom_components.voix.const import (
    CONF_DAEMON_URL,
    CONF_DEFAULT_MODE,
    CONF_MODES,
    CONF_WS_TOKEN,
    DEFAULT_MODES,
    DOMAIN,
)

pytestmark = pytest.mark.enable_custom_integrations

WS_TOKEN = "REGRESSION-offline-ws-token-0123456789"
DEVICE = "home-assistant-voice-bbbbbb"
SLUG = "home_assistant_voice_bbbbbb"
SET_SERVER_SVC = f"{SLUG}_voix_set_server"
SET_STATE_SVC = f"{SLUG}_voix_set_state"
DAEMON_URL = "ws://homeassistant.local:8765/ws"


def _voix_entry(devices: dict | None = None):
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    return MockConfigEntry(
        domain=DOMAIN,
        title="voix",
        data={CONF_WS_TOKEN: WS_TOKEN, "secrets_scrubbed_v1": True},
        options={
            CONF_MODES: dict(DEFAULT_MODES),
            CONF_DEFAULT_MODE: "default-realtime",
            CONF_DAEMON_URL: DAEMON_URL,
            "discovered_devices": (
                devices if devices is not None else {DEVICE: {"friendly_name": "Office"}}
            ),
        },
        unique_id=DOMAIN,
    )


class FakeEsphome:
    """An ESPHome config entry + runtime + HA services, as ESPHome leaves them."""

    def __init__(self, hass: Any, *, available: bool, with_runtime: bool = True) -> None:
        from pytest_homeassistant_custom_component.common import MockConfigEntry

        self.hass = hass
        self.client = SimpleNamespace(execute_service=AsyncMock())
        self.set_server = SimpleNamespace(name="voix_set_server", key=1, args=[])
        self.set_state = SimpleNamespace(name="voix_set_state", key=2, args=[])
        self.entry = MockConfigEntry(domain="esphome", title=DEVICE, data={})
        self.entry.add_to_hass(hass)
        if with_runtime:
            self.entry.runtime_data = SimpleNamespace(
                client=self.client,
                services={1: self.set_server, 2: self.set_state},
                device_info=SimpleNamespace(name=DEVICE),
                available=available,
            )
        # ESPHome registers the actions as HA services even while the
        # device is offline (restored from storage). voix must never call
        # them for the token; record any call so the test can assert that.
        self.service_calls: list[tuple[str, dict]] = []
        for svc in (SET_SERVER_SVC, SET_STATE_SVC):
            hass.services.async_register("esphome", svc, self._record(svc))
        # One ESPHome entity of the device, currently unavailable.
        from homeassistant.helpers import entity_registry as er

        self.entity_id = er.async_get(hass).async_get_or_create(
            "switch", "esphome", f"{DEVICE}-mute",
            config_entry=self.entry, suggested_object_id=f"{SLUG}_mute",
        ).entity_id
        hass.states.async_set(self.entity_id, "unavailable")

    def _record(self, svc: str):
        async def _handler(call):
            self.service_calls.append((svc, dict(call.data)))

        return _handler

    def go_online(self) -> None:
        self.entry.runtime_data.available = True

    def server_pushes(self) -> list[dict]:
        return [
            c.args[1]
            for c in self.client.execute_service.await_args_list
            if c.args[0] is self.set_server
        ]


def _watch_bus(hass: Any) -> list[str]:
    payloads: list[str] = []
    hass.bus.async_listen("call_service", lambda ev: payloads.append(repr(ev.data)))
    return payloads


async def _setup(hass: Any, entry: Any) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _assert_token_never_leaked(fake: FakeEsphome, bus: list[str], caplog) -> None:
    assert fake.service_calls == [], "token push went through an HA service call"
    for payload in bus:
        assert WS_TOKEN not in payload
    assert WS_TOKEN not in caplog.text


async def test_offline_device_gets_no_service_call_then_push_when_online(
    hass: Any, caplog
) -> None:
    caplog.set_level(logging.DEBUG)
    fake = FakeEsphome(hass, available=False)
    bus = _watch_bus(hass)

    await _setup(hass, _voix_entry())

    # Offline: nothing sent anywhere, no token in logs or events.
    fake.client.execute_service.assert_not_awaited()
    _assert_token_never_leaked(fake, bus, caplog)
    assert "is offline" in caplog.text

    # Unrelated state changes don't trigger a push.
    hass.states.async_set("light.kitchen", "on")
    await hass.async_block_till_done()
    fake.client.execute_service.assert_not_awaited()

    # The device reconnects: its ESPHome entity becomes available.
    fake.go_online()
    hass.states.async_set(fake.entity_id, "off")
    await hass.async_block_till_done()

    assert fake.server_pushes() == [{"url": DAEMON_URL, "token": WS_TOKEN}]
    _assert_token_never_leaked(fake, bus, caplog)

    # Further state changes don't re-push: the device is no longer parked.
    hass.states.async_set(fake.entity_id, "on")
    await hass.async_block_till_done()
    assert len(fake.server_pushes()) == 1


async def test_offline_device_pushed_when_esphome_entry_reloads(hass: Any, caplog) -> None:
    from homeassistant.config_entries import (
        SIGNAL_CONFIG_ENTRY_CHANGED,
        ConfigEntryChange,
        ConfigEntryState,
    )
    from homeassistant.helpers.dispatcher import async_dispatcher_send

    caplog.set_level(logging.DEBUG)
    fake = FakeEsphome(hass, available=False)
    bus = _watch_bus(hass)
    await _setup(hass, _voix_entry())
    fake.client.execute_service.assert_not_awaited()

    fake.go_online()
    fake.entry.mock_state(hass, ConfigEntryState.LOADED)
    async_dispatcher_send(
        hass, SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntryChange.UPDATED, fake.entry
    )
    await hass.async_block_till_done()
    # Don't let teardown try to unload the (fake) ESPHome integration.
    fake.entry.mock_state(hass, ConfigEntryState.NOT_LOADED)

    assert fake.server_pushes() == [{"url": DAEMON_URL, "token": WS_TOKEN}]
    _assert_token_never_leaked(fake, bus, caplog)


async def test_online_device_pushed_directly(hass: Any, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    fake = FakeEsphome(hass, available=True)
    bus = _watch_bus(hass)
    await _setup(hass, _voix_entry())

    assert fake.server_pushes() == [{"url": DAEMON_URL, "token": WS_TOKEN}]
    _assert_token_never_leaked(fake, bus, caplog)


async def test_failed_send_never_logs_token(hass: Any, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    fake = FakeEsphome(hass, available=True)
    # A library that echoes the payload in its error must not leak it.
    fake.client.execute_service.side_effect = ConnectionError(
        f"lost connection while sending {{'token': '{WS_TOKEN}'}}"
    )
    bus = _watch_bus(hass)
    await _setup(hass, _voix_entry())

    fake.client.execute_service.assert_awaited()
    assert "will retry when the device reconnects" in caplog.text
    _assert_token_never_leaked(fake, bus, caplog)

    # It is retried once the device's entity comes back.
    fake.client.execute_service.side_effect = None
    hass.states.async_set(fake.entity_id, "off")
    await hass.async_block_till_done()
    assert {"url": DAEMON_URL, "token": WS_TOKEN} in fake.server_pushes()


async def test_no_api_client_means_no_push_and_no_service_call(hass: Any, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    fake = FakeEsphome(hass, available=True, with_runtime=False)
    bus = _watch_bus(hass)
    await _setup(hass, _voix_entry())

    fake.client.execute_service.assert_not_awaited()
    _assert_token_never_leaked(fake, bus, caplog)
    assert "never sends the token through a service call" in caplog.text


async def test_setup_is_quiet(hass: Any, caplog) -> None:
    """No ERROR lines and no debug persistent notifications on start."""
    caplog.set_level(logging.DEBUG)
    notifications: list[dict] = []

    async def _notify(call):
        notifications.append(dict(call.data))

    hass.services.async_register("persistent_notification", "create", _notify)
    FakeEsphome(hass, available=False)
    await _setup(hass, _voix_entry())

    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors == [], [r.getMessage() for r in errors]
    assert notifications == []


async def test_duplicate_device_records_are_merged(hass: Any, caplog) -> None:
    """`<name>` and `<slug>` records for one device used to collide."""
    from homeassistant.helpers import entity_registry as er

    caplog.set_level(logging.DEBUG)
    FakeEsphome(hass, available=True)
    entry = _voix_entry({
        DEVICE: {"friendly_name": "Office"},
        SLUG: {"friendly_name": SLUG, "voix_wake_word": "hey_jarvis"},
    })
    entry.add_to_hass(hass)
    reg = er.async_get(hass)
    dup_sensor = reg.async_get_or_create(
        "sensor", DOMAIN, f"{entry.entry_id}-{SLUG}-dictation-transcript",
        config_entry=entry, suggested_object_id=f"voix_dictation_transcript_{SLUG}_2",
    ).entity_id

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    devices = entry.options["discovered_devices"]
    assert list(devices) == [DEVICE]
    assert devices[DEVICE]["friendly_name"] == "Office"
    assert devices[DEVICE]["voix_wake_word"] == "hey_jarvis"
    assert reg.async_get(dup_sensor) is None
    assert "already exists" not in caplog.text
    assert "does not generate unique IDs" not in caplog.text
    # The slug-keyed select exists exactly once.
    selects = [
        e for e in er.async_entries_for_config_entry(reg, entry.entry_id)
        if e.unique_id == f"{entry.entry_id}-{SLUG}-voix-mode"
    ]
    assert len(selects) == 1


async def test_service_registered_with_slug_maps_to_known_device(hass: Any) -> None:
    """A late `service_registered` must not create a second device record."""
    fake = FakeEsphome(hass, available=True)
    entry = _voix_entry()
    await _setup(hass, entry)

    hass.bus.async_fire(
        "service_registered", {"domain": "esphome", "service": SET_SERVER_SVC}
    )
    await hass.async_block_till_done()
    assert list(entry.options["discovered_devices"]) == [DEVICE]
    assert fake.service_calls == []


async def test_orphaned_text_entities_removed(hass: Any) -> None:
    from homeassistant.helpers import entity_registry as er

    entry = _voix_entry({})
    entry.add_to_hass(hass)
    reg = er.async_get(hass)
    orphans = [
        reg.async_get_or_create(
            "text", DOMAIN, uid, config_entry=entry, suggested_object_id=obj
        ).entity_id
        for uid, obj in (
            (f"{entry.entry_id}-dictation", "voix_dictation"),
            (f"{entry.entry_id}-dictation-text", "voix_dictation_text"),
            (f"{entry.entry_id}-{SLUG}-dictation", f"voix_dictation_{SLUG}"),
        )
    ]
    # An orphan whose config entry is long gone.
    orphans.append(
        reg.async_get_or_create(
            "text", DOMAIN, "old-entry-prompt-addendum",
            suggested_object_id="voix_prompt_addendum",
        ).entity_id
    )

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    for entity_id in orphans:
        assert reg.async_get(entity_id) is None, entity_id
    # The live text entity survives.
    live = reg.async_get_entity_id("text", DOMAIN, f"{entry.entry_id}-voix-realtime-model")
    assert live is not None
    assert hass.states.get(live) is not None
