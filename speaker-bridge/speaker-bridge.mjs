import { spawn } from "node:child_process";
import { readFile, rm, writeFile } from "node:fs/promises";
import { setTimeout as sleep } from "node:timers/promises";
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

const credentialsPath = "/config/ufp.json";
const cameraName = process.env.PROTECT_CAMERA;
const monitor = process.env.TALKBACK_OUTPUT_MONITOR ?? "lva_out.monitor";
const pulseServer = process.env.PULSE_SERVER ?? "unix:/run/pulse/native";
const readinessPath = "/tmp/talkback-ready";
const bitrateKbps = 64;
// Where Protect accepts talkback audio. The address the bridge is given for a
// session carries a token, so only this path is ever logged.
const talkbackEndpoint = "/proxy/protect/api/ws/talkback";
const shutdown = new AbortController();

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

// Sends one camera's encoded audio to Protect. A talkback session is opened
// when sound starts and closed shortly after it stops (see playback.mjs), and
// every playback is logged with its level and what was sent, so the log shows
// when the camera spoke, how loud the audio was and whether it left the bridge.
// The monitor of an idle sink is digital silence.
function talkbackOutput(camera) {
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
          `[speaker-bridge] talkback session to "${camera.name}" closed after ` +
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
            `[speaker-bridge] talkback session to "${camera.name}" failed ` +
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
          `[speaker-bridge] playing on "${camera.name}" (from ${monitor})`,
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
          `[speaker-bridge] finished playing on "${camera.name}" after ` +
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

if (!cameraName) {
  throw new Error("Set PROTECT_CAMERA to the exact camera name in .env");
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
    await rm(readinessPath, { force: true });
    await using client = await ProtectClient.connect({
      host: controller,
      username: credentials.username,
      password: credentials.password,
      verifyTls: credentials.verifyTls ?? false,
      signal: shutdown.signal,
    });

    const camera = client.cameras.find(
      (candidate) => candidate.name.toLowerCase() === cameraName.toLowerCase(),
    );

    if (!camera) {
      throw new Error(`Camera "${cameraName}" was not found in UniFi Protect`);
    }

    if (!camera.config.featureFlags.hasSpeaker) {
      throw new Error(`Camera "${camera.name}" does not report speaker support`);
    }

    const expected = camera.config.talkbackSettings;
    const { channels, samplingRate } = expected;
    const format = describeFormat(expected, bitrateKbps);
    const encoderFormat = formatKey(expected);
    console.log(
      `[speaker-bridge] connected to "${camera.name}"; sending ` +
        `${format.sending} (the camera asks for ${format.asked}) to the ` +
        `controller's talkback WebSocket ${talkbackEndpoint}`,
    );
    if (!format.codecMatches) {
      console.error(
        `[speaker-bridge] WARNING: "${camera.name}" asks for a codec this ` +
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
      "[speaker-bridge] talkback test session opened in " +
        `${Date.now() - testStarted} ms; a session is opened for each playback`,
    );

    parec = spawn(
      "parec",
      [
        "--device",
        monitor,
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

    const capture = talkbackOutput(camera);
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

    await writeFile(readinessPath, "");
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
      console.error(
        `[speaker-bridge] ${error instanceof Error ? error.message : String(error)}`,
      );
    }
  } finally {
    clearInterval(formatTimer);
    shutdown.signal.removeEventListener("abort", stopCapture);
    await rm(readinessPath, { force: true });
    stopCapture();
    await output?.close();
  }

  if (!shutdown.signal.aborted) {
    console.log("[speaker-bridge] reconnecting in 3 seconds");
    await sleep(3000);
  }
}
