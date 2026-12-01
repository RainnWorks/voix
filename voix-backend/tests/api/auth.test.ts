/**
 * Key-leak regression: the daemon's port 8765 is mapped onto the LAN
 * (Voice PEs connect to /ws there), so /api/auth/ws-token must only
 * hand the WS token to HA's ingress proxy or loopback — never to an
 * arbitrary LAN client.
 */

import { describe, expect, test } from "bun:test";
import { HA_INGRESS_PROXY_IP, isTrustedTokenPeer } from "../../src/api/auth.ts";

describe("isTrustedTokenPeer", () => {
  test("allows the HA ingress proxy (plain and v4-mapped)", () => {
    expect(isTrustedTokenPeer(HA_INGRESS_PROXY_IP)).toBe(true);
    expect(isTrustedTokenPeer(`::ffff:${HA_INGRESS_PROXY_IP}`)).toBe(true);
  });

  test("allows loopback for local dev", () => {
    expect(isTrustedTokenPeer("127.0.0.1")).toBe(true);
    expect(isTrustedTokenPeer("::1")).toBe(true);
    expect(isTrustedTokenPeer("::ffff:127.0.0.1")).toBe(true);
  });

  test("refuses LAN clients, other hassio containers and unknown peers", () => {
    for (const addr of [
      "192.168.120.218",
      "::ffff:192.168.96.20",
      "172.30.32.1",
      "172.30.33.5",
      "10.0.0.2",
      "",
      null,
      undefined,
    ]) {
      expect(isTrustedTokenPeer(addr)).toBe(false);
    }
  });
});

describe("GET /api/auth/ws-token", () => {
  test("returns 403 and no token when the peer is not trusted", async () => {
    const { authRoute } = await import("../../src/api/auth.ts");
    const { config } = await import("../../src/env.ts");
    // app.handle() has no socket, so there is no peer address: the
    // route must fail closed.
    const res = await authRoute().handle(new Request("http://voix.local:8765/api/auth/ws-token"));
    expect(res.status).toBe(403);
    expect(await res.text()).not.toContain(config.wsToken);
  });
});
