/**
 * LAN guard: who may use which part of the daemon's HTTP surface.
 *
 * The add-on maps port 8765 onto the HA host's LAN address so Voice PEs
 * can open /ws. The same port serves everything else: /recordings (WAVs
 * of household conversations), /api/history (transcripts), /api/voices,
 * /api/devices, the web UI. Those are for HA ingress only (HA has
 * already authenticated the user), plus loopback for local dev.
 *
 *   /ws, /healthz → anyone (/ws authenticates with the WS token in its hello)
 *   everything else → HA ingress proxy (172.30.32.2) or loopback, else 403
 *
 * The allowlist is exact-match on the parsed pathname, so new routes are
 * closed to the LAN by default.
 */

import { Elysia } from "elysia";
import { isTrustedTokenPeer } from "./auth.ts";

/** Paths reachable from the LAN. Everything else needs a trusted peer. */
export const LAN_OPEN_PATHS: ReadonlySet<string> = new Set(["/ws", "/healthz"]);

/** True if a request for `pathname` from `peer` may proceed. */
export function lanAllows(pathname: string, peer: string | null | undefined): boolean {
  return LAN_OPEN_PATHS.has(pathname) || isTrustedTokenPeer(peer);
}

export function lanGuard() {
  return new Elysia({ name: "voix.lan_guard" }).onRequest(({ request, server }) => {
    const pathname = new URL(request.url).pathname;
    const peer = server?.requestIP(request)?.address;
    if (lanAllows(pathname, peer)) return;
    return new Response(JSON.stringify({ error: "forbidden" }), {
      status: 403,
      headers: { "content-type": "application/json" },
    });
  });
}
