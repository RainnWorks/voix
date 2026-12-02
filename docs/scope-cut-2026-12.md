# voix scope cut (December 2026)

**Goal:** Tom and Frankie talk to a Home Assistant Voice PE (wake word or
button). It runs an OpenAI Realtime conversation that can answer general
questions, answer questions about the house, and change things in Home
Assistant. Half-duplex: the mic is muted while voix speaks, and a button
press cuts the reply off. Full-duplex echo cancellation is not a goal.

**Shelved:** modes/voices UI, dictation, the Mac app, the iOS app and
keyboard, the macOS shell, Deepgram, and the multi-surface UI. Nothing is
deleted yet. The live path just stops depending on them.

## 1. Key leak (fixed on this branch)

| Where it leaked | Secret | Fix |
|---|---|---|
| `text.voix_openai_api_key` entity **state** | OpenAI key | Entity removed; registry entry removed and recorder history purged on upgrade |
| `sensor.voix_ws_token` entity **state** | WS token | Same |
| voix config entry (`entry.data` / `entry.options`) | OpenAI and OpenRouter keys | Stripped on upgrade. Nothing in the integration used them: the add-on owns the OpenAI session |
| Options form pre-filled with the current key | OpenAI key | Field removed. WS token is now a masked, write-only field |
| HA log at first setup | WS token | Message no longer includes it |
| `call_service` event for `esphome.<dev>_voix_set_server` (stored by the recorder), and the HA Core ERROR line logged when that call fails on an offline device | WS token | Token goes only through the ESPHome API client, with no event and no log. 0.2.0 and 0.2.1 still fell back to the service call (always, while the device was offline). 0.2.2 removes the fallback: an offline device is pushed when it reconnects (its ESPHome entity becomes available, or its ESPHome entry reloads) |
| Daemon `GET /api/auth/ws-token` on port 8765, which is open to the LAN | WS token | Served only to HA ingress (172.30.32.2) and loopback |
| Firmware `send_text: WS not connected, dropping: <payload>` | WS token, inside the hello | Logs the size only (takes effect on the next flash) |

Only one place keeps the OpenAI key: the voix-backend add-on's
Configuration tab (`openai_api_key`, a password field). The WS token lives
in the add-on (`ws_token`), in the voix config entry (`entry.data`), and in
each Voice PE's NVS.

Not fixed (by design): HA backups contain the add-on options, so they
contain the key. Old backups also contain the leaked entity history.
That is why the key must be rotated.

Regression tests:
`ha-integration/tests/integration/test_secret_exposure.py` and
`voix-backend/tests/api/auth.test.ts`.

## 2. Minimal path

```
Voice PE ──wake word / button──► voix_realtime_client (firmware)
   │  ws://<HA host>:8765/ws, hello carries the WS token
   ▼
voix-backend add-on (daemon) ──► OpenAI Realtime (gpt-realtime)
   │  tools + context over MCP (Streamable HTTP, /api/mcp, SUPERVISOR_TOKEN)
   ▼
Home Assistant mcp_server = the Assist API, limited to entities exposed to Assist
```

The HA integration is not in the audio path. It only tells each Voice PE
where the daemon is and what the token is (`voix_set_server`), and pushes
the wake word (`voix_set_state`).

**Is the add-on needed?** Yes. The in-HA audio bridge (`ws_view.py`,
`/api/voix/realtime`) was deleted in M01 (`30d1768`). The daemon is the
only code that talks to OpenAI. CLAUDE.md still describes the old in-HA
bridge, so it is out of date on this point.

**HA tools.** Tools come from HA's own MCP server, which serves the
Assist API: `GetLiveContext` and the context snapshot for reading;
`HassTurnOn`/`HassTurnOff`/`HassLightSet`/climate/cover/media/list intents
for changing things. So the model can read and change any entity that is
**exposed to Assist**, and nothing else. It cannot create automations,
helpers or scenes. To "add things", expose scripts to Assist: each one
becomes a tool.

### Keep

- Firmware: `esphome/voix-package.yaml`,
  `esphome/components/voix_realtime_client/`, and one device YAML per
  Voice PE.
- Daemon: `index.ts`, `env.ts`, `log.ts`, `audio_io/*`,
  `pipeline/{orchestrator,realtime,types,watchdog}.ts`,
  `realtime/openai.ts`, `pipeline/providers/realtime/types.ts`,
  `audio/{resample,echo_gate}.ts`,
  `context/{registry,types}.ts`, `context/sources/{ha,voix}.ts`,
  `voices/*` (only the default realtime voice's prompt), `devices/store.ts`,
  `storage/*`, plus `Dockerfile`, `config.yaml` and `run.sh`.
- HA integration: `__init__.py` (adoption push, device discovery,
  wake-word pusher), wake-word selects in `select.py`, `config_flow.py`,
  `secrets_hygiene.py`, `esphome_push.py`, `const.py`, `util.py`.

### Shelve

- Daemon: `pipeline/{dictate_traditional,discuss_traditional}.ts`,
  `providers/{stt/deepgram,tts/aura,llm/*}`, `vad/energy.ts`,
  `transcripts/`, `history/`, `recordings/`,
  `api/{voices,devices,history,providers,ha_sync}.ts`, and `ui/`.
- HA integration: mode catalog and services, `light.py`, `text.py`,
  `number.py`, transcript sensors, `button.py` and `binary_sensor.py`.
  The last two are already dead: they look for sessions in the deleted
  in-HA bridge.
- `clients/`, `packages/`, `tools/`, and the Mac, iOS and keyboard apps.

## 3. Half-duplex: what exists and what's missing

| Need | Today | Gap |
|---|---|---|
| Mic muted while voix speaks | Firmware drops mic frames while `speaker->is_running()`. The puck declares `half_duplex_on_chip:true`, so the daemon's own echo gate (1 s tail window) is **off** | No tail after the speaker stops, so room echo and the last buffered audio can still reach the mic. Fix: a ~300 ms hangover in `on_mic_data_`, or keep the daemon echo gate on for pucks too |
| Button interrupts the reply | Centre button (GPIO0) calls `voix.cycle_mode` in HA, which cycles voices. Firmware has an `interrupt()` that sends `{"type":"interrupt"}` | Missing on all three layers. **Firmware:** button should start a session when idle and interrupt while speaking; `interrupt()` must also stop the speaker and drop queued inbound audio. **Daemon:** `"interrupt"` isn't handled and `barge_in` is a no-op; it needs `response.cancel`, then dropping the rest of that response's audio deltas and truncating the conversation item to what was played. **HA:** remove the `cycle_mode` binding |
| Wake word starts a session | Works: `micro_wake_word` compares against `voix_wake_word` (pushed from `select.voix_wake_word_<slug>`, kept in NVS), then calls `voix_realtime_client.start` | Intent follows `voix_mode_type`; a device left on a dictation voice starts dictation. Pin the intent to `discuss` |
| Session ends | Model calls `voix__end_session`; idle watchdog | None blocking |

### Closed by `Inlustra/voix-button-interrupt`

- **Button.** Idle: starts a session (same script as the wake word).
  Connecting: cancels. Mid-session: the puck stops its speaker and drops
  queued audio at once, mutes the mic for the hangover, and sends
  `{"type":"interrupt"}`. If a reply is in flight or still playing, the
  daemon sends `response.cancel`, truncates each unplayed audio item to
  what the puck played (`conversation.item.truncate`, estimated from a
  real-time playback clock and confirmed by `ready_for_input`), drops the
  cancelled response's late audio, and acks `{"type":"interrupted"}`;
  the puck discards inbound audio until the ack. If the assistant was
  only listening, the daemon ends the session: a press always means
  "stop". The button no longer calls `voix.cycle_mode`, and the HA
  integration no longer cycles modes on the upstream button event.
- **Mic hangover.** `mic_hangover` (default 300 ms) on
  `voix_realtime_client`: the mic stays muted that long after the
  speaker stops.
- **Intent.** The hello always says `intent: "discuss"` and sends no
  `voice_id`, so the daemon uses `default-realtime`.
- **LAN pages.** Only `/ws` and `/healthz` answer the LAN. Everything
  else (`/recordings`, `/api/*`, the UI) answers only HA ingress
  (172.30.32.2) and loopback, else 403.
- LED: the ring now shows "replying" while the speaker plays and goes
  back to "listening" after, driven by the speaker's own edges.

## 4. Plan

1. **Rotate the OpenAI key (Tom, now).** At platform.openai.com, revoke
   the old key and create a new one. Enter it only in **Settings →
   Add-ons → voix backend → Configuration → openai_api_key**, then
   restart the add-on. Do not enter it in the voix integration.
2. **Deploy integration v0.2.1** (on Tom's go-ahead). Copy
   `custom_components/voix/` to the HA host with `translations/` intact,
   then restart HA core. Check that `text.voix_openai_api_key` and
   `sensor.voix_ws_token` are gone, and that the log shows "purged
   recorder history".
3. **Rotate the WS token.** Generate one (`openssl rand -base64 24`). Put
   it in the add-on's `ws_token` and restart the add-on. Then put the same
   value in **voix → Configure → Defaults → WS token**. The integration
   re-pushes it to each Voice PE.
4. **Ship the daemon fix.** The installed add-on is v0.1.0. If it runs in
   `dev_mode`, it pulls `main`, so the fix lands when this branch is
   merged. If it doesn't, rebuild or republish the image.
5. **Code the half-duplex gaps** (next task, local): button start or
   interrupt, local speaker flush, daemon `interrupt` handling, mic
   hangover, intent pinned to `discuss`.
6. **Flash the office Voice PE (095e4e).** It already runs a voix build
   from 2026-06-14 (STATE.md says it was never flashed; that is out of
   date). From Tom's Mac: `esphome compile`, then `esphome upload --device
   192.168.120.218`. Check the `compiled on` banner. URL and token persist
   in NVS.
7. **Flash the kitchen Voice PE (096013).** It runs stock 25.1.0. Add
   `esphome/home-assistant-voice-096013.yaml` (a copy of the 095e4e file
   with the new name and API key secret). First flash: take control in
   the ESPHome Builder, or USB-C through web.esphome.io. Then in HA, open
   **ESPHome → device → Configure** and turn on **Allow the device to
   perform Home Assistant actions**. voix then discovers it and pushes the
   URL and token.
8. **Expose entities (Tom).** In **Settings → Voice assistants →
   Expose**, choose what the model can see and change. Expose scripts for
   anything that should "add" things.
9. **Acceptance test on both pucks:** wake word starts a session; a
   general question; a house question ("is the back door locked?"); a
   change ("turn off the kitchen lights"); a button press mid-reply stops
   it; a long reply does not trigger a self-answer.

## Follow-ups noticed

- (Done on `Inlustra/voix-button-interrupt`.) The daemon's other HTTP routes (`/recordings`, `/api/history`,
  `/api/voices`, …) are also open to anyone on the LAN on port 8765.
  They hold household audio and transcripts. Restrict everything except
  `/ws` and `/healthz` to ingress and loopback, or shelve those routes.
- (Done in 0.2.2.) The adoption code raised two debug persistent
  notifications and two ERROR log lines on every HA start. Also fixed in
  0.2.2: unique-ID collisions from a device recorded under both its
  ESPHome name and its service-name slug, and orphaned `text.voix_*`
  registry entries (both cleaned up on upgrade).
- HA's Wyoming whisper, piper and openWakeWord entries are dead
  (`setup_retry`). That only matters for the stock "Okay Nabu" Assist
  pipeline.
- (Done in 0.2.2.) 17 HA integration tests were already failing on
  `main`: stale `voix_mode_*` entity ids, the removed `assist` mode type,
  and `tests/unit/test_prompt_assembly.py` importing the deleted
  `ws_view` (deleted). They pass now and run in CI (`HA integration
  tests` job).
