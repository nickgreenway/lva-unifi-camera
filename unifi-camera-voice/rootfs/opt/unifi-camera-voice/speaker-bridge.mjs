import { spawn } from "node:child_process";
import { readFile, rm, writeFile } from "node:fs/promises";
import { setTimeout as sleep } from "node:timers/promises";
import net from "node:net";
import { ProtectClient } from "unifi-protect";
import { PresenceTracker } from "./presence.mjs";

const credentialsPath =
  process.env.UFP_CREDENTIALS_PATH ?? "/data/ufp.json";
const runtimeConfigPath = process.env.UCV_RUNTIME_CONFIG;
const pulseServer = process.env.PULSE_SERVER ?? "unix:/run/pulse/native";
// Set when person detection should feed the closest-camera tie-break.
const presenceSocketPath = process.env.UCV_PRESENCE_SOCKET;
const readinessPath = "/tmp/talkback-ready";
const shutdown = new AbortController();

// One talkback target per camera: the Protect camera to speak through and the
// PulseAudio monitor carrying that camera's assistant output.
const targets = runtimeConfigPath
  ? JSON.parse(await readFile(runtimeConfigPath, "utf8")).cameras.map(
      (camera) => ({
        id: camera.id,
        cameraName: camera.protect_camera,
        monitor: `${camera.out_sink}.monitor`,
      }),
    )
  : [
      {
        id: "default",
        cameraName: process.env.PROTECT_CAMERA,
        monitor: process.env.TALKBACK_OUTPUT_MONITOR ?? "lva_out.monitor",
      },
    ];
const ready = new Set();

async function* adtsFrames(source) {
  let buffered = Buffer.alloc(0);

  for await (const chunk of source) {
    buffered = Buffer.concat([buffered, chunk]);

    while (buffered.length >= 7) {
      if (buffered[0] !== 0xff || (buffered[1] & 0xf6) !== 0xf0) {
        const syncOffset = buffered.findIndex(
          (byte, index) =>
            index > 0 &&
            byte === 0xff &&
            index + 1 < buffered.length &&
            (buffered[index + 1] & 0xf6) === 0xf0,
        );

        if (syncOffset === -1) {
          buffered = buffered.subarray(Math.max(0, buffered.length - 1));
          break;
        }

        buffered = buffered.subarray(syncOffset);
      }

      if (buffered.length < 7) {
        break;
      }

      const frameLength =
        ((buffered[3] & 0x03) << 11) |
        (buffered[4] << 3) |
        ((buffered[5] & 0xe0) >> 5);

      if (frameLength < 7) {
        throw new Error(`Invalid ADTS frame length: ${frameLength}`);
      }

      if (buffered.length < frameLength) {
        break;
      }

      yield buffered.subarray(0, frameLength);
      buffered = buffered.subarray(frameLength);
    }
  }
}

if (targets.length === 0 || targets.some((target) => !target.cameraName)) {
  throw new Error("PROTECT_CAMERA is required");
}

// With several cameras, say which one a log line is about.
function tag(target) {
  return targets.length > 1
    ? `[speaker-bridge] ${target.id}:`
    : "[speaker-bridge]";
}

// The readiness file exists only while every camera has a talkback session.
async function setReady(target, isReady) {
  if (isReady) {
    ready.add(target.id);
  } else {
    ready.delete(target.id);
  }

  if (ready.size === targets.length) {
    await writeFile(readinessPath, "");
  } else {
    await rm(readinessPath, { force: true });
  }
}

for (const signal of ["SIGINT", "SIGTERM"]) {
  process.once(signal, () => shutdown.abort());
}

const credentials = JSON.parse(await readFile(credentialsPath, "utf8"));
const controller = new URL(
  credentials.controller.includes("://")
    ? credentials.controller
    : `https://${credentials.controller}`,
).host;

// Reports when sound actually starts and stops flowing to a camera, so the log
// shows which camera spoke. The monitor of an idle sink is digital silence.
function watchPlayback(target, cameraName) {
  const quietAfterMs = 700;
  let startedAt = null;
  let lastSoundAt = 0;

  return (chunk) => {
    const now = Date.now();
    let sound = false;
    for (let offset = 0; offset + 1 < chunk.length; offset += 64) {
      if (Math.abs(chunk.readInt16LE(offset)) > 128) {
        sound = true;
        break;
      }
    }

    if (sound) {
      lastSoundAt = now;
      if (startedAt === null) {
        startedAt = now;
        console.log(
          `${tag(target)} playing on "${cameraName}" (from ${target.monitor})`,
        );
      }
    } else if (startedAt !== null && now - lastSoundAt > quietAfterMs) {
      const seconds = ((lastSoundAt - startedAt) / 1000).toFixed(1);
      console.log(
        `${tag(target)} finished playing on "${cameraName}" after ${seconds} s`,
      );
      startedAt = null;
    }
  };
}

// Each camera keeps its own session and reconnects on its own, so a camera
// that is offline or misnamed never interrupts another camera's speech.
async function runTalkback(target) {
  while (!shutdown.signal.aborted) {
    let parec;
    let ffmpeg;

    try {
      await setReady(target, false);
      await using client = await ProtectClient.connect({
        host: controller,
        username: credentials.username,
        password: credentials.password,
        verifyTls: credentials.verifyTls ?? false,
        signal: shutdown.signal,
      });

      const camera = client.cameras.find(
        (candidate) =>
          candidate.name.toLowerCase() === target.cameraName.toLowerCase(),
      );

      if (!camera) {
        throw new Error(
          `Camera "${target.cameraName}" was not found in UniFi Protect`,
        );
      }

      if (!camera.config.featureFlags.hasSpeaker) {
        throw new Error(
          `Camera "${camera.name}" does not report speaker support`,
        );
      }

      const { channels, samplingRate } = camera.config.talkbackSettings;
      console.log(
        `${tag(target)} connected to "${camera.name}"; ` +
          `streaming ${samplingRate} Hz, ${channels} channel AAC`,
      );

      parec = spawn(
        "parec",
        [
          "--device",
          target.monitor,
          "--format=s16le",
          "--rate=48000",
          "--channels=2",
          "--latency-msec=20",
          "--raw",
        ],
        {
          env: { ...process.env, PULSE_SERVER: pulseServer },
          stdio: ["ignore", "pipe", "inherit"],
        },
      );

      ffmpeg = spawn(
        "ffmpeg",
        [
          "-hide_banner",
          "-loglevel",
          "warning",
          "-f",
          "s16le",
          "-ar",
          "48000",
          "-ac",
          "2",
          "-i",
          "pipe:0",
          "-acodec",
          "aac",
          "-profile:a",
          "aac_low",
          "-avioflags",
          "direct",
          "-fflags",
          "+flush_packets",
          "-flush_packets",
          "1",
          "-ar",
          String(samplingRate),
          "-ac",
          String(channels),
          "-b:a",
          "64k",
          "-f",
          "adts",
          "-muxdelay",
          "0",
          "pipe:1",
        ],
        { stdio: ["pipe", "pipe", "inherit"] },
      );

      parec.stdout.pipe(ffmpeg.stdin);
      parec.stdout.on("data", watchPlayback(target, camera.name));

      await using session = await camera.talkback({ signal: shutdown.signal });
      await setReady(target, true);
      await session.send(adtsFrames(ffmpeg.stdout), {
        signal: shutdown.signal,
      });
    } catch (error) {
      if (!shutdown.signal.aborted) {
        const reason = error instanceof Error ? error.message : String(error);
        console.error(`${tag(target)} ${reason}`);
      }
    } finally {
      await setReady(target, false);
      parec?.kill("SIGTERM");
      ffmpeg?.kill("SIGTERM");
    }

    if (!shutdown.signal.aborted) {
      console.log(`${tag(target)} reconnecting in 3 seconds`);
      await sleep(3000);
    }
  }
}

// Sends lines to the arbitration service, connecting when needed. A message
// lost to a broken connection does not matter: sightings are repeated.
function arbitrationWriter(path) {
  let socket = null;

  return (message) => {
    if (socket === null) {
      const connection = net.createConnection(path);
      connection.on("error", () => {});
      connection.on("close", () => {
        if (socket === connection) {
          socket = null;
        }
      });
      socket = connection;
    }
    socket.write(`${JSON.stringify(message)}\n`);
  };
}

// Watches Protect for person detections on the configured cameras. It has its
// own connection and loop, so it can never interrupt talkback.
async function runPresence() {
  const send = arbitrationWriter(presenceSocketPath);
  const log = (line) => console.log(`[speaker-bridge] presence: ${line}`);

  while (!shutdown.signal.aborted) {
    let refreshTimer;

    try {
      await using client = await ProtectClient.connect({
        host: controller,
        username: credentials.username,
        password: credentials.password,
        verifyTls: credentials.verifyTls ?? false,
        signal: shutdown.signal,
      });

      const cameraIdsByProtectId = new Map();
      for (const target of targets) {
        const camera = client.cameras.find(
          (candidate) =>
            candidate.name.toLowerCase() === target.cameraName.toLowerCase(),
        );
        if (camera) {
          cameraIdsByProtectId.set(camera.id, target.id);
        }
      }

      const tracker = new PresenceTracker({ cameraIdsByProtectId, send, log });
      log(`watching ${cameraIdsByProtectId.size} camera(s) for people`);

      refreshTimer = setInterval(() => {
        tracker.refresh(
          (protectId) =>
            client.cameras.find((candidate) => candidate.id === protectId)
              ?.config?.isSmartDetected,
        );
      }, 3000);

      for await (const event of client.events({ signal: shutdown.signal })) {
        tracker.onEvent(event);
      }
    } catch (error) {
      if (!shutdown.signal.aborted) {
        const reason = error instanceof Error ? error.message : String(error);
        console.error(`[speaker-bridge] presence: ${reason}`);
      }
    } finally {
      clearInterval(refreshTimer);
    }

    if (!shutdown.signal.aborted) {
      log("reconnecting in 15 seconds");
      await sleep(15000);
    }
  }
}

await rm(readinessPath, { force: true });
await Promise.all([
  ...targets.map((target) => runTalkback(target)),
  ...(presenceSocketPath ? [runPresence()] : []),
]);
