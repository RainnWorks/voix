/**
 * The OpenAI adapter treats every surfaced error as fatal (the pipeline
 * tears the session down). An interrupt racing the end of a response
 * must not be one of them.
 */

import { describe, expect, test } from "bun:test";
import { isBenignInterruptRace } from "../../src/realtime/openai.ts";

describe("isBenignInterruptRace", () => {
  const ours = new Set(["voix_abc"]);

  test("an error caused by our own cancel/truncate is benign", () => {
    expect(isBenignInterruptRace({ code: "invalid_value", event_id: "voix_abc" }, ours)).toBe(
      true,
    );
  });

  test("cancelling with no active response is benign even without an event id", () => {
    expect(isBenignInterruptRace({ code: "response_cancel_not_active" }, ours)).toBe(true);
  });

  test("anything else stays fatal", () => {
    expect(isBenignInterruptRace({ code: "invalid_api_key", event_id: null }, ours)).toBe(false);
    expect(isBenignInterruptRace({ code: "server_error", event_id: "evt_other" }, ours)).toBe(
      false,
    );
    expect(isBenignInterruptRace(undefined, ours)).toBe(false);
  });
});
