/**
 * The daemon's HTTP + WS app, without the boot side effects (disk
 * loads, context-source connects, listen) that live in `index.ts`.
 * Split out so tests can drive the real route table.
 */

import { Elysia } from "elysia";
import { authRoute } from "./api/auth.ts";
import { devicesRoute } from "./api/devices.ts";
import { historyRoute } from "./api/history.ts";
import { lanGuard } from "./api/lan_guard.ts";
import { providersRoute } from "./api/providers.ts";
import { voicesRoute } from "./api/voices.ts";
import { audioIoRoute } from "./audio_io/route.ts";
import { recordingsRoute } from "./recordings/route.ts";
import { uiRoute } from "./ui/route.ts";

export function createApp() {
  // Order matters — the LAN guard runs first on every request; Elysia
  // matches routes in order and the fall-through SPA route is last.
  return new Elysia()
    .use(lanGuard())
    .get("/healthz", () => ({ ok: true, version: "0.1.0" }))
    .use(audioIoRoute())
    .use(voicesRoute())
    .use(devicesRoute())
    .use(historyRoute())
    .use(authRoute())
    .use(providersRoute())
    .use(recordingsRoute())
    .use(uiRoute());
}
