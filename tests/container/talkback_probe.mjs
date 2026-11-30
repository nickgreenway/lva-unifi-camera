// Runs the real speaker bridge inside the add-on image against a stand-in for
// UniFi Protect, with the image's own PulseAudio, parec and ffmpeg.
//
// Not a unit test: test-addon.sh copies this into a running two-camera
// container and runs it with Node. It checks that
//
//   * talkback is tested once at start and no session is held while idle,
//   * a sound opens a session, and the audio that reaches Protect is AAC at
//     the rate the camera asks for and is not silent,
//   * the playback is logged with its level and what was sent,
//   * the session is closed after the sound, and the next sound gets a new one.

import assert from "node:assert/strict";
import { execFile, spawn } from "node:child_process";
import { copyFile, mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { promisify } from "node:util";

const run = promisify(execFile);
const BRIDGE_DIR = "/opt/unifi-camera-voice";
const SINK = "ucv_camera_2_out";
const CAMERA = "Probe Camera";

const FAKE_PROTECT = `
import { appendFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";

const directory = process.env.FAKE_PROTECT_DIR;
const record = (event) =>
  appendFileSync(join(directory, "events.jsonl"), JSON.stringify(event) + "\\n");
let sessions = 0;

class FakeSession {
  constructor(id) {
    this.id = id;
    this.frames = 0;
    this.audio = [];
  }

  async send(source) {
    for await (const frame of source) {
      this.frames += 1;
      this.audio.push(Buffer.from(frame));
    }
  }

  async [Symbol.asyncDispose]() {
    writeFileSync(join(directory, "session-" + this.id + ".aac"), Buffer.concat(this.audio));
    record({ event: "closed", id: this.id, frames: this.frames });
  }
}

const camera = {
  id: "probe-camera-id",
  name: process.env.PROTECT_CAMERA,
  config: {
    featureFlags: { hasSpeaker: true },
    talkbackSettings: { typeFmt: "aac", samplingRate: 22050, channels: 1, bitsPerSample: 16 },
  },
  async talkback() {
    const id = ++sessions;
    // A real session takes a moment to negotiate and connect.
    await sleep(150);
    record({ event: "opened", id });
    return new FakeSession(id);
  },
};

export class ProtectClient {
  static async connect() {
    return { cameras: [camera], async [Symbol.asyncDispose]() {} };
  }
}
`;

async function waitFor(what, check, timeoutMs = 20000) {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const value = await check();
    if (value) {
      return value;
    }
    if (Date.now() > deadline) {
      throw new Error(`Timed out waiting for ${what}`);
    }
    await sleep(100);
  }
}

const directory = await mkdtemp(join(tmpdir(), "ucv-talkback-probe-"));
const lines = [];
let bridge;

try {
  // The bridge resolves "unifi-protect" from its own directory, so a copy of
  // the bridge next to a stand-in package runs the real code against it.
  for (const file of ["speaker-bridge.mjs", "playback.mjs", "presence.mjs"]) {
    await copyFile(join(BRIDGE_DIR, file), join(directory, file));
  }
  const fake = join(directory, "node_modules", "unifi-protect");
  await mkdir(fake, { recursive: true });
  await writeFile(
    join(fake, "package.json"),
    JSON.stringify({ name: "unifi-protect", type: "module", main: "index.js" }),
  );
  await writeFile(join(fake, "index.js"), FAKE_PROTECT);
  await writeFile(
    join(directory, "ufp.json"),
    JSON.stringify({ controller: "127.0.0.1", username: "probe", password: "probe" }),
  );
  await run("ffmpeg", [
    "-hide_banner", "-loglevel", "error",
    "-f", "lavfi", "-i", "sine=frequency=440:duration=1.5",
    // The generator's amplitude is 1/8 of full scale; this makes it 1/2
    // (-6 dBFS) on both channels.
    "-af", "volume=4,pan=stereo|c0=c0|c1=c0", "-ar", "48000",
    join(directory, "tone.wav"),
  ]);

  const env = {
    ...process.env,
    UFP_CREDENTIALS_PATH: join(directory, "ufp.json"),
    PROTECT_CAMERA: CAMERA,
    TALKBACK_OUTPUT_MONITOR: `${SINK}.monitor`,
    FAKE_PROTECT_DIR: directory,
  };
  delete env.UCV_RUNTIME_CONFIG;
  delete env.UCV_PRESENCE_SOCKET;

  bridge = spawn("node", [join(directory, "speaker-bridge.mjs")], {
    env,
    stdio: ["ignore", "pipe", "pipe"],
  });
  for (const stream of [bridge.stdout, bridge.stderr]) {
    stream.setEncoding("utf8");
    stream.on("data", (text) => lines.push(...text.split("\n").filter(Boolean)));
  }

  const logLine = (text, from = 0) => lines.slice(from).find((line) => line.includes(text));
  const events = async () =>
    (await readFile(join(directory, "events.jsonl"), "utf8").catch(() => ""))
      .split("\n")
      .filter(Boolean)
      .map((line) => JSON.parse(line));
  const closed = async (id) =>
    (await events()).find((event) => event.event === "closed" && event.id === id);
  const opened = async (id) =>
    (await events()).find((event) => event.event === "opened" && event.id === id);
  const playTone = () =>
    run("paplay", [`--device=${SINK}`, join(directory, "tone.wav")]);

  // Start: the format is stated, talkback is tested, nothing is held open.
  await waitFor("the talkback test", () => logLine("talkback test session opened"));
  const connected = logLine(`connected to "${CAMERA}"`);
  assert.ok(
    connected.includes("sending AAC-LC in ADTS, 22050 Hz, 1 channel, 64 kb/s") &&
      connected.includes("(the camera asks for aac, 22050 Hz, 1 channel, 16 bit)") &&
      connected.includes("/proxy/protect/api/ws/talkback"),
    `unexpected connection line: ${connected}`,
  );
  assert.equal((await waitFor("the test session to close", () => closed(1))).frames, 0);
  await sleep(1500);
  assert.equal((await events()).length, 2, "a session was opened while nothing was playing");

  // A sound opens a session and is logged with its level and what was sent.
  await playTone();
  const finished = await waitFor("the playback report", () =>
    logLine(`finished playing on "${CAMERA}"`),
  );
  assert.ok(logLine(`playing on "${CAMERA}" (from ${SINK}.monitor)`));
  const report = finished.match(
    /after ([\d.]+) s: peak (-[\d.]+) dBFS, RMS (-[\d.]+) dBFS; (\d+) AAC frames \(([\d.]+) kB\) sent to Protect$/,
  );
  assert.ok(report, `unexpected playback report: ${finished}`);
  const [seconds, peak, rms, frames] = report.slice(1, 5).map(Number);
  assert.ok(seconds > 1.2 && seconds < 1.9, `duration ${seconds} s`);
  assert.ok(peak > -7.5 && peak < -4.5, `peak ${peak} dBFS`);
  assert.ok(rms > -10.5 && rms < -7.5, `RMS ${rms} dBFS`);
  assert.ok(frames >= 25, `${frames} frames`);
  assert.ok(await opened(2), "the sound did not open a talkback session");

  // The session ends a little after the sound, not hours later.
  const second = await waitFor("the session to close", () => closed(2), 15000);
  assert.ok(second.frames >= frames, "frames went missing between the bridge and Protect");
  await waitFor("the session report", () =>
    logLine(`talkback session to "${CAMERA}" closed after`),
  );
  assert.match(
    logLine(`talkback session to "${CAMERA}" closed after`),
    /closed after [\d.]+ s: sent \d+ AAC frames \([\d.]+ kB\); it opened in \d+ ms$/,
  );

  // What reached Protect is AAC at the camera's rate, and it is the tone.
  const audio = await readFile(join(directory, "session-2.aac"));
  assert.equal(audio[0], 0xff);
  assert.equal(audio[1] & 0xf6, 0xf0, "not an ADTS stream");
  assert.equal((audio[2] >> 2) & 0x0f, 7, "not 22050 Hz");
  const { stderr } = await run("ffmpeg", [
    "-hide_banner", "-i", join(directory, "session-2.aac"),
    "-af", "volumedetect", "-f", "null", "-",
  ]);
  const loudest = Number(stderr.match(/max_volume: (-?[\d.]+) dB/)?.[1]);
  assert.ok(loudest > -9, `the audio sent to Protect peaks at ${loudest} dB`);
  const length = stderr.match(/Duration: 00:00:(\d\d\.\d+)/);
  assert.ok(length && Number(length[1]) > 1.5, "the start or end of the sound was not sent");

  // The next sound gets a session of its own.
  const before = lines.length;
  await playTone();
  await waitFor("the second playback report", () =>
    logLine(`finished playing on "${CAMERA}"`, before),
  );
  assert.ok(await opened(3), "the second sound did not open a new session");

  bridge.kill("SIGTERM");
  await waitFor("the bridge to stop", () => bridge.exitCode !== null || bridge.signalCode !== null);
  bridge = null;
  console.log("Talkback probe passed: sessions open per playback, and audio reaches Protect.");
} catch (error) {
  console.error(["The bridge logged:", ...lines].join("\n  "));
  throw error;
} finally {
  bridge?.kill("SIGKILL");
  await rm(directory, { recursive: true, force: true });
}
