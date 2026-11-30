// Playback bookkeeping for the speaker bridge: when sound is flowing to a
// camera, how loud it is, whether a talkback session should be open, and the
// queue that feeds one session.
//
// A talkback session used to be opened once and held for as long as the bridge
// ran, carrying encoded silence between replies. In the field such a session
// stopped producing sound a few minutes after it was opened, with the
// connection still up and no error. A session is therefore opened when sound
// starts and closed shortly after it stops, which is also how Protect's own
// clients use talkback.
//
// This file has no Protect, process or socket dependencies so it can be tested
// alone.

// Samples above this magnitude count as sound. The monitor of an idle sink is
// digital silence, so the threshold only has to clear dither.
export const SOUND_THRESHOLD = 128;
// A playback has ended once this long has passed without sound.
export const QUIET_AFTER_MS = 700;
// A session stays open this long after the last sound, so the chime, the reply
// and a follow-up of one conversation share it.
export const SESSION_LINGER_MS = 8000;
// A session carrying sound for longer than this is replaced with a new one.
export const SESSION_MAX_AGE_MS = 120000;
// Frames kept from just before the sound, to give the camera's decoder a start.
export const PRIMER_FRAMES = 2;

const FULL_SCALE = 32768;

// Level of a 16-bit sample magnitude relative to full scale, in dB.
export function dbfs(magnitude) {
  return magnitude > 0 ? 20 * Math.log10(magnitude / FULL_SCALE) : -Infinity;
}

export function formatDbfs(level) {
  return Number.isFinite(level) ? `${level.toFixed(1)} dBFS` : "digital silence";
}

export function formatBytes(bytes) {
  return bytes < 1024 ? `${bytes} B` : `${(bytes / 1024).toFixed(1)} kB`;
}

// What the camera says it expects on its talkback input, next to what the
// bridge sends, as text for the log. `expected` is Protect's talkbackSettings.
export function describeFormat(expected, bitrateKbps) {
  const rate = expected?.samplingRate;
  const channels = expected?.channels;
  const codec = String(expected?.typeFmt ?? "unknown");
  const asked = [
    codec,
    `${rate} Hz`,
    `${channels} channel${channels === 1 ? "" : "s"}`,
    expected?.bitsPerSample ? `${expected.bitsPerSample} bit` : null,
  ]
    .filter(Boolean)
    .join(", ");

  return {
    sending: `AAC-LC in ADTS, ${rate} Hz, ${channels} channel${channels === 1 ? "" : "s"}, ${bitrateKbps} kb/s`,
    asked,
    // The bridge only encodes AAC. A camera asking for anything else may
    // accept the stream and play nothing.
    codecMatches: codec.toLowerCase() === "aac",
  };
}

// The parts of the camera's talkback settings the encoder depends on. When
// this changes, the encoder has to be restarted.
export function formatKey(expected) {
  return `${expected?.typeFmt}/${expected?.samplingRate}/${expected?.channels}`;
}

// Follows 16-bit little-endian PCM and reports each playback: when it starts,
// and when it ends with its duration, peak and RMS level.
export class PlaybackTracker {
  constructor({
    threshold = SOUND_THRESHOLD,
    quietAfterMs = QUIET_AFTER_MS,
    lingerMs = SESSION_LINGER_MS,
  } = {}) {
    this.threshold = threshold;
    this.quietAfterMs = quietAfterMs;
    this.lingerMs = lingerMs;
    this.active = false;
    this.startedAt = 0;
    this.lastSoundAt = null;
    this.carry = null;
    this.total = { peak: 0, squares: 0, samples: 0 };
    // Quiet audio after the last sound: counted only if sound resumes, so the
    // silence that ends a playback does not lower its level.
    this.trailing = { squares: 0, samples: 0 };
  }

  // Feed one chunk. Returns { started, finished }: `started` is true on the
  // chunk that begins a playback; `finished` is its summary on the chunk that
  // ends it, otherwise null.
  onPcm(chunk, now) {
    const { peak, squares, samples } = this.#measure(chunk);
    const sound = peak > this.threshold;
    let started = false;
    let finished = null;

    if (sound) {
      if (!this.active) {
        this.active = true;
        this.startedAt = now;
        this.total = { peak: 0, squares: 0, samples: 0 };
        this.trailing = { squares: 0, samples: 0 };
        started = true;
      }
      this.total.peak = Math.max(this.total.peak, peak);
      this.total.squares += squares + this.trailing.squares;
      this.total.samples += samples + this.trailing.samples;
      this.trailing = { squares: 0, samples: 0 };
      this.lastSoundAt = now;
    } else if (this.active) {
      this.trailing.squares += squares;
      this.trailing.samples += samples;

      if (now - this.lastSoundAt > this.quietAfterMs) {
        this.active = false;
        finished = {
          durationMs: this.lastSoundAt - this.startedAt,
          peakDbfs: dbfs(this.total.peak),
          rmsDbfs: dbfs(
            this.total.samples > 0
              ? Math.sqrt(this.total.squares / this.total.samples)
              : 0,
          ),
        };
      }
    }

    return { started, finished };
  }

  // Whether a talkback session should be open now: during a playback and for
  // a short while after the last sound.
  sessionWanted(now) {
    return (
      this.active ||
      (this.lastSoundAt !== null && now - this.lastSoundAt <= this.lingerMs)
    );
  }

  #measure(chunk) {
    let data = chunk;
    if (this.carry !== null) {
      // The previous chunk ended in the middle of a sample.
      data = Buffer.concat([this.carry, chunk]);
      this.carry = null;
    }
    if (data.length % 2 === 1) {
      this.carry = data.subarray(data.length - 1);
      data = data.subarray(0, data.length - 1);
    }

    let peak = 0;
    let squares = 0;
    for (let offset = 0; offset < data.length; offset += 2) {
      const sample = data.readInt16LE(offset);
      const magnitude = sample < 0 ? -sample : sample;
      if (magnitude > peak) {
        peak = magnitude;
      }
      squares += sample * sample;
    }

    return { peak, squares, samples: data.length / 2 };
  }
}

// Encoded frames waiting for one talkback session. The session pulls from it;
// frames pushed while the session is still connecting are sent as soon as it
// is up, so the start of a sound is not lost to the connection time.
export class FrameQueue {
  #frames = [];
  #ended = false;
  #wake = null;

  // onDeliver(frame): called as each frame is handed to the session.
  constructor({ maxFrames = 500, onDeliver = null } = {}) {
    this.maxFrames = maxFrames;
    this.onDeliver = onDeliver;
    this.deliveredFrames = 0;
    this.deliveredBytes = 0;
    this.droppedFrames = 0;
  }

  get ended() {
    return this.#ended;
  }

  get waiting() {
    return this.#frames.length;
  }

  // Add a frame. Returns false once the queue has ended.
  push(frame) {
    if (this.#ended) {
      return false;
    }
    this.#frames.push(frame);
    if (this.#frames.length > this.maxFrames) {
      // The session is not taking frames: drop the oldest instead of playing
      // audio that is many seconds late.
      this.#frames.shift();
      this.droppedFrames += 1;
    }
    this.#notify();
    return true;
  }

  // No more frames: the consumer finishes what is waiting and then stops.
  end() {
    this.#ended = true;
    this.#notify();
  }

  async *[Symbol.asyncIterator]() {
    for (;;) {
      if (this.#frames.length > 0) {
        const frame = this.#frames.shift();
        this.deliveredFrames += 1;
        this.deliveredBytes += frame.length;
        this.onDeliver?.(frame);
        yield frame;
      } else if (this.#ended) {
        return;
      } else {
        await new Promise((resolve) => {
          this.#wake = resolve;
        });
      }
    }
  }

  #notify() {
    const wake = this.#wake;
    this.#wake = null;
    wake?.();
  }
}
