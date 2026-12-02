/**
 * PlaybackTracker: the estimate of how much assistant audio the puck
 * has played, which decides `audio_end_ms` when an interrupt truncates
 * the conversation item. Driven with a fake clock.
 */

import { describe, expect, test } from "bun:test";
import { PlaybackTracker } from "../../src/pipeline/playback.ts";

const RATE = 24000;
/** Bytes of 24 kHz PCM16 mono for `ms` of audio. */
const bytes = (ms: number) => Math.round((RATE * ms) / 1000) * 2;

function clock(start = 10_000) {
  let t = start;
  return {
    now: () => t,
    advance: (ms: number) => {
      t += ms;
    },
  };
}

describe("PlaybackTracker", () => {
  test("a burst of audio plays back in real time from when it arrived", () => {
    const c = clock();
    const p = new PlaybackTracker(RATE, c.now);
    p.onAudio("item_1", 0, bytes(1000));
    p.onAudio("item_1", 0, bytes(1000));
    c.advance(700);
    expect(p.unplayed()).toEqual([
      { itemId: "item_1", contentIndex: 0, playedMs: 700, totalMs: 2000 },
    ]);
    c.advance(1300);
    expect(p.unplayed()).toEqual([]); // fully played, forgotten
  });

  test("a gap mid-item (stream fell behind real time) doesn't count as unplayed", () => {
    const c = clock();
    const p = new PlaybackTracker(RATE, c.now);
    p.onAudio("item_1", 0, bytes(500));
    c.advance(800); // puck ran dry for 300 ms
    p.onAudio("item_1", 0, bytes(500));
    c.advance(200);
    expect(p.unplayed()).toEqual([
      { itemId: "item_1", contentIndex: 0, playedMs: 700, totalMs: 1000 },
    ]);
  });

  test("a second item queues behind the first", () => {
    const c = clock();
    const p = new PlaybackTracker(RATE, c.now);
    p.onAudio("item_1", 0, bytes(1000));
    p.onAudio("item_2", 0, bytes(1000));
    c.advance(1500);
    expect(p.unplayed()).toEqual([
      { itemId: "item_2", contentIndex: 0, playedMs: 500, totalMs: 1000 },
    ]);
  });

  test("drained() (puck speaker finished) confirms everything sent as played", () => {
    const c = clock();
    const p = new PlaybackTracker(RATE, c.now);
    p.onAudio("item_1", 0, bytes(3000));
    c.advance(100); // estimate says 100 ms, but the puck says it's done
    p.drained();
    expect(p.unplayed()).toEqual([]);
    // New audio after the drain starts from now.
    p.onAudio("item_2", 0, bytes(1000));
    c.advance(250);
    expect(p.unplayed()[0]?.playedMs).toBe(250);
  });

  test("reset() forgets queued audio", () => {
    const c = clock();
    const p = new PlaybackTracker(RATE, c.now);
    p.onAudio("item_1", 0, bytes(3000));
    p.reset();
    expect(p.unplayed()).toEqual([]);
    p.onAudio("item_2", 0, bytes(1000));
    c.advance(100);
    expect(p.unplayed()[0]?.playedMs).toBe(100);
  });
});
