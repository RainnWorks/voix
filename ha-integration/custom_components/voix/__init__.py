"""voix HA integration — connector only.

The integration is the bridge between Home Assistant and the voix
backend daemon. It does NOT carry audio: the daemon owns that path
end-to-end via its own WebSocket endpoint. Pucks talk directly to
the daemon; HA's only audio-path job is telling them where to find
it (the adoption push under `_register_voix_adoption`).

What this integration does:
  • Discover voix-capable ESPHome devices (those exposing
    `voix_set_server` / `voix_set_state` api.actions)
  • Push the daemon's URL + a shared auth token to each device
  • Expose per-device entities (mode select, LED ring, sensors,
    buttons, wake-word selects)
  • Register `voix.set_mode` / `voix.cycle_mode` / `voix.update_mode`
    / `voix.create_mode` / `voix.delete_mode` services so HA
    automations and the daemon's ha_sync layer can mutate state
  • Mirror the daemon's mode catalog into entry.options so the
    light entities can render colour and the select entities can
    enumerate choices without a round-trip
"""
from __future__ import annotations

import asyncio
import logging

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from .const import (
    CONF_MODES,
    DEFAULT_ASSIST_WAKE_WORD,
    DEFAULT_VOIX_WAKE_WORD,
    DOMAIN,
    EVENT_MODE_CHANGED,
    MODE_TYPE_REALTIME,
    SERVICE_CREATE_MODE,
    SERVICE_CREATE_VOICE,
    SERVICE_CYCLE_MODE,
    SERVICE_CYCLE_VOICE,
    SERVICE_DELETE_MODE,
    SERVICE_DELETE_VOICE,
    SERVICE_GET_TRANSCRIPT,
    SERVICE_LIST_MODES,
    SERVICE_LIST_VOICES,
    SERVICE_SET_MODE,
    SERVICE_SET_VOICE,
    SERVICE_UPDATE_MODE,
    SERVICE_UPDATE_VOICE,
    TRANSCRIPTS_DIRNAME,
)
from .modes import slugify_mode_id
from .modes import ensure_builtin_modes, get_mode

# Signal dispatched when a new device is discovered via WS hello.
# Per-device entity platforms subscribe and call async_add_entities.
SIGNAL_DEVICE_DISCOVERED = f"{DOMAIN}_device_discovered"
# Signal dispatched when a Voice PE that was offline during a push comes
# back online. Args: (entry_id, device_id).
SIGNAL_DEVICE_ONLINE = f"{DOMAIN}_device_online"
CONF_DISCOVERED_DEVICES = "discovered_devices"

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.LIGHT,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.TEXT,
]

# Dispatcher signal fired by ws_view when a per-device session opens or
# closes. Per-device binary_sensor + button entities subscribe.
SIGNAL_SESSION_STATE_CHANGED = f"{DOMAIN}_session_state_changed"


# ─── M02c: entity_id migration ─────────────────────────────────────────────
@callback
def _migrate_voice_entity_ids(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Rename any `voix_mode_*` / `voix_default_mode` entity_ids under this
    config entry to the canonical `voix_voice_*` / `voix_default_voice`.
    Idempotent: a second run after rename finishes is a no-op.

    unique_ids are NOT touched — HA uses them to track entity identity
    across renames, so changing them would orphan every installed
    light/select. Renaming the entity_id is the user-visible part
    (Devices & Entities, automations) and that's what this does.
    """
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    renamed = 0
    for reg_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
        eid = reg_entry.entity_id
        new_eid: str | None = None
        if "voix_mode_" in eid:
            new_eid = eid.replace("voix_mode_", "voix_voice_", 1)
        elif eid.endswith("voix_default_mode"):
            new_eid = eid.replace("voix_default_mode", "voix_default_voice")
        if not new_eid or new_eid == eid:
            continue
        # Avoid clobber if the target somehow already exists (e.g. a half-
        # finished migration on a previous version). Leaving both around
        # is safer than failing the entire migration.
        if registry.async_get(new_eid):
            _LOGGER.debug(
                "voix entity_id migration: skipping %s → %s (target already exists)",
                eid, new_eid,
            )
            continue
        try:
            registry.async_update_entity(eid, new_entity_id=new_eid)
            _LOGGER.warning("voix entity_id migrated: %s → %s", eid, new_eid)
            renamed += 1
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("voix entity_id migration failed for %s: %s", eid, err)
    if renamed:
        _LOGGER.warning(
            "voix: migrated %d entity_id(s) from voix_mode_* to voix_voice_*. "
            "Any HA automations or scripts that reference the old names need "
            "to be updated manually.",
            renamed,
        )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up voix from a config entry."""
    # Migrate older entries that pre-date WS token auth: generate a token on
    # first load with the new code, surface it loudly in the log so the
    # user can copy it into their device secrets.
    from .const import CONF_WS_TOKEN as _CONF_WS_TOKEN
    if not entry.data.get(_CONF_WS_TOKEN):
        import secrets as _secrets
        new_data = dict(entry.data)
        new_data[_CONF_WS_TOKEN] = _secrets.token_urlsafe(24)
        hass.config_entries.async_update_entry(entry, data=new_data)
        # Never log the token itself. The user sets the same value in the
        # voix-backend add-on's `ws_token` option (or sets the add-on's
        # value here via voix Options → Defaults).
        _LOGGER.warning(
            "voix: generated a new WS token for this install. Set the same "
            "token in the voix-backend add-on (Configuration → ws_token) or "
            "paste the add-on's token into voix Options → Defaults."
        )

    # Keep secrets out of entity states / recorder / config entry. Runs
    # before platforms so the legacy secret entities never get re-created.
    from .secrets_hygiene import async_scrub_exposed_secrets
    await async_scrub_exposed_secrets(hass, entry)

    # Migration: drop the legacy `default-assist` builtin if it's still in
    # the catalog. The split model uses "Okay Nabu" for stock HA Assist
    # directly, so there's no need for an assist mode in the voix catalog.
    # Users who customized it can re-add a custom assist-typed mode.
    from .const import CONF_MODES as _CONF_MODES
    legacy_modes = (entry.options or {}).get(_CONF_MODES) or {}
    if "default-assist" in legacy_modes:
        cleaned = {k: v for k, v in legacy_modes.items() if k != "default-assist"}
        new_opts = {**(entry.options or {}), _CONF_MODES: cleaned}
        # If the entry was defaulted to assist, switch to realtime.
        if new_opts.get("default_mode") == "default-assist":
            new_opts["default_mode"] = "default-realtime"
        hass.config_entries.async_update_entry(entry, options=new_opts)
        _LOGGER.info(
            "voix: migrated entry — removed legacy default-assist mode "
            "(use Okay Nabu for Assist behaviour)"
        )

    # First-time bootstrap: seed the builtin modes (Dictation / Realtime)
    # into entry options if they're not already there.
    bootstrapped = ensure_builtin_modes(entry.options or {})
    if bootstrapped != (entry.options or {}):
        hass.config_entries.async_update_entry(entry, options=bootstrapped)

    hass.data.setdefault(DOMAIN, {})

    # M02c: one-shot entity_id migration. Renames any existing
    # `*.voix_mode_*` / `select.voix_default_mode` registered against
    # this config entry to the canonical `voix_voice_*` form. Runs
    # BEFORE platforms set up so new entity instances pick up the new
    # entity_id from the registry. Idempotent — a second run is a
    # no-op once everything is renamed.
    _migrate_voice_entity_ids(hass, entry)

    # 0.2.2: one record per device (fixes the unique_id collisions), and
    # drop registry entries for entities voix no longer creates.
    _dedupe_discovered_devices(hass, entry)
    from .secrets_hygiene import async_remove_orphaned_entities
    async_remove_orphaned_entities(hass, entry)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Register voix.cycle_mode + voix.set_mode services (called by the device's
    # center button and the LED idle-color pusher).
    await _register_services(hass)

    # Push LED color whenever the mode changes. Also do an initial push so the
    # ring shows the restored mode immediately on startup.
    _register_led_pusher(hass, entry)

    # The centre button no longer cycles voix modes: on voix firmware it
    # starts / interrupts a realtime session on the puck itself, and
    # modes are shelved (docs/scope-cut-2026-12.md).
    # `_register_button_handler` is kept below, unregistered, with the
    # rest of the shelved mode code.

    # Set up the auto-discovery callback that the WS view uses on first
    # hello from any device. Devices persist across HA restarts via
    # entry.options['discovered_devices'].
    _register_device_discovery(hass, entry)

    # Push wake-word slot config to every discovered Voice PE when it
    # comes online (and on every voix-wake-word change at the gateway).
    _register_wake_word_pusher(hass, entry)

    # Adopt: push voix config (WS URL + token + current state) to every
    # ESPHome device that exposes the voix actions. Runs on setup AND
    # on each new device that comes online. HA's standard ESPHome
    # adoption flow is the only "adoption" the user goes through;
    # voix piggybacks on it via the device's API actions.
    _register_voix_adoption(hass, entry)

    _LOGGER.info("voix: ready (connector mode — daemon owns the audio path)")
    return True


async def _register_services(hass: HomeAssistant) -> None:
    """Idempotent: register voix.cycle_mode + voix.set_mode once per HA."""
    if hass.services.has_service(DOMAIN, SERVICE_CYCLE_MODE):
        return

    async def _cancel_active_session(device_id: str | None) -> None:
        """Force-close any in-flight voix WS for this device.

        Mode-change semantics: switching mode mid-session is the user's
        explicit "stop what you're doing" signal, so we kill any active
        bridge before flipping the select. Without this, button-cycle
        while a Realtime session was streaming would just leave it
        running until idle/timeout — frustrating.
        """
        if not device_id:
            return
        active = hass.data.get(DOMAIN, {}).get("active_ws") or {}
        ws = active.get(device_id)
        if ws is not None and not ws.closed:
            _LOGGER.info("voix: closing active session for %s before mode change", device_id)
            try:
                await ws.close()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("voix: ws.close() raised", exc_info=True)

    async def _cycle(call: ServiceCall) -> None:
        device_id = call.data.get("device_id")
        select = _resolve_select(hass, device_id)
        if select is None:
            _LOGGER.warning("voix.cycle_mode: no mode select entity for device=%s", device_id)
            return
        await _cancel_active_session(device_id or select.device_id)
        await select.async_select_option(select.cycle())

    async def _set(call: ServiceCall) -> None:
        device_id = call.data.get("device_id")
        mode = call.data["mode"]
        select = _resolve_select(hass, device_id)
        if select is None:
            _LOGGER.warning("voix.set_mode: no mode select entity for device=%s", device_id)
            return
        await _cancel_active_session(device_id or select.device_id)
        await select.async_select_option(mode)

    hass.services.async_register(
        DOMAIN,
        SERVICE_CYCLE_MODE,
        _cycle,
        schema=vol.Schema({vol.Optional("device_id"): str}),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_MODE,
        _set,
        schema=vol.Schema(
            # `mode` is a mode_id from entry.options["modes"], not one of the
            # fixed MODE_TYPES. Accept any string; the handler validates the
            # id against the current catalog and logs a warning if unknown.
            {vol.Required("mode"): str, vol.Optional("device_id"): str}
        ),
    )

    # ─── Mode CRUD (used by the Tauri app's mode editor) ────────────────
    # All three mutate entry.options[CONF_MODES] under the only voix entry.
    # Multi-entry installs aren't a real use case — if it ever becomes one,
    # take `entry_id` in the schema and route accordingly.

    def _entry():
        entries = hass.config_entries.async_entries(DOMAIN)
        return entries[0] if entries else None

    async def _create_mode(call: ServiceCall) -> None:
        entry = _entry()
        if entry is None:
            _LOGGER.warning("voix.create_mode: no entry")
            return
        modes = dict((entry.options or {}).get(CONF_MODES) or {})
        name = (call.data["name"] or "").strip() or "Untitled"
        # Generate a unique slug — if the user picks "Realtime" three times
        # we get realtime / realtime-2 / realtime-3 rather than collisions.
        base = slugify_mode_id(name) or "mode"
        mode_id = base
        n = 2
        while mode_id in modes:
            mode_id = f"{base}-{n}"
            n += 1
        modes[mode_id] = {
            "name": name,
            "type": call.data.get("type") or MODE_TYPE_REALTIME,
            "prompt": call.data.get("prompt") or "",
            "voice": call.data.get("voice") or "",
            "model": call.data.get("model") or "",
            "color": list(call.data.get("color") or [3, 169, 244]),
            "brightness": float(call.data.get("brightness") or 0.40),
            "effect": call.data.get("effect") or "None",
            "post_process_prompt": call.data.get("post_process_prompt") or "",
            "post_process_provider": call.data.get("post_process_provider") or "openai",
            "post_process_model": call.data.get("post_process_model") or "gpt-4o-mini",
            "routing_hint": call.data.get("routing_hint") or "",
        }
        new_opts = {**(entry.options or {}), CONF_MODES: modes}
        hass.config_entries.async_update_entry(entry, options=new_opts)
        _LOGGER.info("voix.create_mode: created %s (%s)", mode_id, name)

    async def _update_mode(call: ServiceCall) -> None:
        entry = _entry()
        if entry is None:
            _LOGGER.warning("voix.update_mode: no entry")
            return
        modes = dict((entry.options or {}).get(CONF_MODES) or {})
        mode_id = call.data["mode_id"]
        if mode_id not in modes:
            _LOGGER.warning("voix.update_mode: unknown mode %s", mode_id)
            return
        current = dict(modes[mode_id])
        # Keep this list in sync with mode_def fields (see modes.py +
        # config_flow._mode_form_schema). Missing fields from call.data
        # are left untouched on the existing mode — partial updates are
        # the norm from the desktop app.
        list_fields = {"color", "include_entities", "include_persons"}
        for k in (
            "name", "type", "prompt", "voice", "model",
            "stt_provider", "stt_model",
            "include_entities", "include_persons", "addendum",
            "color", "brightness", "effect",
            "post_process_prompt", "post_process_provider",
            "post_process_model", "routing_hint",
        ):
            if k in call.data and call.data[k] is not None:
                current[k] = (
                    list(call.data[k]) if k in list_fields else call.data[k]
                )
        modes[mode_id] = current
        new_opts = {**(entry.options or {}), CONF_MODES: modes}
        hass.config_entries.async_update_entry(entry, options=new_opts)
        _LOGGER.info("voix.update_mode: %s updated", mode_id)

    async def _delete_mode(call: ServiceCall) -> None:
        entry = _entry()
        if entry is None:
            return
        modes = dict((entry.options or {}).get(CONF_MODES) or {})
        mode_id = call.data["mode_id"]
        if mode_id not in modes:
            return
        if len(modes) <= 1:
            _LOGGER.warning("voix.delete_mode: refusing to delete the last mode")
            return
        del modes[mode_id]
        new_opts = {**(entry.options or {}), CONF_MODES: modes}
        # If the global default pointed at the deleted mode, fall back to
        # whatever remains first in catalog order.
        from .const import CONF_DEFAULT_MODE
        if new_opts.get(CONF_DEFAULT_MODE) == mode_id:
            new_opts[CONF_DEFAULT_MODE] = next(iter(modes))
        hass.config_entries.async_update_entry(entry, options=new_opts)
        _LOGGER.info("voix.delete_mode: removed %s", mode_id)

    _mode_field_schema = vol.Schema({
        vol.Optional("name"): str,
        vol.Optional("type"): str,
        vol.Optional("prompt"): str,
        vol.Optional("voice"): str,
        vol.Optional("model"): str,
        vol.Optional("stt_provider"): str,
        vol.Optional("stt_model"): str,
        vol.Optional("include_entities"): [str],
        vol.Optional("include_persons"): [str],
        vol.Optional("addendum"): str,
        vol.Optional("color"): [int],
        vol.Optional("brightness"): vol.Coerce(float),
        vol.Optional("effect"): str,
        vol.Optional("post_process_prompt"): str,
        vol.Optional("post_process_provider"): str,
        vol.Optional("post_process_model"): str,
        vol.Optional("routing_hint"): str,
    }, extra=vol.ALLOW_EXTRA)

    hass.services.async_register(
        DOMAIN, SERVICE_CREATE_MODE, _create_mode,
        schema=_mode_field_schema.extend({vol.Required("name"): str}),
    )
    hass.services.async_register(
        DOMAIN, SERVICE_UPDATE_MODE, _update_mode,
        schema=_mode_field_schema.extend({vol.Required("mode_id"): str}),
    )
    hass.services.async_register(
        DOMAIN, SERVICE_DELETE_MODE, _delete_mode,
        schema=vol.Schema({vol.Required("mode_id"): str}),
    )

    # voix.get_transcript — fetch the contents of a transcript file as
    # response data. The filepath comes from a transcript sensor's state.
    # Path is validated to live under <config>/voix/transcripts/ so this
    # service can never be coaxed into reading arbitrary HA files.
    async def _get_transcript(call: ServiceCall) -> ServiceResponse:
        from pathlib import Path

        requested = str(call.data["filepath"])
        base = Path(hass.config.path(TRANSCRIPTS_DIRNAME)).resolve()
        try:
            resolved = Path(requested).resolve()
        except OSError as e:
            raise ServiceValidationError(f"invalid path: {e}") from e
        # Reject anything outside the transcripts dir.
        try:
            resolved.relative_to(base)
        except ValueError:
            raise ServiceValidationError(
                f"filepath must be under {base}: {requested}"
            )

        def _read() -> tuple[str, int]:
            if not resolved.exists():
                raise FileNotFoundError(resolved)
            return resolved.read_text(encoding="utf-8"), resolved.stat().st_mtime_ns

        try:
            content, mtime_ns = await hass.async_add_executor_job(_read)
        except FileNotFoundError as e:
            raise HomeAssistantError(f"transcript file not found: {resolved}") from e

        return {
            "filepath": str(resolved),
            "content": content,
            "char_count": len(content),
            "modified_ns": mtime_ns,
        }

    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_TRANSCRIPT,
        _get_transcript,
        schema=vol.Schema({vol.Required("filepath"): str}),
        supports_response=SupportsResponse.ONLY,
    )

    # voix.list_modes — full mode catalog with all fields. The desktop app
    # uses this to populate the mode editor (prompt/voice/model/color/etc).
    # The light entities only expose color/brightness/effect, which is
    # enough for HA's native UI but not for our editor.
    async def _list_modes(_call: ServiceCall) -> ServiceResponse:
        entry = _entry()
        if entry is None:
            return {"modes": []}
        modes = dict((entry.options or {}).get(CONF_MODES) or {})
        # Inflate each entry with its id so the response is array-friendly.
        rows = [
            {"mode_id": mid, **(mdef or {})} for mid, mdef in modes.items()
        ]
        return {"modes": rows}

    hass.services.async_register(
        DOMAIN,
        SERVICE_LIST_MODES,
        _list_modes,
        schema=vol.Schema({}),
        supports_response=SupportsResponse.ONLY,
    )

    # ─── M02b: voice-vocabulary aliases ────────────────────────────────
    #
    # Same handlers, registered under the canonical "voice" names so
    # the HA UI + automations + the Mac app can use the new vocabulary.
    # The old "mode_*" service names above stay registered for one
    # release as deprecated aliases — drop them once the Tauri app
    # ships the new names and no live automations reference the old.
    #
    # Field naming on the new services: `voice_id` is canonical (the
    # daemon + UI speak it). The `update_voice` + `delete_voice`
    # services accept either `voice_id` (canonical) or `mode_id`
    # (legacy) so the handler doesn't need a second copy.

    # Lightweight stand-in for ServiceCall; the handlers only read
    # call.data, so a duck-typed wrapper with the renamed fields is
    # enough — and it spares us from constructing a real ServiceCall
    # (its constructor signature has drifted across HA versions).
    class _RemappedCall:
        def __init__(self, data: dict) -> None:
            self.data = data

    async def _update_voice(call: ServiceCall) -> None:
        # Translate canonical voice_id back to mode_id internally —
        # entry.options still uses the "modes" key (CONF_MODES) per
        # the M02b scope decision.
        voice_id = call.data.get("voice_id") or call.data.get("mode_id")
        if not voice_id:
            _LOGGER.warning("voix.update_voice: missing voice_id")
            return
        await _update_mode(_RemappedCall({**call.data, "mode_id": voice_id}))

    async def _delete_voice(call: ServiceCall) -> None:
        voice_id = call.data.get("voice_id") or call.data.get("mode_id")
        if not voice_id:
            return
        await _delete_mode(_RemappedCall({**call.data, "mode_id": voice_id}))

    async def _set_voice(call: ServiceCall) -> None:
        # `voice` is the canonical field; accept legacy `mode` too.
        voice = call.data.get("voice") or call.data.get("mode")
        if not voice:
            _LOGGER.warning("voix.set_voice: missing voice")
            return
        await _set(_RemappedCall({**call.data, "mode": voice}))

    async def _list_voices(_call: ServiceCall) -> ServiceResponse:
        entry = _entry()
        if entry is None:
            return {"voices": []}
        modes = dict((entry.options or {}).get(CONF_MODES) or {})
        # Same shape as list_modes but the row id key is "voice_id"
        # and the wrapper key is "voices". Tauri can switch keys
        # without re-deriving fields.
        rows = [
            {"voice_id": mid, **(mdef or {})} for mid, mdef in modes.items()
        ]
        return {"voices": rows}

    # voice schemas mirror the mode ones but key on voice_id and
    # accept both old + new field names (the handlers translate).
    _voice_field_schema = _mode_field_schema

    hass.services.async_register(
        DOMAIN, SERVICE_CYCLE_VOICE, _cycle,
        schema=vol.Schema({vol.Optional("device_id"): str}),
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SET_VOICE, _set_voice,
        schema=vol.Schema({
            vol.Required("voice"): str,
            vol.Optional("device_id"): str,
        }),
    )
    hass.services.async_register(
        DOMAIN, SERVICE_CREATE_VOICE, _create_mode,
        schema=_mode_field_schema.extend({vol.Required("name"): str}),
    )
    hass.services.async_register(
        DOMAIN, SERVICE_UPDATE_VOICE, _update_voice,
        schema=_voice_field_schema.extend({vol.Required("voice_id"): str}),
    )
    hass.services.async_register(
        DOMAIN, SERVICE_DELETE_VOICE, _delete_voice,
        schema=vol.Schema({vol.Required("voice_id"): str}),
    )
    hass.services.async_register(
        DOMAIN, SERVICE_LIST_VOICES, _list_voices,
        schema=vol.Schema({}),
        supports_response=SupportsResponse.ONLY,
    )


def _resolve_select(hass: HomeAssistant, device_id: str | None):
    """Resolve the mode select for a device.

    - If `device_id` is specified and matches a known device, return its select.
    - If `device_id` is specified but unknown, return None (no silent fallback —
      callers asked for a specific device).
    - If `device_id` is omitted and there's exactly one device, return that one.
    - Otherwise return None and log a warning.
    """
    selects = hass.data.get(DOMAIN, {}).get("mode_select", {})
    if not selects:
        return None
    if device_id:
        return selects.get(device_id)
    if len(selects) == 1:
        return next(iter(selects.values()))
    _LOGGER.warning(
        "voix services called without device_id but multiple devices present (%d)",
        len(selects),
    )
    return None


def _register_led_pusher(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Push the mode's color to the right device's outer LED ring on mode change.

    Per-device: each event carries device_id; we derive that device's
    `light.<device>_led_ring` entity_id and call light.turn_on on it.
    Animation params come from the active mode definition in
    entry.options[CONF_MODES][mode_id], so users can edit color/brightness/
    effect per mode in the options flow.
    """

    @callback
    def _on_mode_change(event):
        data = event.data or {}
        if data.get("entry_id") != entry.entry_id:
            return
        mode_id = data.get("to")
        device_id = data.get("device_id")
        if not mode_id or not device_id:
            return
        # Always re-resolve the entry — the original closure-captured
        # `entry` goes stale after async_update_entry replaces it, which
        # gave us silently-old mode_defs (and the "off by one" colour).
        current = hass.config_entries.async_get_entry(entry.entry_id)
        if current is None:
            return
        mode_def = get_mode(current, mode_id)
        params = {
            "color": mode_def.get("color", [255, 255, 255]),
            "brightness": mode_def.get("brightness", 0.4),
            "effect": mode_def.get("effect", "None"),
        }
        led_entity = _led_entity_for(device_id)
        hass.async_create_task(
            _push_led_then_refresh(hass, led_entity, params, device_id)
        )

    entry.async_on_unload(
        hass.bus.async_listen(EVENT_MODE_CHANGED, _on_mode_change)
    )

    # Also push LEDs when a mode's color/brightness/effect changes
    # without the active mode_id changing — e.g. the user picks a new
    # swatch for the currently-selected mode in the Mac app. The
    # voix.update_mode service writes to entry.options which fires a
    # config entry update; re-render every currently-active device's
    # outer ring with its current mode's params.
    async def _on_options_update(_hass: HomeAssistant, updated_entry: ConfigEntry):
        if updated_entry.entry_id != entry.entry_id:
            return
        modes = (updated_entry.options or {}).get(CONF_MODES) or {}
        # For every device that has a discovered mode, check if its
        # active mode_def's color/brightness/effect changed and push.
        # The light entities in HA also re-render on their own via the
        # config entry update listener in light.py — we just additionally
        # push to the device's outer ring light so the puck reflects it.
        selects = hass.data.get(DOMAIN, {}).get("mode_select", {})
        for device_id, sel in selects.items():
            mode_id = getattr(sel, "_attr_current_option", None)
            if not mode_id or mode_id not in modes:
                continue
            mode_def = modes[mode_id]
            params = {
                "color": mode_def.get("color", [255, 255, 255]),
                "brightness": mode_def.get("brightness", 0.4),
                "effect": mode_def.get("effect", "None"),
            }
            led_entity = _led_entity_for(device_id)
            hass.async_create_task(
                _push_led_then_refresh(hass, led_entity, params, device_id)
            )

    entry.async_on_unload(entry.add_update_listener(_on_options_update))


def _led_entity_for(device_id: str) -> str:
    """Derive the upstream Voice PE outer-ring light entity_id from device_id."""
    from .util import device_slug
    return f"light.{device_slug(device_id)}_led_ring"


def _register_device_discovery(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Register the discovery callback used by the adoption push.

    Called from `_on_service_registered` (when ESPHome exposes a
    voix-capable device's `voix_set_server` action) and from the
    initial push that scans existing services on integration setup.
    Persists the device in entry.options and fires
    SIGNAL_DEVICE_DISCOVERED so the per-device entity platforms (select,
    text) can call async_add_entities. Devices survive HA restarts
    because the platforms read the persisted list on
    async_setup_entry.
    """
    from homeassistant.helpers.dispatcher import async_dispatcher_send

    def register_device(device_id: str, friendly_name: str) -> None:
        if not device_id:
            return
        # Re-resolve the entry on every call. The closure captures `entry`
        # at setup time, but the actual ConfigEntry instance in
        # hass.config_entries may have been replaced (e.g. by an
        # async_update_entry from elsewhere) — calling async_update_entry
        # with a stale reference raises UnknownEntry.
        current = hass.config_entries.async_get_entry(entry.entry_id)
        if current is None:
            _LOGGER.debug(
                "voix: register_device(%s) skipped — entry %s gone",
                device_id, entry.entry_id,
            )
            return
        known: dict = dict(current.options.get(CONF_DISCOVERED_DEVICES, {}))
        # One device, one record: the ESPHome name and its service-name
        # slug (`home-assistant-voice-095e4e` vs `home_assistant_voice_095e4e`)
        # are the same device. Two records made every slug-keyed entity
        # collide on its unique_id.
        if device_id in known or any(
            device_slug(d) == device_slug(device_id) for d in known
        ):
            return
        known[device_id] = {"friendly_name": friendly_name}
        hass.config_entries.async_update_entry(
            current, options={**current.options, CONF_DISCOVERED_DEVICES: known}
        )
        _LOGGER.info("voix: discovered new device %s (%s)", device_id, friendly_name)
        async_dispatcher_send(
            hass, SIGNAL_DEVICE_DISCOVERED, entry.entry_id, device_id, friendly_name
        )

    hass.data.setdefault(DOMAIN, {})["register_device"] = register_device


def _register_wake_word_pusher(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Apply each device's configured wake-word slots to upstream.

    Per-device: each Voice PE has its own voix wake word + assist wake
    word stored under entry.options['discovered_devices'][device_id].
    On discovery (or HA restart) we push the device's saved values to
    its upstream wake_word / wake_word_2 selects.

    Upstream entities aren't always available immediately on first
    discovery — wait a few seconds before pushing.
    """
    import asyncio as _asyncio
    from homeassistant.helpers.dispatcher import async_dispatcher_connect
    from .select import _push_wake_word_to_device

    async def _push_for(device_id: str) -> None:
        await _asyncio.sleep(3.0)
        current = hass.config_entries.async_get_entry(entry.entry_id) or entry
        per_dev = (current.options.get(CONF_DISCOVERED_DEVICES) or {}).get(device_id) or {}
        voix_ww = per_dev.get("voix_wake_word") or DEFAULT_VOIX_WAKE_WORD
        assist_ww = per_dev.get("assist_wake_word") or DEFAULT_ASSIST_WAKE_WORD
        await _push_wake_word_to_device(hass, device_id, "wake_word", assist_ww)
        await _push_wake_word_to_device(hass, device_id, "wake_word_2", voix_ww)
        # Slot 2 (voix wake word) → "preferred". The voix WS bridge cancels
        # upstream voice_assistant on wake-word detection, so this pipeline
        # never actually runs; we just need it set to something benign that
        # isn't one of the legacy voix-* pipelines.
        # Slot 1 (Assist wake word) is user-owned — DO NOT touch it. If we
        # pushed "preferred" here too and HA's preferred pipeline lacked an
        # STT engine (it's a valid HA config), Okay Nabu would red-flash.
        from .select import _push_pipeline_to_device
        await _push_pipeline_to_device(hass, device_id, "assistant_2", "preferred")

    @callback
    def _on_discovered(
        entry_id: str, device_id: str, friendly_name: str | None = None
    ):
        if entry_id != entry.entry_id:
            return
        hass.async_create_task(_push_for(device_id))

    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_DEVICE_DISCOVERED, _on_discovered)
    )
    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_DEVICE_ONLINE, _on_discovered)
    )

    # Push to already-discovered devices on this setup pass too.
    for device_id in (entry.options.get(CONF_DISCOVERED_DEVICES) or {}):
        hass.async_create_task(_push_for(device_id))


def _register_button_handler(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Shelved (not registered): cycle voix mode on center-button single-press.

    Upstream exposes the button as a HA event entity per device. We subscribe
    one tracker per discovered device — re-subscribing whenever a new device
    arrives so newly-discovered Voice PEs are wired automatically.
    """
    from homeassistant.helpers.dispatcher import async_dispatcher_connect
    from homeassistant.helpers.event import async_track_state_change_event

    unsub_per_device: dict[str, callable] = {}

    def _subscribe(device_id: str) -> None:
        if device_id in unsub_per_device:
            return
        button_entity = _button_entity_for(device_id)

        @callback
        def _on_state(event):
            new_state = event.data.get("new_state")
            if new_state is None:
                return
            event_type = (new_state.attributes or {}).get("event_type")
            if event_type != "single_press":
                return
            _LOGGER.debug(
                "voix: %s center button single-press → cycle_mode + cancel VA",
                device_id,
            )
            # Cycle the mode select.
            hass.async_create_task(
                hass.services.async_call(
                    DOMAIN, SERVICE_CYCLE_MODE, {"device_id": device_id}, blocking=False
                )
            )
            # Cancel the voice_assistant session that upstream's button
            # binding kicked off on the firmware side. The chime audio
            # already started, but the listen + pipeline won't run.
            from .util import device_slug
            slug = device_slug(device_id)
            hass.async_create_task(
                hass.services.async_call(
                    "esphome", f"{slug}_voix_va_stop", {}, blocking=False
                )
            )

        unsub_per_device[device_id] = async_track_state_change_event(
            hass, [button_entity], _on_state
        )

    # Subscribe for already-discovered devices.
    for device_id in entry.options.get(CONF_DISCOVERED_DEVICES, {}):
        _subscribe(device_id)

    # And for new ones.
    @callback
    def _on_discovered(entry_id: str, device_id: str, friendly_name: str | None):
        if entry_id != entry.entry_id:
            return
        _subscribe(device_id)

    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_DEVICE_DISCOVERED, _on_discovered)
    )

    def _unsub_all() -> None:
        for unsub in unsub_per_device.values():
            unsub()
        unsub_per_device.clear()

    entry.async_on_unload(_unsub_all)


def _button_entity_for(device_id: str) -> str:
    """Derive the upstream button-press event entity_id from device_id."""
    from .util import device_slug
    return f"event.{device_slug(device_id)}_button_press"


# ─── voix adoption (push WS URL/token/state via ESPHome API actions) ─────────

from .const import CONF_WS_TOKEN
from .util import device_slug


def _register_voix_adoption(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Push voix config to ESPHome devices that have the voix actions.

    HA's standard ESPHome adoption flow is the user-facing adoption
    (mDNS discovery → click "Adopt"). Once a device is adopted, the
    ESPHome integration exposes its API actions (`voix_set_server`,
    `voix_set_state`). We push the daemon WS URL + shared token with
    `voix_set_server`, and the wake word with `voix_set_state`.

    Both go through the device's ESPHome API client (`esphome_push`),
    never through `hass.services.async_call`: a service call fires a
    `call_service` event (stored by the recorder) and, when the device is
    offline, an ERROR log line, and both would carry the token.

    If the device is offline the push is parked and retried when it
    comes back: when one of its ESPHome entities becomes available, or
    when its ESPHome config entry (re)loads.

    Triggers:
      1. On setup, push to every known voix-capable device.
      2. On `service_registered` for `esphome.<dev>_voix_set_server`
         (ESPHome set the device up after voix loaded).
      3. On device discovery, mode change and wake-word change.
      4. On WS token change (voix Options → Defaults).
      5. On a parked device coming back online.
    """
    from homeassistant.config_entries import (
        SIGNAL_CONFIG_ENTRY_CHANGED,
        ConfigEntryChange,
        ConfigEntryState,
    )
    from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers.dispatcher import (
        async_dispatcher_connect,
        async_dispatcher_send,
    )

    from .esphome_push import PushResult, async_execute_esphome_action, find_esphome_action

    # device_id → ESPHome config entry id (None if not resolvable yet).
    pending: dict[str, str | None] = {}

    def _esphome_svc(device_id: str, action: str) -> str:
        # ESPHome registers actions as `esphome.<name>_<action>` with the
        # device name's hyphens replaced by underscores.
        return f"{device_slug(device_id)}_{action}"

    def _voix_capable(device_id: str) -> bool:
        svc = _esphome_svc(device_id, "voix_set_server")
        return hass.services.has_service("esphome", svc) or (
            find_esphome_action(hass, svc) is not None
        )

    def _park(device_id: str) -> None:
        found = find_esphome_action(hass, _esphome_svc(device_id, "voix_set_server"))
        if device_id not in pending:
            _LOGGER.warning(
                "voix adoption: %s is offline; will push its config when it "
                "reconnects",
                device_id,
            )
        pending[device_id] = found.entry_id if found else None

    def _ws_url() -> str | None:
        from urllib.parse import urlparse

        from .const import CONF_DAEMON_URL

        current = hass.config_entries.async_get_entry(entry.entry_id) or entry
        daemon_url = (
            current.options.get(CONF_DAEMON_URL)
            or current.data.get(CONF_DAEMON_URL)
            or ""
        ).strip()
        if not daemon_url:
            return None
        # Accept ws://, wss://, http://, https://; normalise to ws/wss and
        # append /ws to a bare host.
        parsed = urlparse(daemon_url)
        scheme = parsed.scheme.lower()
        if scheme in ("http", "ws"):
            scheme = "ws"
        elif scheme in ("https", "wss"):
            scheme = "wss"
        else:
            _LOGGER.warning(
                "voix adoption: unsupported daemon URL scheme %r; not pushing",
                parsed.scheme,
            )
            return None
        netloc = parsed.netloc or parsed.path  # bare host falls through to path
        path = parsed.path if parsed.netloc else ""
        if not path or path == "/":
            path = "/ws"
        return f"{scheme}://{netloc}{path}"

    async def _push_server(device_id: str) -> None:
        if not _voix_capable(device_id):
            _LOGGER.debug(
                "voix adoption: %s lacks the voix_set_server action; skipping",
                device_id,
            )
            return
        ws_url = _ws_url()
        if ws_url is None:
            _LOGGER.warning(
                "voix adoption: no daemon URL configured, so %s was not told "
                "where to connect. Set it in voix Options → Defaults.",
                device_id,
            )
            return
        current = hass.config_entries.async_get_entry(entry.entry_id) or entry
        token = current.data.get(CONF_WS_TOKEN) or ""
        if not token:
            _LOGGER.warning(
                "voix adoption: no WS token in the voix entry; not pushing to %s",
                device_id,
            )
            return
        result = await async_execute_esphome_action(
            hass,
            _esphome_svc(device_id, "voix_set_server"),
            {"url": ws_url, "token": token},
            secrets=(token,),
        )
        if result is PushResult.SENT:
            pending.pop(device_id, None)
            _LOGGER.warning("voix adoption: pushed server config to %s", device_id)
        elif result is PushResult.OFFLINE:
            _park(device_id)
        else:
            # The HA service exists but the ESPHome API client can't be
            # found: ESPHome internals changed. Do NOT fall back to the
            # service call; it would put the token in the recorder.
            _LOGGER.warning(
                "voix adoption: can't reach the ESPHome API client for %s, so "
                "its server config was not pushed (voix never sends the token "
                "through a service call). Check for a voix update.",
                device_id,
            )

    async def _push_state(device_id: str) -> None:
        svc = _esphome_svc(device_id, "voix_set_state")
        if not (
            hass.services.has_service("esphome", svc)
            or find_esphome_action(hass, svc) is not None
        ):
            return
        mode_id = _current_mode_id(hass, device_id) or ""
        current = hass.config_entries.async_get_entry(entry.entry_id)
        if current is None:
            return
        mode_def = get_mode(current, mode_id) if mode_id else {}
        # Resolve the device's voix wake word from the select entity.
        st = hass.states.get(f"select.voix_wake_word_{device_slug(device_id)}")
        wake_word = st.state if st and st.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN) else ""
        payload = {
            "mode_type": mode_def.get("type", ""),
            "wake_word": wake_word,
            "mode_id": mode_id,
        }
        # The state payload carries no secret, but scrub the token from any
        # error text anyway.
        result = await async_execute_esphome_action(
            hass, svc, payload, secrets=(current.data.get(CONF_WS_TOKEN) or "",)
        )
        if result is PushResult.SENT:
            _LOGGER.debug("voix adoption: pushed state to %s (%s)", device_id, payload)
        elif result is PushResult.OFFLINE:
            _park(device_id)
        else:
            _LOGGER.debug(
                "voix adoption: no ESPHome API client for %s; state not pushed",
                device_id,
            )

    async def _push_all(device_id: str) -> None:
        await _push_server(device_id)
        await _push_state(device_id)

    @callback
    def _schedule_push(device_id: str) -> None:
        hass.async_create_task(_push_all(device_id))

    @callback
    def _retry_parked(esphome_entry_id: str | None) -> None:
        """Retry every parked device that belongs to `esphome_entry_id`."""
        for device_id, owner in list(pending.items()):
            if owner is None:
                found = find_esphome_action(
                    hass, _esphome_svc(device_id, "voix_set_server")
                )
                owner = found.entry_id if found else None
            if owner is None or owner != esphome_entry_id:
                continue
            pending.pop(device_id, None)
            _LOGGER.warning("voix adoption: %s is back online; pushing config", device_id)
            async_dispatcher_send(hass, SIGNAL_DEVICE_ONLINE, entry.entry_id, device_id)
            _schedule_push(device_id)

    @callback
    def _on_state_changed(event) -> None:
        data = event.data or {}
        # 1. A parked device's ESPHome entity became available again.
        if pending:
            new_state = data.get("new_state")
            if new_state is not None and new_state.state != STATE_UNAVAILABLE:
                old_state = data.get("old_state")
                if old_state is None or old_state.state == STATE_UNAVAILABLE:
                    reg_entry = er.async_get(hass).async_get(data.get("entity_id") or "")
                    if reg_entry is not None and reg_entry.platform == "esphome":
                        _retry_parked(reg_entry.config_entry_id)
        # 2. The voix wake-word select for a device changed: push the state.
        eid = data.get("entity_id") or ""
        prefix = "select.voix_wake_word_"
        if eid.startswith(prefix):
            device_id = _canonical_device_id(hass, entry, eid[len(prefix):])
            hass.async_create_task(_push_state(device_id))

    @callback
    def _on_config_entry_changed(change: ConfigEntryChange, changed: ConfigEntry) -> None:
        # The device's ESPHome entry (re)loaded, e.g. after a reflash.
        if changed.domain != "esphome" or change is not ConfigEntryChange.UPDATED:
            return
        if pending and changed.state is ConfigEntryState.LOADED:
            _retry_parked(changed.entry_id)

    @callback
    def _on_device_discovered(entry_id: str, device_id: str, friendly_name):
        if entry_id != entry.entry_id:
            return
        _schedule_push(device_id)

    @callback
    def _on_mode_changed(event):
        data = event.data or {}
        if data.get("entry_id") != entry.entry_id:
            return
        device_id = data.get("device_id")
        if device_id:
            _schedule_push(device_id)

    @callback
    def _on_service_registered(event):
        # ESPHome registers device actions as HA services when it sets the
        # device up, which can happen before or after voix loads.
        data = event.data or {}
        if data.get("domain") != "esphome":
            return
        svc = data.get("service") or ""
        if not svc.endswith("_voix_set_server"):
            return
        device_id = _canonical_device_id(hass, entry, svc[: -len("_voix_set_server")])
        register_device = hass.data.get(DOMAIN, {}).get("register_device")
        if register_device:
            register_device(device_id, device_id)
        _schedule_push(device_id)

    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_DEVICE_DISCOVERED, _on_device_discovered)
    )
    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, _on_config_entry_changed)
    )
    entry.async_on_unload(hass.bus.async_listen(EVENT_MODE_CHANGED, _on_mode_changed))
    entry.async_on_unload(hass.bus.async_listen("state_changed", _on_state_changed))
    entry.async_on_unload(
        hass.bus.async_listen("service_registered", _on_service_registered)
    )

    # Re-push to every known device when the WS token changes (set via
    # voix Options → Defaults after rotating the add-on's ws_token).
    pushed_token = {"value": entry.data.get(CONF_WS_TOKEN)}

    async def _on_entry_update(_hass: HomeAssistant, updated: ConfigEntry) -> None:
        if updated.entry_id != entry.entry_id:
            return
        token = updated.data.get(CONF_WS_TOKEN)
        if token == pushed_token["value"]:
            return
        pushed_token["value"] = token
        _LOGGER.warning("voix adoption: WS token changed; re-pushing to devices")
        for device_id in (updated.options or {}).get(CONF_DISCOVERED_DEVICES, {}) or {}:
            hass.async_create_task(_push_server(device_id))

    entry.async_on_unload(entry.add_update_listener(_on_entry_update))

    # One-shot push at setup: covers devices whose ESPHome entry loaded
    # before voix subscribed to `service_registered`.
    async def _initial_push() -> None:
        known = (entry.options or {}).get(CONF_DISCOVERED_DEVICES, {}) or {}
        targets: list[str] = [d for d in known if _voix_capable(d)]
        register_device = hass.data.get(DOMAIN, {}).get("register_device")
        for svc_name in list(hass.services.async_services().get("esphome", {})):
            if not svc_name.endswith("_voix_set_server"):
                continue
            device_id = _canonical_device_id(
                hass, entry, svc_name[: -len("_voix_set_server")]
            )
            if register_device:
                register_device(device_id, device_id)
            if device_id not in targets:
                targets.append(device_id)
        for device_id in targets:
            await _push_all(device_id)

    hass.async_create_task(_initial_push())


def _current_mode_id(hass: HomeAssistant, device_id: str) -> str | None:
    """Read the per-device select.voix_voice_<slug> state, returning the mode_id."""
    from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN

    st = hass.states.get(f"select.voix_voice_{device_slug(device_id)}")
    if st is None or st.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return None
    return st.state


def _canonical_device_id(hass: HomeAssistant, entry: ConfigEntry, name_or_slug: str) -> str:
    """Map an ESPHome service-name slug to the device_id voix knows it by.

    Service names only carry the slug (hyphens → underscores), which can't
    be reversed. Prefer a device already in `discovered_devices`, then the
    ESPHome device's real name, then the slug itself.
    """
    slug = device_slug(name_or_slug)
    current = hass.config_entries.async_get_entry(entry.entry_id) or entry
    for known in (current.options or {}).get(CONF_DISCOVERED_DEVICES, {}) or {}:
        if device_slug(known) == slug:
            return known
    from .esphome_push import find_esphome_action

    found = find_esphome_action(hass, f"{slug}_voix_set_server")
    if found is not None:
        return found.device_name
    return name_or_slug


@callback
def _dedupe_discovered_devices(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Merge `discovered_devices` records that name the same device.

    Before 0.2.2 a device could be recorded twice: under its ESPHome name
    (`home-assistant-voice-095e4e`) and under its service-name slug
    (`home_assistant_voice_095e4e`). Keep the ESPHome name, carry over any
    per-device settings only the duplicate had, and drop the registry
    entries that only the duplicate owned (the transcript sensors, the
    only entities keyed by device_id rather than slug).
    """
    from homeassistant.helpers import entity_registry as er

    known: dict = dict((entry.options or {}).get(CONF_DISCOVERED_DEVICES, {}) or {})
    by_slug: dict[str, list[str]] = {}
    for device_id in known:
        by_slug.setdefault(device_slug(device_id), []).append(device_id)
    dropped: list[str] = []
    for ids in by_slug.values():
        if len(ids) < 2:
            continue
        # The real ESPHome name has hyphens; its slug form doesn't.
        keep = next((d for d in ids if d != device_slug(d)), ids[0])
        merged = dict(known[keep] or {})
        for other in ids:
            if other == keep:
                continue
            for key, value in (known[other] or {}).items():
                merged.setdefault(key, value)
            del known[other]
            dropped.append(other)
        known[keep] = merged
    if not dropped:
        return
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_DISCOVERED_DEVICES: known}
    )
    registry = er.async_get(hass)
    for reg_entry in list(er.async_entries_for_config_entry(registry, entry.entry_id)):
        uid = reg_entry.unique_id or ""
        if any(
            uid.startswith(f"{entry.entry_id}-{d}-") and uid.endswith("-transcript")
            for d in dropped
        ):
            registry.async_remove(reg_entry.entity_id)
    _LOGGER.warning(
        "voix: merged duplicate device record(s) %s into their ESPHome names",
        ", ".join(dropped),
    )


async def _push_led(hass: HomeAssistant, led_entity: str, params: dict) -> None:
    """Issue light.turn_on with the per-mode color/brightness/effect."""
    if not led_entity:
        return
    r, g, b = params["color"]
    service_data = {
        "entity_id": led_entity,
        "rgb_color": [int(r), int(g), int(b)],
        "brightness_pct": int(params["brightness"] * 100),
    }
    effect = params.get("effect")
    if effect and effect.lower() != "none":
        service_data["effect"] = effect
    try:
        await hass.services.async_call(
            "light", "turn_on", service_data, blocking=False
        )
    except Exception:  # noqa: BLE001
        _LOGGER.exception("voix: failed to push mode color to %s", led_entity)


async def _push_led_then_refresh(
    hass: HomeAssistant, led_entity: str, params: dict, device_id: str
) -> None:
    """Push the new mode colour, then tell the device to re-render LEDs.

    The light.turn_on call updates the device's outer-ring light state.
    The `voix_refresh` ESPHome action then re-runs `control_leds` on the
    device, which reads the now-correct light state and updates the
    physical LEDs in one frame. Without the explicit refresh, the device
    keeps showing the previous mode's colour until the next press/event.
    """
    await _push_led(hass, led_entity, params)
    # ESPHome exposes api.actions as `esphome.<device_name>_<action_name>`.
    # device_id is the ESPHome `esphome.name`, so the service name is
    # constructed directly.
    service_name = f"{device_id}_voix_refresh"
    try:
        await hass.services.async_call(
            "esphome", service_name, {}, blocking=False
        )
    except Exception as e:  # noqa: BLE001
        # Most likely cause: firmware doesn't have the `voix_refresh`
        # action yet (older build). Log at debug — the colour push above
        # already happened; the device will just be one tick behind
        # until the next state change.
        _LOGGER.debug(
            "voix: refresh action call failed for %s (%s)", device_id, e
        )


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload the integration cleanly so HA's reload doesn't leave
    stale state in ``hass.data`` or duplicate-register the voix
    services on the next setup.

    The original implementation only unloaded platforms — the niggly-
    bits audit (A3) flagged that reloading the integration would
    leak the per-entry state stash and skip service deregistration
    (the registration path early-returns when ``has_service`` is true,
    so the second setup would silently reuse the first run's
    handlers). This routine mirrors what async_setup_entry built.
    """
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not ok:
        return False

    # Drop the per-entry slot under hass.data[DOMAIN]. Other entries
    # (multi-instance — unusual but supported) keep theirs.
    domain_data = hass.data.get(DOMAIN, {})
    domain_data.pop(entry.entry_id, None)

    # Unregister the voix.* services we registered idempotently in
    # async_setup_entry. If a second voix entry is loaded these services
    # belong to it too, so only unregister when this was the last entry.
    remaining = [e for e in hass.config_entries.async_entries(DOMAIN) if e.entry_id != entry.entry_id]
    if not remaining:
        for service in (
            SERVICE_CYCLE_MODE,
            SERVICE_SET_MODE,
            SERVICE_CREATE_MODE,
            SERVICE_UPDATE_MODE,
            SERVICE_DELETE_MODE,
            SERVICE_LIST_MODES,
            SERVICE_GET_TRANSCRIPT,
            SERVICE_CYCLE_VOICE,
            SERVICE_SET_VOICE,
            SERVICE_CREATE_VOICE,
            SERVICE_UPDATE_VOICE,
            SERVICE_DELETE_VOICE,
            SERVICE_LIST_VOICES,
        ):
            if hass.services.has_service(DOMAIN, service):
                hass.services.async_remove(DOMAIN, service)
        # Clear the whole domain bucket — the per-entry caches
        # (mode_select, mode_light, wake_word_selects, active_ws, etc.)
        # would otherwise survive a full reload as ghost references.
        hass.data.pop(DOMAIN, None)
    return True
