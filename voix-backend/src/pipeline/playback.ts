/**
 * Playback tracker: how much of each assistant audio item the endpoint
 * has actually played.
 *
 * Needed for interrupts. When the user cuts a reply off, the realtime
 * provider must be told how much of the reply they heard
 * (`conversation.item.truncate` with `audio_end_ms`), otherwise the
 * model believes it said the whole thing. The provider streams audio
 * much faster than real time, so "bytes sent" is not "audio heard".
 *
 * Model: the endpoint plays everything we send back to back, in real
 * time, starting as soon as it arrives. Each chunk is scheduled at
 * max(now, end of the previous chunk). The endpoint's
 * `ready_for_input` (its speaker drained) confirms that everything sent
 * so far has played. Network and speaker-buffer latency make the
 * estimate run slightly ahead of what was really heard, by a few tens
 * of milliseconds; that only shifts the cut by a syllable.
 */

/** Bytes per sample of the PCM16 mono audio the tracker is fed. */
const BYTES_PER_SAMPLE = 2;

type ItemPlayback = {
  contentIndex: number;
  /** Audio of this item known to have played (before the open segment). */
  confirmedMs: number;
  /** Wall-clock start of the open, contiguous segment of this item. */
  segStart: number;
  /** Length of the open segment. */
  segMs: number;
};

export type UnplayedItem = {
  /** Provider item id ("" if the provider gave none: can't truncate). */
  itemId: string;
  contentIndex: number;
  /** Audio the endpoint has played of this item, in ms. */
  playedMs: number;
  /** Audio sent to the endpoint for this item, in ms. */
  totalMs: number;
};

export class PlaybackTracker {
  private playheadEndAt = 0;
  private readonly items = new Map<string, ItemPlayback>();

  constructor(
    private readonly sampleRateHz: number,
    private readonly now: () => number = Date.now,
  ) {}

  /** A chunk of assistant audio was sent to the endpoint. */
  onAudio(itemId: string, contentIndex: number, bytes: number): void {
    const ms = (bytes / BYTES_PER_SAMPLE / this.sampleRateHz) * 1000;
    if (ms <= 0) return;
    const t = this.now();
    const start = Math.max(t, this.playheadEndAt);
    let item = this.items.get(itemId);
    if (!item) {
      item = { contentIndex, confirmedMs: 0, segStart: start, segMs: 0 };
      this.items.set(itemId, item);
    } else if (item.segMs > 0 && start > item.segStart + item.segMs) {
      // The endpoint ran dry mid-item (we fell behind real time), so
      // the open segment has fully played. Start a new one.
      item.confirmedMs += item.segMs;
      item.segStart = start;
      item.segMs = 0;
    } else if (item.segMs === 0) {
      item.segStart = start;
    }
    item.segMs += ms;
    this.playheadEndAt = start + ms;
  }

  /** The endpoint's speaker drained: everything sent so far has played. */
  drained(): void {
    const t = this.now();
    for (const item of this.items.values()) {
      item.confirmedMs += item.segMs;
      item.segStart = t;
      item.segMs = 0;
    }
    this.playheadEndAt = t;
  }

  /** Items with audio the endpoint has not finished playing yet. */
  unplayed(): UnplayedItem[] {
    const t = this.now();
    const out: UnplayedItem[] = [];
    for (const [itemId, item] of this.items) {
      const playedMs = item.confirmedMs + Math.min(Math.max(t - item.segStart, 0), item.segMs);
      const totalMs = item.confirmedMs + item.segMs;
      if (playedMs < totalMs) {
        out.push({ itemId, contentIndex: item.contentIndex, playedMs, totalMs });
      } else {
        this.items.delete(itemId); // fully played; no need to keep it
      }
    }
    return out;
  }

  /** Forget everything (after an interrupt: nothing is queued any more). */
  reset(): void {
    this.items.clear();
    this.playheadEndAt = this.now();
  }
}
