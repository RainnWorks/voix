"""Keep voix secrets out of everything Home Assistant exposes.

Background (fixed 2026-12): older voix versions put two secrets into HA
entity *state*:

  • `text.voix_openai_api_key` — the OpenAI API key (mode=password only
    hides it in the default card; the state machine, REST/WS API,
    history, recorder DB and backups all carried it in plain text).
  • `sensor.voix_ws_token` — the shared WS token pucks present to the
    voix-backend daemon.

Neither belongs in an entity. The OpenAI key is not even used by this
integration any more: the voix-backend add-on owns the OpenAI session
and reads its key from its own add-on options. The WS token is still
needed here (the adoption push hands it to each Voice PE), so it stays
in `entry.data` — and nowhere else.

`async_scrub_exposed_secrets` runs once per config entry on setup:

  1. Drops the OpenAI / OpenRouter keys from entry.data + entry.options.
  2. Removes the two legacy entities from the entity registry (which also
     clears their state from the state machine).
  3. Asks the recorder to purge their history.

It records completion in entry.data so the recorder purge runs once.
"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback

from .const import CONF_OPENAI_API_KEY, CONF_OPENROUTER_API_KEY

_LOGGER = logging.getLogger(__name__)

# Keys that must never live in the voix config entry. The daemon (add-on)
# is the only consumer of provider API keys.
LEGACY_SECRET_KEYS: tuple[str, ...] = (CONF_OPENAI_API_KEY, CONF_OPENROUTER_API_KEY)

# unique_id suffixes (after "<entry_id>-") of the entities that used to
# carry a secret as their state, with the entity_id they were created
# under. The entity_id is purged from the recorder even when the
# registry entry is already gone (user deleted it by hand).
LEGACY_SECRET_ENTITIES: dict[str, str] = {
    "voix-openai-key": "text.voix_openai_api_key",
    "voix-ws-token": "sensor.voix_ws_token",
}

# unique_id suffixes (after "<entry_id>-") of the text entities voix still
# creates. Every other voix `text` registry entry is an orphan left by an
# older version (dictation text, prompt addendum, OpenAI key, ...): it
# shows up as a permanently unavailable `text.voix_*` entity.
LIVE_TEXT_UNIQUE_ID_SUFFIXES: frozenset[str] = frozenset({"voix-realtime-model"})

# entry.data marker: set once the scrub (incl. recorder purge) has run.
CONF_SECRETS_SCRUBBED = "secrets_scrubbed_v1"


def strip_legacy_secret_keys(mapping: dict[str, Any] | Any) -> dict[str, Any]:
    """Return a copy of `mapping` without any LEGACY_SECRET_KEYS."""
    return {k: v for k, v in dict(mapping or {}).items() if k not in LEGACY_SECRET_KEYS}


async def async_scrub_exposed_secrets(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove legacy secret storage + entities for this entry. Idempotent."""
    from homeassistant.helpers import entity_registry as er

    # 1. Config entry: drop provider keys (every setup — cheap, and catches
    #    a key re-added by an old client calling async_update_entry).
    new_data = strip_legacy_secret_keys(entry.data)
    new_options = strip_legacy_secret_keys(entry.options)
    if new_data != dict(entry.data) or new_options != dict(entry.options):
        hass.config_entries.async_update_entry(entry, data=new_data, options=new_options)
        _LOGGER.warning(
            "voix: removed provider API key(s) from the voix config entry — "
            "the voix-backend add-on holds the OpenAI key now. Rotate the old "
            "key at platform.openai.com; it was exposed as an entity state."
        )

    # 2. Entity registry: remove the legacy secret-bearing entities.
    registry = er.async_get(hass)
    purge_ids: set[str] = set(LEGACY_SECRET_ENTITIES.values())
    for reg_entry in list(er.async_entries_for_config_entry(registry, entry.entry_id)):
        suffix = reg_entry.unique_id.removeprefix(f"{entry.entry_id}-")
        if suffix in LEGACY_SECRET_ENTITIES:
            purge_ids.add(reg_entry.entity_id)
            registry.async_remove(reg_entry.entity_id)
            _LOGGER.warning("voix: removed secret-bearing entity %s", reg_entry.entity_id)
    # Belt and braces: no state object may survive under those ids.
    for entity_id in purge_ids:
        if hass.states.get(entity_id) is not None:
            hass.states.async_remove(entity_id)

    # 3. Recorder: purge history once.
    if entry.data.get(CONF_SECRETS_SCRUBBED):
        return
    if not hass.services.has_service("recorder", "purge_entities"):
        _LOGGER.warning(
            "voix: recorder not available — could not purge history of %s. "
            "Run recorder.purge_entities for them by hand.",
            ", ".join(sorted(purge_ids)),
        )
        return
    try:
        await hass.services.async_call(
            "recorder",
            "purge_entities",
            {"entity_id": sorted(purge_ids), "keep_days": 0},
            blocking=True,
        )
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("voix: recorder purge of legacy secret entities failed: %s", err)
        return
    current = hass.config_entries.async_get_entry(entry.entry_id) or entry
    hass.config_entries.async_update_entry(
        current, data={**current.data, CONF_SECRETS_SCRUBBED: True}
    )
    _LOGGER.warning(
        "voix: purged recorder history of %s", ", ".join(sorted(purge_ids))
    )


@callback
def async_remove_orphaned_entities(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove voix `text` registry entries that no current entity claims.

    Runs on every setup, before the platforms. Covers entries attached to
    this config entry and voix entries left without one (from a deleted
    earlier install). Entries of other voix config entries are left alone.
    """
    from homeassistant.helpers import entity_registry as er

    from .const import DOMAIN

    registry = er.async_get(hass)
    voix_entry_ids = {e.entry_id for e in hass.config_entries.async_entries(DOMAIN)}
    removed: list[str] = []
    for reg_entry in list(registry.entities.values()):
        if reg_entry.platform != DOMAIN or reg_entry.domain != "text":
            continue
        owner = reg_entry.config_entry_id
        if owner != entry.entry_id and owner in voix_entry_ids:
            continue
        suffix = (reg_entry.unique_id or "").removeprefix(f"{entry.entry_id}-")
        if owner == entry.entry_id and suffix in LIVE_TEXT_UNIQUE_ID_SUFFIXES:
            continue
        registry.async_remove(reg_entry.entity_id)
        removed.append(reg_entry.entity_id)
    if removed:
        _LOGGER.warning(
            "voix: removed orphaned entities %s", ", ".join(sorted(removed))
        )
