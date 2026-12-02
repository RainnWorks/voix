/**
 * HTTP API: /api/auth/*
 *
 * Minimal auth surface for the daemon's own UI (M18 needs the WS
 * token client-side to open the audio-io WS as a browser endpoint).
 *
 *   GET  /api/auth/ws-token  → { token } — the shared WS auth secret
 *
 * Threat model: the daemon listens on 8765, which the add-on maps onto
 * the HA host so Voice PEs can reach /ws across the LAN. That same port
 * serves /api/*, so "behind HA ingress" is NOT a given: anyone on the LAN
 * could GET this endpoint and walk off with the token (= free OpenAI
 * sessions + control of every Assist-exposed entity through the model).
 *
 * So the token is only handed to:
 *   • the HA Supervisor's ingress proxy (172.30.32.2) — requests that
 *     reached us through HA's authenticated ingress, and
 *   • loopback — local dev (vite :5173 → daemon :8765).
 * Everyone else gets 403.
 */

import { Elysia } from "elysia";
import { config } from "../env.ts";

/** Fixed address of the Supervisor's ingress proxy on the hassio network. */
export const HA_INGRESS_PROXY_IP = "172.30.32.2";

/** True when `addr` may receive the WS token (ingress proxy or loopback). */
export function isTrustedTokenPeer(addr: string | null | undefined): boolean {
  if (!addr) return false;
  const a = addr.startsWith("::ffff:") ? addr.slice("::ffff:".length) : addr;
  return a === HA_INGRESS_PROXY_IP || a === "::1" || a.startsWith("127.");
}

export function authRoute() {
  return new Elysia({ name: "voix.api.auth" }).get(
    "/api/auth/ws-token",
    ({ request, server, set }) => {
      const peer = server?.requestIP(request)?.address;
      if (!isTrustedTokenPeer(peer)) {
        set.status = 403;
        return { error: "forbidden" };
      }
      return { token: config.wsToken };
    },
  );
}
