/**
 * Port 8765 is on the LAN (Voice PEs reach /ws there). Household audio
 * (/recordings), transcripts (/api/history) and the rest of the HTTP
 * surface must only answer HA ingress and loopback.
 */

import { describe, expect, test } from "bun:test";
import { HA_INGRESS_PROXY_IP } from "../../src/api/auth.ts";
import { lanAllows } from "../../src/api/lan_guard.ts";
import { createApp } from "../../src/app.ts";

const LAN_PEER = "192.168.120.218";
const pathOf = (url: string) => new URL(url, "http://voix.local:8765").pathname;

const GUARDED = [
  "/",
  "/index.html",
  "/assets/index.js",
  "/recordings",
  "/recordings/",
  "/recordings/abc123/mic.wav",
  "/api/history",
  "/api/history/abc/transcript",
  "/api/voices",
  "/api/devices",
  "/api/surfaces",
  "/api/providers",
  "/api/auth/ws-token",
  "/api/something-added-later",
];

describe("lanAllows", () => {
  test("/ws and /healthz are open to the LAN", () => {
    expect(lanAllows("/ws", LAN_PEER)).toBe(true);
    expect(lanAllows("/healthz", LAN_PEER)).toBe(true);
    expect(lanAllows(pathOf("/ws?x=1"), LAN_PEER)).toBe(true);
  });

  test("everything else is closed to the LAN", () => {
    for (const p of GUARDED) expect(lanAllows(p, LAN_PEER)).toBe(false);
  });

  test("lookalike paths don't slip through the allowlist", () => {
    for (const p of [
      "/ws/",
      "/healthz/",
      "/wsx",
      pathOf("/ws/../api/history"),
      pathOf("/ws/%2e%2e/recordings/"),
      pathOf("//recordings/"),
    ]) {
      expect(lanAllows(p, LAN_PEER)).toBe(false);
    }
  });

  test("HA ingress and loopback may use everything", () => {
    for (const peer of [HA_INGRESS_PROXY_IP, `::ffff:${HA_INGRESS_PROXY_IP}`, "127.0.0.1", "::1"]) {
      for (const p of GUARDED) expect(lanAllows(p, peer)).toBe(true);
    }
  });

  test("no peer address fails closed", () => {
    expect(lanAllows("/api/history", undefined)).toBe(false);
    expect(lanAllows("/api/history", null)).toBe(false);
  });
});

describe("createApp() route table behind the guard", () => {
  test("without a peer address (no socket), guarded routes 403 and /healthz answers", async () => {
    const app = createApp();
    for (const p of ["/recordings/", "/api/history", "/api/voices", "/"]) {
      const res = await app.handle(new Request(`http://voix.local:8765${p}`));
      expect(res.status).toBe(403);
    }
    const ok = await app.handle(new Request("http://voix.local:8765/healthz"));
    expect(ok.status).toBe(200);
  });

  test("over a real socket from loopback, guarded routes answer", async () => {
    const app = createApp().listen({ port: 0, hostname: "127.0.0.1" });
    try {
      const port = app.server?.port;
      expect(port).toBeGreaterThan(0);
      const res = await fetch(`http://127.0.0.1:${port}/api/history`);
      expect(res.status).toBe(200);
      expect(Array.isArray(await res.json())).toBe(true);
    } finally {
      await app.stop();
    }
  });
});
