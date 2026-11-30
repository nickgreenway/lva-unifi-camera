import { spawn } from "node:child_process";
import { readFile, rm, writeFile } from "node:fs/promises";
import { setTimeout as sleep } from "node:timers/promises";
import net from "node:net";
import { ProtectClient } from "unifi-protect";
import {
  FrameQueue,
  PRIMER_FRAMES,
  PlaybackTracker,
  SESSION_MAX_AGE_MS,
  describeFormat,
  formatBytes,
  formatDbfs,
  formatKey,
} from "./playback.mjs";
import { PresenceTracker } from "./presence.mjs";

const credentialsPath =
  process.env.UFP_CREDENTIALS_PATH ?? "/data/ufp.json";
const runtimeConfigPath = process.env.UCV_RUNTIME_CONFIG;
const pulseServer = process.env.PULSE_SERVER ?? "unix:/run/pulse/native";
// Set when person detection should feed the closest-camera tie-break.
const presenceSocketPath = process.env.UCV_PRESENCE_SOCKET;
const readinessPath = "/tmp/talkback-ready";
const bitrateKbps = 64;
// Where Protect accepts talkback audio. The address the bridge is given for a
// session carries a token, so only this path is ever logged.
const talkbackEndpoint = "/proxy/protect/api/ws/talkback";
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

// The readiness file exists only while every camera is signed in to Protect,
// has passed its talkback test and is capturing audio.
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

// Sends one camera's encoded audio to Protect. A talkback session is opened
// when sound starts and closed shortly after it stops (see playback.mjs), and
// every playback is logged with its level and what was sent, so the log shows
// which camera spoke, how loud the audio was and whether it left the bridge.
// The monitor of an idle sink is digital silence.
function talkbackOutput(target, camera) {
  const tracker = new PlaybackTracker();
  const primer = [];
  const sent = { frames: 0, bytes: 0 };
  let current = null;
  let retryAt = 0;
  let playbackStart = null;

  function open(now, { primed }) {
    const queue = new FrameQueue({
      onDeliver: (frame) => {
        sent.frames += 1;
        sent.bytes += frame.length;
      },
    });
    if (primed) {
      for (const frame of primer) {
        queue.push(frame);
      }
    }

    const session = { queue, connectedAt: null };
    current = session;
    session.done = (async () => {
      try {
        await using talkback = await camera.talkback({
          signal: shutdown.signal,
        });
        session.connectedAt = Date.now();
        await talkback.send(queue, { signal: shutdown.signal });

        const seconds = ((Date.now() - session.connectedAt) / 1000).toFixed(1);
        console.log(
          `${tag(target)} talkback session to "${camera.name}" closed after ` +
            `${seconds} s: sent ${queue.deliveredFrames} AAC frames ` +
            `(${formatBytes(queue.deliveredBytes)}); it opened in ` +
            `${session.connectedAt - now} ms`,
        );
      } catch (error) {
        queue.end();
        retryAt = Date.now() + 1000;
        if (!shutdown.signal.aborted) {
          const reason = error instanceof Error ? error.message : String(error);
          console.error(
            `${tag(target)} talkback session to "${camera.name}" failed ` +
              `after ${queue.deliveredFrames} AAC frames, with ` +
              `${queue.waiting} not sent: ${reason}`,
          );
        }
      } finally {
        if (current === session) {
          current = null;
        }
      }
    })();
  }

  function release() {
    const session = current;
    current = null;
    session?.queue.end();
    return session?.done;
  }

  return {
    get active() {
      return tracker.active;
    },

    onPcm(chunk) {
      const now = Date.now();
      const { started, finished } = tracker.onPcm(chunk, now);

      if (started) {
        playbackStart = { ...sent };
        console.log(
          `${tag(target)} playing on "${camera.name}" (from ${target.monitor})`,
        );
      }

      if (tracker.sessionWanted(now)) {
        if (current === null && now >= retryAt) {
          open(now, { primed: true });
        } else if (
          tracker.active &&
          current?.connectedAt &&
          now - current.connectedAt > SESSION_MAX_AGE_MS
        ) {
          // Long playback: carry on in a fresh session before this one ages.
          release();
          open(now, { primed: false });
        }
      } else if (current !== null) {
        release();
      }

      if (finished) {
        const frames = sent.frames - playbackStart.frames;
        const bytes = sent.bytes - playbackStart.bytes;
        const seconds = (finished.durationMs / 1000).toFixed(1);
        const quiet =
          finished.peakDbfs < -30
            ? " (very quiet: check the assistant's volume)"
            : "";
        const delivery =
          frames > 0
            ? `${frames} AAC frames (${formatBytes(bytes)}) sent to Protect`
            : "NOTHING was sent to Protect (no talkback session)";
        console.log(
          `${tag(target)} finished playing on "${camera.name}" after ` +
            `${seconds} s: peak ${formatDbfs(finished.peakDbfs)}, ` +
            `RMS ${formatDbfs(finished.rmsDbfs)}${quiet}; ${delivery}`,
        );
        playbackStart = null;
      }
    },

    onFrame(frame) {
      current?.queue.push(frame);
      primer.push(frame);
      if (primer.length > PRIMER_FRAMES) {
        primer.shift();
      }
    },

    close: release,
  };
}

// Each camera keeps its own Protect connection and reconnects on its own, so a
// camera that is offline or misnamed never interrupts another camera's speech.
async function runTalkback(target) {
  while (!shutdown.signal.aborted) {
    let parec;
    let ffmpeg;
    let output;
    let formatTimer;
    const stopCapture = () => {
      parec?.kill("SIGTERM");
      ffmpeg?.kill("SIGTERM");
    };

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

      const expected = camera.config.talkbackSettings;
      const { channels, samplingRate } = expected;
      const format = describeFormat(expected, bitrateKbps);
      const encoderFormat = formatKey(expected);
      console.log(
        `${tag(target)} connected to "${camera.name}"; sending ` +
          `${format.sending} (the camera asks for ${format.asked}) to the ` +
          `controller's talkback WebSocket ${talkbackEndpoint}`,
      );
      if (!format.codecMatches) {
        console.error(
          `${tag(target)} WARNING: "${camera.name}" asks for a codec this ` +
            "bridge does not send; the camera may accept the audio and " +
            "stay silent",
        );
      }

      // Prove now that talkback is permitted, not at the first reply.
      const testStarted = Date.now();
      {
        await using _test = await camera.talkback({ signal: shutdown.signal });
      }
      console.log(
        `${tag(target)} talkback test session opened in ` +
          `${Date.now() - testStarted} ms; a session is opened for each playback`,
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
          // Raw PCM needs no analysis. Without these ffmpeg reads about five
          // seconds of input before it produces anything, so a sound in the
          // first seconds after a start arrived late and all at once.
          "-probesize",
          "32",
          "-analyzeduration",
          "0",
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
          `${bitrateKbps}k`,
          "-f",
          "adts",
          "-muxdelay",
          "0",
          "pipe:1",
        ],
        { stdio: ["pipe", "pipe", "inherit"] },
      );

      const capture = talkbackOutput(target, camera);
      output = capture;
      parec.stdout.pipe(ffmpeg.stdin);
      parec.stdout.on("data", (chunk) => capture.onPcm(chunk));
      shutdown.signal.addEventListener("abort", stopCapture, { once: true });

      // Protect can change what a camera expects while the bridge runs. The
      // encoder is restarted between playbacks when it does.
      let formatChanged = false;
      formatTimer = setInterval(() => {
        if (
          !capture.active &&
          formatKey(camera.config.talkbackSettings) !== encoderFormat
        ) {
          formatChanged = true;
          stopCapture();
        }
      }, 5000);

      await setReady(target, true);
      for await (const frame of adtsFrames(ffmpeg.stdout)) {
        capture.onFrame(frame);
      }

      if (formatChanged) {
        throw new Error(
          `"${camera.name}" changed its talkback format; restarting the encoder`,
        );
      }
      if (!shutdown.signal.aborted) {
        throw new Error("The audio capture or encoder stopped");
      }
    } catch (error) {
      if (!shutdown.signal.aborted) {
        const reason = error instanceof Error ? error.message : String(error);
        console.error(`${tag(target)} ${reason}`);
      }
    } finally {
      clearInterval(formatTimer);
      shutdown.signal.removeEventListener("abort", stopCapture);
      await setReady(target, false);
      stopCapture();
      await output?.close();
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
