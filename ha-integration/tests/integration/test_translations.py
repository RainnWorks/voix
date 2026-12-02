"""translations/en.json must describe the flows the integration actually shows.

0.2.1 replaced the OpenAI-key config flow with a WS-token one, but an
install that kept the old en.json still labelled the forms for the OpenAI
key. These tests walk every config/options form and check that each
field, menu option and abort reason has a label, and that no label is left
for a field that no longer exists (the old `openai_api_key` labels).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from custom_components.voix.const import DOMAIN

pytestmark = pytest.mark.enable_custom_integrations

EN = json.loads(
    (
        Path(__file__).resolve().parents[2]
        / "custom_components" / "voix" / "translations" / "en.json"
    ).read_text(encoding="utf-8")
)


def _fields(result: dict) -> set[str]:
    return {str(k) for k in result["data_schema"].schema}


def _labels(section: str, step: str) -> set[str]:
    return set(EN[section]["step"][step].get("data", {}))


async def test_config_flow_user_step_matches(hass: Any) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["step_id"] == "user"
    assert _fields(result) == _labels("config", "user")
    assert "already_configured" in EN["config"]["abort"]


async def test_options_flow_steps_match(hass: Any, mock_config_entry) -> None:
    mock_config_entry.add_to_hass(hass)
    flow = hass.config_entries.options

    result = await flow.async_init(mock_config_entry.entry_id)
    assert result["step_id"] == "init"
    assert set(result["menu_options"]) == set(EN["options"]["step"]["init"]["menu_options"])

    defaults = await flow.async_configure(result["flow_id"], {"next_step_id": "defaults"})
    assert defaults["step_id"] == "defaults"
    assert _fields(defaults) == _labels("options", "defaults")

    result = await flow.async_init(mock_config_entry.entry_id)
    modes = await flow.async_configure(result["flow_id"], {"next_step_id": "modes"})
    assert modes["step_id"] == "modes"
    assert _fields(modes) == _labels("options", "modes")

    form = await flow.async_configure(modes["flow_id"], {"mode_id": "default-realtime"})
    assert form["step_id"] == "mode_form"
    assert _fields(form) == _labels("options", "mode_form")
    assert "cannot_delete_last" in EN["options"]["abort"]


def test_no_openai_key_labels_left() -> None:
    blob = json.dumps({k: EN[k] for k in ("config", "options")}).lower()
    assert "openai_api_key" not in blob
    assert "openrouter" not in blob


def test_every_service_has_a_translation() -> None:
    import yaml

    services = yaml.safe_load(
        (
            Path(__file__).resolve().parents[2]
            / "custom_components" / "voix" / "services.yaml"
        ).read_text(encoding="utf-8")
    )
    assert set(services) <= set(EN["services"])
