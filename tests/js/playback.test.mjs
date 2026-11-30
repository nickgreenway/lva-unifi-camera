import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { test } from "node:test";

import {
  FrameQueue,
  PlaybackTracker,
  dbfs,
  describeFormat,
  formatBytes,
  formatDbfs,
  formatKey,
} from "../../unifi-camera-voice/rootfs/opt/unifi-camera-voice/playback.mjs";

test("the standalone bridge carries the same playback logic", async () => {
  const addon = new URL(
    "../../unifi-camera-voice/rootfs/opt/unifi-camera-voice/playback.mjs",
    import.meta.url,
  );
  const standalone = new URL("../../speaker-bridge/playback.mjs", import.meta.url);
  assert.equal(await readFile(standalone, "utf8"), await readFile(addon, "utf8"));
});

// 20 ms of 48 kHz stereo at a constant magnitude (a square wave).
function pcm(magnitude, samples = 1920) {
  const chunk = Buffer.alloc(samples * 2);
  for (let index = 0; index < samples; index += 1) {
    chunk.writeInt16LE(index % 2 === 0 ? magnitude : -magnitude, index * 2);
  }
  return chunk;
}

const SILENCE = pcm(0);

function play(tracker, chunks, startAt = 0, stepMs = 20) {
  const events = [];
  let now = startAt;
  for (const chunk of chunks) {
    const event = tracker.onPcm(chunk, now);
    if (event.started || event.finished) {
      events.push({ at: now, ...event });
    }
    now += stepMs;
  }
  return events;
}

function repeat(chunk, count) {
  return Array.from({ length: count }, () => chunk);
}

test("levels are reported relative to full scale", () => {
  assert.equal(dbfs(32768), 0);
  assert.ok(Math.abs(dbfs(16384) + 6.02) < 0.01);
  assert.equal(dbfs(0), -Infinity);
  assert.equal(formatDbfs(-12.34), "-12.3 dBFS");
  assert.equal(formatDbfs(-Infinity), "digital silence");
  assert.equal(formatBytes(512), "512 B");
  assert.equal(formatBytes(15360), "15.0 kB");
});

test("silence is not a playback", () => {
  const tracker = new PlaybackTracker();
  assert.deepEqual(play(tracker, repeat(SILENCE, 100)), []);
  assert.equal(tracker.active, false);
  assert.equal(tracker.sessionWanted(5000), false);
});

test("a playback is reported with its duration, peak and RMS", () => {
  const tracker = new PlaybackTracker();
  const events = play(tracker, [
    ...repeat(SILENCE, 5),
    ...repeat(pcm(16384), 50),
    ...repeat(SILENCE, 50),
  ]);

  assert.equal(events.length, 2);
  assert.equal(events[0].started, true);
  assert.equal(events[0].at, 100);

  const summary = events[1].finished;
  // Sound ran from 100 ms to the chunk that started at 1080 ms.
  assert.equal(summary.durationMs, 980);
  assert.ok(Math.abs(summary.peakDbfs + 6.02) < 0.01);
  assert.ok(Math.abs(summary.rmsDbfs + 6.02) < 0.01);
  // Reported once 700 ms have passed without sound.
  assert.equal(events[1].at, 1080 + 720);
});

test("the silence that ends a playback does not lower its level", () => {
  const tracker = new PlaybackTracker();
  const events = play(tracker, [...repeat(pcm(8192), 10), ...repeat(SILENCE, 60)]);
  assert.ok(Math.abs(events[1].finished.rmsDbfs + 12.04) < 0.01);
});

test("a pause inside a playback counts towards its level and does not split it", () => {
  const tracker = new PlaybackTracker();
  const events = play(tracker, [
    ...repeat(pcm(16384), 10),
    ...repeat(SILENCE, 10),
    ...repeat(pcm(16384), 10),
    ...repeat(SILENCE, 60),
  ]);

  assert.equal(events.length, 2);
  const summary = events[1].finished;
  assert.equal(summary.durationMs, 580);
  // Two thirds of the samples carry sound: 10 log10(2/3) = -1.76 dB below -6.02.
  assert.ok(Math.abs(summary.rmsDbfs + 7.78) < 0.01);
  assert.ok(Math.abs(summary.peakDbfs + 6.02) < 0.01);
});

test("audio below the threshold is not a playback", () => {
  const tracker = new PlaybackTracker();
  assert.deepEqual(play(tracker, repeat(pcm(100), 100)), []);
});

test("a chunk that ends in the middle of a sample is measured correctly", () => {
  const tracker = new PlaybackTracker();
  const whole = Buffer.concat(repeat(pcm(16384), 10));
  const pieces = [whole.subarray(0, 1001), whole.subarray(1001, 2002), whole.subarray(2002)];
  const events = play(tracker, [...pieces, ...repeat(SILENCE, 60)]);

  assert.equal(events[0].started, true);
  assert.ok(Math.abs(events[1].finished.peakDbfs + 6.02) < 0.01);
  assert.ok(Math.abs(events[1].finished.rmsDbfs + 6.02) < 0.01);
});

test("a session is wanted during a playback and for a while after it", () => {
  const tracker = new PlaybackTracker({ lingerMs: 8000 });
  assert.equal(tracker.sessionWanted(0), false);

  play(tracker, repeat(pcm(16384), 10));
  assert.equal(tracker.sessionWanted(200), true);

  // The playback ends; the session is kept for the rest of the conversation.
  play(tracker, repeat(SILENCE, 50), 200);
  assert.equal(tracker.active, false);
  assert.equal(tracker.sessionWanted(180 + 8000), true);
  assert.equal(tracker.sessionWanted(180 + 8001), false);
});

test("the next sound after the linger asks for a session again", () => {
  const tracker = new PlaybackTracker({ lingerMs: 8000 });
  play(tracker, [...repeat(pcm(16384), 10), ...repeat(SILENCE, 50)]);
  assert.equal(tracker.sessionWanted(60000), false);

  const events = play(tracker, repeat(pcm(16384), 2), 60000);
  assert.equal(events[0].started, true);
  assert.equal(tracker.sessionWanted(60020), true);
});

test("the log says what is sent and what the camera asks for", () => {
  const format = describeFormat(
    { typeFmt: "aac", samplingRate: 22050, channels: 1, bitsPerSample: 16 },
    64,
  );
  assert.equal(format.sending, "AAC-LC in ADTS, 22050 Hz, 1 channel, 64 kb/s");
  assert.equal(format.asked, "aac, 22050 Hz, 1 channel, 16 bit");
  assert.equal(format.codecMatches, true);
});

test("a camera that asks for another codec is flagged", () => {
  const format = describeFormat({ typeFmt: "opus", samplingRate: 24000, channels: 2 }, 64);
  assert.equal(format.asked, "opus, 24000 Hz, 2 channels");
  assert.equal(format.codecMatches, false);
  assert.equal(describeFormat(undefined, 64).codecMatches, false);
});

test("a change of rate, channels or codec changes the encoder format", () => {
  const base = { typeFmt: "aac", samplingRate: 22050, channels: 1, quality: 100 };
  assert.equal(formatKey(base), formatKey({ ...base, quality: 50 }));
  assert.notEqual(formatKey(base), formatKey({ ...base, samplingRate: 24000 }));
  assert.notEqual(formatKey(base), formatKey({ ...base, channels: 2 }));
  assert.notEqual(formatKey(base), formatKey({ ...base, typeFmt: "opus" }));
});

async function drain(queue) {
  const frames = [];
  for await (const frame of queue) {
    frames.push(frame);
  }
  return frames;
}

test("frames queued before the session is up are delivered first, in order", async () => {
  const delivered = [];
  const queue = new FrameQueue({ onDeliver: (frame) => delivered.push(frame) });
  queue.push(Buffer.from("one"));
  queue.push(Buffer.from("two"));

  const draining = drain(queue);
  queue.push(Buffer.from("three"));
  queue.end();

  const frames = await draining;
  assert.deepEqual(frames.map(String), ["one", "two", "three"]);
  assert.equal(queue.deliveredFrames, 3);
  assert.equal(queue.deliveredBytes, 11);
  assert.equal(delivered.length, 3);
});

test("the consumer waits for frames and stops when the queue ends", async () => {
  const queue = new FrameQueue();
  const draining = drain(queue);

  await new Promise((resolve) => setImmediate(resolve));
  queue.push(Buffer.from("late"));
  await new Promise((resolve) => setImmediate(resolve));
  queue.end();

  assert.deepEqual((await draining).map(String), ["late"]);
  assert.equal(queue.push(Buffer.from("after the end")), false);
  assert.equal(queue.ended, true);
});

test("a session that never takes frames loses the oldest, not the newest", async () => {
  const queue = new FrameQueue({ maxFrames: 3 });
  for (const name of ["a", "b", "c", "d", "e"]) {
    queue.push(Buffer.from(name));
  }
  assert.equal(queue.waiting, 3);
  assert.equal(queue.droppedFrames, 2);

  queue.end();
  assert.deepEqual((await drain(queue)).map(String), ["c", "d", "e"]);
});
