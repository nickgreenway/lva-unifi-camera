# BUILD: multiple cameras with "closest camera answers" arbitration

Status: **steps 1 to 5 of the plan are implemented. Arbitration has been run
on two real AI 360s: five of five wake-ups produced exactly one pipeline run,
each on the correct camera. Still unconfirmed on real hardware: the
conversation rule (not conclusively exercised), the listening watchdog, and
the person-detection tie-break, which is unit-tested but has never talked to a
real Protect controller.**

Goal: one instance of this project runs N UniFi Protect cameras. Each camera is
its own Assist satellite in Home Assistant. When several cameras hear the same
wake word, only the best-positioned one starts the pipeline and answers. A
single-camera configuration keeps working unchanged.

Reference test setup: two UniFi AI 360 ceiling cameras in adjoining open-plan
rooms (both hear every utterance), wake word "Hey Jarvis".

Contents:

1. [Current architecture](#1-current-architecture)
2. [Constraints that shape the design](#2-constraints-that-shape-the-design)
3. [Proposed design](#3-proposed-design)
4. [Open questions](#4-open-questions)
5. [Step-by-step plan](#5-step-by-step-plan)
6. [Test plan for the arbitration logic](#6-test-plan-for-the-arbitration-logic)

---

## 1. Current architecture

### 1.1 What this repository is

The repository contains no voice logic. It is glue around the stock
[Linux Voice Assistant](https://github.com/OHF-Voice/linux-voice-assistant)
(LVA) image: two audio bridges and the scripts that start them.

```text
camera mic --RTSP(S)--> ffmpeg --> FIFO --> PulseAudio source "camera_mic"
                                                   |
                                    LVA (stock image, one process)
                                    wake word -> ESPHome API :6053 -> Home Assistant
                                                   |
                         mpv --> PulseAudio null sink "lva_out"
                                                   |
        parec lva_out.monitor --> ffmpeg (AAC/ADTS) --> Protect talkback --> camera speaker
```

| Piece | Standalone Docker | HA app (add-on) |
|---|---|---|
| Mic bridge | `audio-bridge/entrypoint.sh` (own container) | `rootfs/usr/local/bin/audio-bridge.sh` |
| LVA | `ghcr.io/ohf-voice/linux-voice-assistant:latest` | same image, pinned (`1.1.15` upstream, `1.1.18` on this branch), as the base layer |
| Speaker bridge | `speaker-bridge/speaker-bridge.mjs` (own container) | `rootfs/opt/unifi-camera-voice/speaker-bridge.mjs` |
| Supervisor | `docker-compose.yml` + `start.sh` | `rootfs/usr/local/bin/run-addon.sh` (one container, three processes) |
| Config | `.env` + `ufp.json` | `/data/options.json` (schema in `config.yaml`) |

The two bridge scripts exist twice (standalone and add-on) and have already
drifted slightly. Everything is hard-wired for exactly one camera: one FIFO,
one source, one sink, one LVA process, one talkback session, ports 6053/6055.

### 1.2 How LVA behaves (read from the 1.1.15 and 1.1.18 source)

These are the facts the design depends on.

- **One process is one satellite.** One `ServerState`, one microphone, one
  ESPHome server, one device identity.
- **Identity comes from the MAC address.** Device name is `lva-<mac>`; the
  friendly name is `CLIENT_NAME`. The add-on persists a MAC in
  `/data/lva/device-mac`. Upstream forces it on LVA 1.1.15 through a
  `sitecustomize.py` that monkeypatches `getmac`. LVA 1.1.17 added a real
  `--mac-address` / `MAC_ADDRESS` option "to run several instances on one
  machine", which this branch now uses instead.
- **Wake word runs in an audio thread** (`process_audio`). On detection it
  calls `VoiceSatelliteProtocol.wakeup(wake_word)`. With
  `LISTEN_DURING_WAKE_SOUND=1` (this project's default) that immediately plays
  the chime and sends `VoiceAssistantRequest(start=True, wake_word_phrase=...)`.
- **There is no veto point and no score.** `wakeup()` receives only the model
  object. The peripheral WebSocket API (port 6055) emits `wake_word_detected`
  after the pipeline has already started, and its only start command
  (`start_listening`) plays a different chime first and sends an empty wake
  phrase.
- **Confidence is recoverable.** `MicroWakeWord` keeps the sliding window of
  probabilities in `_probabilities`; the detection value is its mean. For
  `hey_jarvis` the cutoff is 0.97, so confidence only spans 0.97 to 1.00.
  openWakeWord models do not retain the value.
- **Self-trigger guard is per process.** `_pipeline_active` blocks new wake
  words on that satellite from wake until its own TTS playback ends. Other
  processes know nothing about it.
- **Follow-up conversations are supported upstream.** LVA advertises
  `START_CONVERSATION`, honours `continue_conversation` from the intent stage
  and `start_conversation` on announcements, and reopens the mic
  `CONTINUE_CONVERSATION_DELAY` seconds (default 0.5) after TTS playback ends.
  This project never sets that delay. See 3.7 for why 0.5 s is too short on a
  camera.

### 1.3 Home Assistant's own de-duplication

`assist_pipeline` keeps the last wake time per wake-word **phrase**, globally,
with a 2 second cooldown (`WAKE_WORD_COOLDOWN`). The first satellite to send a
request for a phrase wins; any other satellite inside 2 s gets the error
`duplicate_wake_up_detected`. It is first-come, not best-placed, and it only
sees requests that satellites actually send.

### 1.4 Latency and echo, as documented upstream

- RTSP microphone audio arrives roughly 1 to 2 s late.
- Protect talkback adds roughly another 1 to 2 s on the way out.
- No acoustic echo cancellation: a camera hears its own speaker, and in an
  open-plan space it also hears the other camera's speaker.

### 1.5 Tooling that exists today

- `./test-addon.sh`: builds the add-on image and runs a Docker smoke test
  (three processes start, password never appears in logs, device name survives
  a restart). `--run options.json` runs it against real hardware.
- `./start.sh --check`: validates standalone configuration.
- CI (`.github/workflows/lint.yaml`): add-on linter, plus
  `scripts/check-addon-version.py`, which fails any change merged to `main`
  that does not raise `version` in `unifi-camera-voice/config.yaml`.
- No unit tests upstream, because there has been no logic to test. This
  branch adds `tests/` (pytest).

Found while testing: when a stream cannot be opened, ffmpeg prints the full
RTSP URL into the log, although the README says the URL is never printed. The
add-on's microphone bridge on this branch now redacts it and the smoke test
checks for it. The standalone `audio-bridge/entrypoint.sh` still has the leak.

---

## 2. Constraints that shape the design

1. **Arbitration must happen before the request reaches HA.** HA's
   de-duplication is first-come, so by the time HA sees two requests the wrong
   camera may already have won. Losers must send nothing.
2. **Stream latency differs per camera and is large compared with 250 ms.**
   Two cameras hearing the same utterance can deliver it hundreds of
   milliseconds apart. The window, the handling of late arrivals, and the
   default values all have to be driven by a measurement (step 0).
3. **Wake confidence barely discriminates** (0.97 to 1.00 for `hey_jarvis`).
   Speech energy has to carry most of the decision, with confidence as a
   small correction.
4. **Energy only means distance if the cameras do not level it.** If the
   camera firmware applies automatic gain control to the microphone, RMS
   differences between a near and a far camera shrink. This is the biggest
   technical risk and is also measured in step 0.
5. **Echo crosses cameras.** Camera B hears camera A's reply 2 to 4 s after
   A's LVA thinks it finished speaking. A per-process guard is not enough.
6. **Upstream-friendly.** Single-camera behaviour, config keys, device
   identity and ports must not change. New code should be small, tested, and
   separable into reviewable commits.

---

## 3. Proposed design

### 3.1 Decision: N stock LVA processes, one arbiter, a small hook

Run one unmodified LVA process per camera inside the existing all-in-one
image, add one small arbiter process, and gate each LVA's `wakeup()` through
the arbiter from a `sitecustomize.py` on LVA's Python path, the mechanism
upstream used for its MAC patch.

```text
                         one container
 ┌──────────────────────────────────────────────────────────────────┐
 │ PulseAudio (1)   sources: ucv_camera_N_mic, sinks: ucv_camera_N_out│
 │ ffmpeg RTSP reader (N)  ── one per camera, own reconnect loop    │
 │ LVA (N)  ── own MAC, port, preferences, source, sink             │
 │    └─ ucv.lva_hook: score + "may I wake?" ──┐                    │
 │ arbiter (1)  ── Unix socket, pure decision core  <───┤           │
 │ speaker-bridge (1 Node process)                      │           │
 │    ├─ a talkback session per playback, per camera    │           │
 │    └─ person-detect events ── presence ──────────────┘           │
 └──────────────────────────────────────────────────────────────────┘
```

Alternatives considered:

| Option | Verdict |
|---|---|
| **A. Hook stock LVA via `sitecustomize` (chosen)** | Smallest change. Reuses a mechanism upstream already relied on. Touches four LVA internals (listed in 3.5), all present in 1.1.15 and 1.1.18. Fails open if any is missing. |
| B. Detect wake words ourselves and trigger LVA with the peripheral `start_listening` command | Uses only public APIs, but loses the wake phrase (so HA picks the default pipeline and skips its duplicate check), waits for a chime before streaming, and takes wake-word selection away from the HA UI. Rejected. |
| C. Add a proper "wake gate" extension point to LVA upstream | The right long-term home. Worth proposing to OHF-Voice once this works, at which point the hook shrinks to a few lines. Not a prerequisite. |
| D. One Python process importing LVA and running N satellites | Would re-implement LVA's 800-line `main()`. Far more coupling than A. Rejected. |

### 3.2 Config schema

Configuration is flat: every option is a plain field, so the Home Assistant
form needs no YAML. (The first implementation used a `cameras` list of
objects, which Home Assistant renders as a YAML editor. It was replaced after
review.) Cameras are entered in numbered slots.

```yaml
# Camera 1: the existing single-camera keys, unchanged
rtsp_url: "rtsps://PROTECT_CONTROLLER:7441/STREAM_ID_1?enableSrtp"
protect_camera: "Camera Name 1"      # exact Protect display name
client_name: unifi-camera-satellite   # satellite name in Home Assistant

# Camera 2 (shown in the form; empty means "no second camera")
camera_2_rtsp_url: "rtsps://PROTECT_CONTROLLER:7441/STREAM_ID_2?enableSrtp"
camera_2_protect_camera: "Camera Name 2"
camera_2_name: ""                     # empty: use the Protect name

# Cameras 3 and 4: same three keys, hidden until "show unused optional
# configuration options" is switched on

# Shared (unchanged)
protect_controller: "PROTECT_CONTROLLER"
protect_username: "LOCAL_USERNAME"
protect_password: "LOCAL_PASSWORD"
verify_tls: false
mic_rate: 16000
debug_logging: false

# Advanced, all optional and hidden by default
wake_model: hey_jarvis                # initial wake word for new satellites
camera_2_group: downstairs            # per slot; cameras compete inside a group
camera_2_gain_offset_db: 0.0          # per slot; calibration for the energy term
arbitration_enabled: true             # default: true when 2+ cameras share a group
arbitration_window_ms: 250            # wait after the first detection
arbitration_tie_margin_db: 3.0        # scores closer than this are a tie
arbitration_confidence_weight_db: 2.0 # how much full confidence is worth, in dB
arbitration_energy_window_ms: 1000    # audio before the detection used for RMS
arbitration_echo_tail_ms: 3000        # keep the group quiet this long after a reply
arbitration_presence: protect         # tie-break source: protect | none
arbitration_presence_hold_s: 10       # a person seen this recently counts as present
arbitration_log_decisions: true       # one log line per decision, for calibration
```

Rules, implemented once in `ucv/config.py` and unit tested:

- A slot is in use when its RTSP URL or Protect name is filled in. Filling in
  only one of the two is a startup error that names the slot.
- Only slot 1 in use: the historical names (`camera_mic`, `lva_out`), port,
  MAC file and preferences path. No arbiter, no hook. Behaviour is identical
  to upstream. No existing option key changes type or meaning.
- Any other combination: every camera gets `ucv_camera_N_mic` /
  `ucv_camera_N_out`. Slots may be skipped.
- With several cameras, a satellite without a name of its own (or camera 1
  left at the default `unifi-camera-satellite`) takes its Protect name.
- The same RTSP URL, Protect camera or satellite name in two slots is a
  startup error: it is almost always a paste mistake.
- Error messages name the slot and never echo a value. Secrets are never
  logged; the smoke test asserts it.

### 3.3 Process and task model

`run-addon.sh` stays the supervisor. It calls `ucv.config` once to turn
`options.json` into a normalised `/run/ucv/cameras.json`, then starts:

| Process | Count | Notes |
|---|---|---|
| PulseAudio | 1 | One `module-pipe-source` and one `module-null-sink` per camera. Names are exact and non-overlapping (`ucv_camera_N_mic`, `ucv_camera_N_out`) because LVA's `soundcard` library falls back to fuzzy name matching. |
| ffmpeg RTSP reader | N | Same command as today, one reconnect loop per camera. One camera dropping does not disturb the others. |
| Arbiter | 0 or 1 | Only when arbitration is enabled. Python standard library only. |
| LVA | N | Stock entrypoint, per-process environment (see 3.4). |
| Speaker bridge | 1 | One process, one independent loop per camera holding `Protect login -> parec -> ffmpeg`, exactly the single-camera loop repeated, and opening a talkback session for each playback (see 3.8, "Silent talkback"). A camera that is offline or misnamed never interrupts another. Step 5 moves these onto one shared login together with the `client.events()` loop for presence. |

Failure policy stays as it is: if a required process exits, the container
exits and the supervisor restarts it. Per-camera network problems (RTSP down,
talkback refused) retry forever inside their own loop and do not exit.

Standalone Docker: the three-container `docker-compose.yml` stays single
camera and untouched. Multi-camera is an add-on feature only. That avoids
implementing it twice in two diverging sets of scripts; a standalone runner
for the all-in-one image can be added later if someone needs it.

### 3.4 HA device identity per camera

Each camera is a separate ESPHome device, added in HA with the host address
and that camera's port.

| Property | Rule |
|---|---|
| MAC | Camera 1 uses `/data/lva/device-mac`, the file a single-camera install has always used. Cameras 2 to 4 each get a locally administered address (`02:xx:xx:xx:xx:xx`), generated once and stored in `/data/lva/cameras/camera_N/identity.json`. |
| Device name | `lva-<mac>` (LVA's rule), therefore unique and stable. |
| Friendly name | The camera's `name`. |
| ESPHome port | Fixed by slot: 6053, 6063, 6073, 6083. `config.yaml` publishes these four, which is why the first version supports four cameras. The add-on log prints each camera's port at start. |
| Peripheral API | Camera 1 keeps 6055 as today. Others bind to loopback on their ESPHome port + 2 and are not published (the API is unauthenticated). |
| Preferences | Camera 1 keeps the existing `/data/lva/configuration/preferences.json`; cameras 2 to 4 use `/data/lva/cameras/camera_N/preferences.json`. Wake word, sensitivity, volume and mute are per satellite, as HA expects. Downloaded wake-word models and custom sounds stay shared. |
| Area | Assigned on the device in HA, once. HA stores it against the device, which is keyed by the stable MAC. |
| Assistant and wake word | Chosen per satellite in HA, as today. `wake_model` only sets the initial default. |

No migration is needed when a second camera is added: camera 1 reads the same
identity and preferences files with or without other slots in use, so it stays
the same HA device with its area, assistant and automations. An identity
belongs to a slot, not to a URL, so a camera's details should stay in the slot
they were first entered in.

Identity delivery: the pinned LVA is now 1.1.18, whose native `MAC_ADDRESS`
option carries the persisted address. The `getmac` monkeypatch in
`sitecustomize.py` is no longer needed for identity.

### 3.5 Arbitration flow

#### The hook (inside each LVA process)

`ucv/lva_hook.py`. `sitecustomize.py` arms it in LVA processes that have a
`UCV_CAMERA_ID`; it installs itself when LVA imports its satellite module
(a meta-path finder, so nothing of LVA is imported early). LVA internals it
touches:

| Internal | Use |
|---|---|
| `VoiceSatelliteProtocol.wakeup` | Wrapped. Sends a detection to the arbiter and returns immediately; the original runs later, only on a grant. Never blocks the audio thread. |
| `VoiceSatelliteProtocol.handle_audio` | Wrapped, read-only. Keeps per-chunk sample counts and sums of squares for the last `energy_window_ms`, plus the raw chunks since a pending detection (for pre-roll, see below). |
| `VoiceSatelliteProtocol._emit` | Wrapped, read-only. Forwards `listening`, `thinking`, `speaking` and `idle` to the arbiter so it knows when a camera is busy, and logs each playback (chime, reply, timer) with its camera and sink. |
| `VoiceSatelliteProtocol.handle_voice_event` | Wrapped, read-only. Any pipeline event from HA counts as progress for the listening watchdog. |
| `MicroWakeWord._probabilities`, `.probability_cutoff` | Read at detection time for the confidence value. |
| `_is_streaming_audio`, `_continue_conversation`, `_tts_finished()`, `send_messages()`, `VoiceAssistantRequest`, `VoiceAssistantAudio` | Used only to flush pre-roll on a grant and to reset a stuck pipeline. |
| `MpvMediaPlayer.play`, `LibMpvPlayer.play` (and its `_mpv` handle) | Wrapped by `ucv/media.py`: files after the first in a list are fetched ahead and played from local copies; mpv's youtube-dl retry is switched off. |

At install the hook checks that the methods exist. If not, or if the arbiter
cannot be reached, or if it does not answer within `window_ms + 500 ms`, the
hook **fails open**: it logs a warning and LVA behaves exactly like stock.
The cameras then answer independently and HA's first-come de-duplication is
the safety net. Every wrapper also falls back to the original method if the
hook's own code raises. Arbitration can degrade; the assistant cannot go deaf.

A single-camera install does not load the hook at all unless
`listening_timeout_s` is set.

#### Listening watchdog

Found in the field: a stalled speech-to-text call left a satellite in
"listening" for more than six minutes. LVA's own `stop()` does not clear that
state (it leaves audio streaming on). The hook therefore tracks the time since
the assistant entered "listening" or last received any pipeline event from HA.
After `listening_timeout_s` (default 15 with several cameras) it stops
streaming, sends HA `VoiceAssistantRequest(start=False)` so a late reply is not
spoken, and runs LVA's own end-of-run clean-up, which reports idle and so also
releases the group floor.

#### Playback routing

Each LVA plays into its own null sink and the speaker bridge sends that sink's
monitor to that camera's talkback session, so routing is fixed by
construction. Two log lines make it observable: the hook logs what an
assistant plays and into which sink, and the speaker bridge logs when sound
actually starts and stops flowing to a named Protect camera.

#### Score

```text
conf_norm = clamp((p - cutoff) / (1 - cutoff), 0, 1)     # 0 when unavailable
score_db  = rms_dbfs + gain_offset_db + confidence_weight_db * conf_norm
```

- `rms_dbfs`: RMS of the `energy_window_ms` of audio ending at the detection,
  in dB relative to full scale.
- `gain_offset_db`: per-camera calibration.
- Confidence is rescaled from the cutoff upward, so it means the same at any
  sensitivity setting. Its default weight is 2 dB, deliberately below the tie
  margin: on real cameras confidence did not track distance (section 3.8), so
  it may nudge a near-tie but can never outvote a clear difference in level.
  The original default was 6 dB.
- Everything is in dB, so `tie_margin_db` and the calibration offset have an
  obvious meaning and decisions are easy to read in logs.
- LVA's "Mic Auto Gain" must stay at 0 on arbitrated cameras (it would level
  the energy term). "Mic Volume" scales the samples and is therefore part of
  the calibration.

#### Protocol

Newline-delimited JSON over a Unix socket in `/run/ucv/`. The arbiter
timestamps messages on receipt with its own monotonic clock; clients send no
timestamps.

```text
hook    -> {"type":"hello","camera":"camera_2"}
hook    -> {"type":"detection","camera":"camera_2","seq":17,"phrase":"Hey Jarvis",
            "confidence":0.991,"cutoff":0.97,"rms_dbfs":-31.2}
arbiter -> {"type":"decision","seq":17,"grant":false,"reason":"lost",
            "winner":"camera_1","scores":{"camera_1":-24.1,"camera_2":-27.6}}
hook    -> {"type":"state","camera":"camera_2","state":"idle"}
bridge  -> {"type":"presence","camera":"camera_2","person":true}
```

#### State machine (per group)

```text
            first detection
   IDLE ─────────────────────> COLLECTING ── window_ms elapsed, or every
     ^                             │           connected camera has reported
     │                             v
     │                          decide: grant one, deny the rest
     │                             │
     │   winner idle + echo_tail   v
     └──────────────────────── BUSY  (every detection in the group is denied)
```

- **IDLE.** A detection opens a window for its wake phrase and starts the
  timer.
- **COLLECTING.** Further detections join. A repeat from the same camera
  keeps its best score. The window closes early as soon as every connected
  camera in the group has reported, so the common case (both cameras heard
  it) does not pay the full wait.
- **Decide.** Highest `score_db` wins. If the top two are within
  `tie_margin_db`: the one whose camera currently sees a person wins; if that
  does not separate them, the higher score; then the earlier arrival; then
  list order. The result is deterministic.
- **BUSY.** The winner holds the floor until its hook reports `idle`. If it
  spoke, the group then stays quiet for a further `echo_tail_ms`. Detections
  from any camera in the group are denied meanwhile. This covers any camera
  triggering on the reply audio, and follow-up turns.
- **Duplicate window.** For 2 s after a decision (the same value as HA's
  cooldown) any further detection of that phrase in the group is denied as a
  duplicate. This is what catches a slower stream's late copy of the same
  utterance, even when the winner's pipeline ended at once.
- **The floor cannot get stuck.** It is released if the winner disconnects,
  if a granted camera reports nothing within 2 s (its LVA ignored the wake,
  for example because it is muted), and after a hard timeout without any
  report, so a crashed process cannot silence the group.
- A camera that starts speaking without a wake word (an announcement) puts
  its group into BUSY for the same duration.
- Groups are independent. Windows are per (group, phrase); the floor is per
  group.

Only the winner plays the chime and sends `VoiceAssistantRequest`. Losers do
nothing audible and are immediately listening again.

#### Pre-roll

Two gaps sit between the end of the wake word and the first audio stock LVA
would send, and a command spoken straight after the wake word falls into them:

1. **Detector lag.** microWakeWord averages its last 5 outputs, 30 ms apart,
   so it cannot fire until at least 150 ms after the wake word; in practice a
   little more. Stock LVA sends nothing from before the detection.
2. **Decision time.** Usually the 22 to 108 ms it takes the other camera to
   report; at most the window.

The hook keeps a rolling 1.5 s of audio per camera. On a wake-up it sends the
audio from the estimated end of the wake word (the detection time minus the
detector's minimum lag, 150 ms for the bundled models), then whatever arrived
while deciding, then the live stream, in that order. Losers send nothing. This
applies whenever the hook is loaded, including when arbitration is off or has
failed open. Each run logs the detection time, the estimated end of the wake
word, the stream start, how far after the wake word's end the pre-roll starts,
and the milliseconds sent.

Nothing from before the wake word's end is ever sent. The first version sent a
fixed 400 ms from before the detection, which reached about 300 ms back into
the wake word. Home Assistant's voice-activity detection took that tail for
the start of the request, read the speaker's natural pause as its end, and
passed only "...vis" to speech-to-text, which failed. `preroll_ms` is now only
an upper limit. A wake-word engine that does not expose its timing gets no
audio from before the detection.

Neither the echo guard nor the floor ever gates audio. They only decide
whether a wake word may start a run.

#### Compatibility with HA's `duplicate_wake_up_detected`

- HA sees at most one request per utterance from the cameras, carrying the
  normal wake phrase, so its cooldown bookkeeping stays correct.
- If a different satellite (for example a Voice PE in the same room) got
  there first, HA returns `duplicate_wake_up_detected` to our winner. LVA
  already handles that and returns to idle; the hook reports `idle` and the
  floor is released. Nothing extra is needed.
- A real limit, inherited from upstream: camera audio is 1 to 2 s late, so a
  camera request can arrive after HA's 2 s cooldown has expired and both
  devices answer. The window adds at most 250 ms to that. See open
  question 4.

### 3.6 Tie-break: Protect smart-detect events (proposed) vs HA binary sensors

Proposal: **Protect events, read from the session the speaker bridge already
holds.**

| | Protect events | HA binary sensors |
|---|---|---|
| Extra configuration | None. The Protect login already exists. | HA URL and token (standalone), or `homeassistant_api` permission (add-on), plus an entity per camera. |
| Works standalone and as add-on | Yes | Needs two code paths. |
| Latency | Direct from the controller. | Protect, then the HA integration, then our poll or subscription. |
| Other sensor types (mmWave, PIR) | No | Yes |

The pinned `unifi-protect` library exposes `client.events()` with
`kind: "smartDetect"`, `cameraId` and `objectTypes`. The bridge maps
`cameraId` to our camera `id` and reports person presence to the arbiter. A
camera counts as "sees a person" if a person event is active or ended within
`presence_hold_s`.

The arbiter takes presence as plain input, so an HA-sensor provider can be
added later without touching the decision logic.

Caveat for 360 cameras in open-plan rooms: each one may see people standing
in the other room. Protect smart-detection zones should be drawn so each
camera only reports its own room, otherwise the tie-break never separates
them (it then falls through to raw score, which is harmless).

### 3.7 Echo, talkback latency and follow-ups

| Problem | Handling |
|---|---|
| Camera hears its own reply | LVA's `_pipeline_active` covers playback. The arbiter's `echo_tail_ms` covers the 2 to 4 s after playback during which the speaker and the delayed mic stream are still carrying the reply. |
| Other camera hears the reply | Group floor (BUSY) plus the same tail. |
| Late copy of the same utterance from a slower stream | Arrives during BUSY and is denied. |
| Follow-up question clipped or polluted by the reply's tail | Expose `continue_conversation_delay` and default it to about 3 s in multi-camera mode instead of LVA's 0.5 s. The follow-up reopens on the camera that answered, with no wake word, so it needs no arbitration; the floor simply stays held. |
| "Stop" during a reply | Unchanged. LVA only arms the stop word on the satellite that is speaking. |

Follow-ups therefore work with upstream today, with the caveat that 0.5 s is
too short for a camera. Tuning the delay is in the plan; nothing new has to be
built for them.

### 3.8 What the first two-camera test showed

Two AI 360s in adjoining open-plan rooms, both running as satellites on the
fork before arbitration was wired in:

- The wake-word cutoff had to be lowered from the model's 0.97 to 0.80 for
  ceiling microphones. Confidence therefore spans a fifth of the scale, not
  3 percent, and carries more information than section 1.2 assumed.
- One camera was in a follow-up turn (its reply had ended in a question) and
  captured "Hey Jarvis, turn on the TV" as speech. The other camera woke on
  that same "Hey Jarvis" and ran its own pipeline. Both executed the command.
  HA's duplicate check could not help: the first camera produced no new wake
  event. This is the case the group floor exists for, and it is now a named
  test.
- A stalled speech-to-text call left a satellite listening for over six
  minutes. Hence the watchdog.

Arbitration on the same two cameras (build 0.1.7), five wake-ups:

- Five of five produced exactly one pipeline run, on the correct camera.
- The two streams delivered the same wake word 22 to 108 ms apart. The 250 ms
  window has headroom. It has been left at 250 ms: a window closes as soon as
  every connected camera has reported, so when both cameras hear the wake word
  the wait is already just that 22 to 108 ms. The full window is only paid
  when a single camera hears it, and shortening it buys about 100 ms there at
  the cost of occasionally deciding before the slower stream arrives.
- Level is the right signal, and the cameras do not flatten it: near and far
  differed by about 19 dB (-22.0 against -40.8 dBFS). Directly under each
  camera, levels were similar (-17 to -21 dBFS), so no per-camera offset is
  needed.
- Detector confidence did not track distance. In one case the far camera
  reported 0.92 and the near one 0.83. The confidence weight default was
  lowered from 6 dB to 2 dB as a result.
- Standing midway, the cameras were 2.1 dB and 3.8 dB apart. One fell inside
  the 3 dB tie margin, which is the case the person-detection tie-break is
  for.
- The conversation rule was not conclusively exercised and needs a deliberate
  retest. A follow-up turn without a wake word did work: the answering camera
  handled "No" in the same conversation and the other stayed quiet.
- The first word after the wake word was clipped: "Hey Jarvis, turn on the TV"
  reached speech-to-text as "on the TV". Cause: the detector-lag gap described
  under Pre-roll, which the first implementation did not cover (it only kept
  audio from the detection onward). Fixed by the rolling pre-roll.
- HA reported voice activity starting 1.8 to 2.0 s into the stream on every
  run. Not yet explained with certainty. The regularity suggests a fixed
  system delay rather than the speaker's timing; the likeliest candidate is
  the wake chime coming back through the microphone after the talkback and
  RTSP delays. If so, a long command is overlapped by the chime about 2 s in.
  To check: compare a run with the chime silenced.

Announcements made of two files (build 0.1.8):

- `assist_satellite.start_conversation` sent a chime URL and a spoken-message
  URL. The chime played; the message failed with "[ytdl_hook] youtube-dl
  failed: not found or not enough permissions"; the assistant then opened the
  microphone on silence.
- Reproduced in the image against the pinned LVA player. Two plain files, a
  slow chunked stream and a tokenised URL all play in sequence, so LVA's
  sequencing is sound. That exact message appears only when the second URL is
  a well-formed `http(s)` address and the server answers with an error status
  or an empty body: mpv then retries through youtube-dl, which is not
  installed, and that message overwrites the real one. A relative path or a
  `media-source://` id produces different errors.
- So the message URL was valid and Home Assistant refused or emptied the
  request. The one difference from a chime-less announcement, which works, is
  timing: LVA asks for the second file only after the first has played, about
  2.5 s later. Why Home Assistant fails the later request is not established.
- Fix (`ucv/media.py`): when a list of files arrives, fetch the later ones
  immediately in the background and give the player local copies; log the
  exact URLs and the HTTP result; fall back to the URL if a fetch fails or is
  late; switch off mpv's youtube-dl retry so real errors are visible. If Home
  Assistant refuses even the immediate request, the log now says so plainly.

Silent talkback (builds 0.1.7 to 0.1.10):

- Symptom: neither the wake chime nor replies were audible on either camera,
  while the log showed every playback reaching the bridge and no error.
  Home Assistant's own Protect integration could still play through the same
  speaker at the same time.
- What was ruled out. The talkback path in the bridge was unchanged since the
  build that was heard; the only bridge change in between was the separate
  person-detection connection. Nothing lowers the level: ducking only touches
  the music player, replies use the announcement player, and the echo guard
  only withholds wake-ups. The older single-camera add-on was stopped. Home
  Assistant's camera speaker entity was not used until two hours after the
  silence began. Media that failed to download ("youtube-dl failed") never
  reached the bridge and is a separate matter.
- What the timeline shows. Every playback known to have been heard happened
  within about five minutes of the bridge opening its talkback session (the
  last one 4.5 minutes after). Every playback reported silent came later in
  the life of a session (7.7 minutes or more).
- Conclusion, inferred and not proven: a talkback session held open stops
  producing sound after a few minutes while the WebSocket stays up and keeps
  accepting audio. The library documents the channel as write-only with no
  acknowledgements, so the bridge cannot tell. Protect's own clients open a
  session per use.
- Fix: the bridge keeps its Protect login, capture and encoder running, but
  opens a talkback session when sound starts and closes it 8 s after the last
  sound, so a chime, a reply and a follow-up share one. Frames produced while
  the session connects are queued and sent once it is up. A session carrying
  sound for more than two minutes is replaced. Talkback is tested once at
  start so a permission problem still shows immediately.
- To confirm on hardware: restart the add-on, check a reply is heard at once
  and again after ten minutes. If it is silent again, the per-playback log
  now separates the cases: level too low, nothing sent, or sent and not
  played (which would point at the format the camera asks for, logged at
  start, or at the camera itself).
- Also found: the encoder read about five seconds of input before producing
  anything, so a sound in the first seconds after a start arrived late and in
  one burst. Fixed with `-probesize 32 -analyzeduration 0`.
- The kitchen camera reported 24000 Hz at one start and 22050 Hz at the
  others. The bridge now restarts its encoder if the format changes while it
  runs.

The wake chime in the speech-to-text stream:

- With nothing said after the wake word, Home Assistant sent the chime (as
  picked up by the camera microphone) or room noise to speech-to-text, and
  Whisper returned invented text such as "Okay." and "What?".
- The add-on cannot remove the chime from the microphone stream: that would
  mean gating audio of a run that is going ahead, which would also cut the
  start of a command spoken over it.
- Measured against the Whisper service with the assistant's own chime file:
  without a voice-activity filter, a chime-only clip gave "." and a
  noise-only clip gave "Thank you."; with `--vad-filter` both gave nothing,
  and a command with the chime on top was transcribed unchanged. The filter
  belongs in the speech-to-text service, not here.

### 3.8 File layout

```text
unifi-camera-voice/rootfs/opt/unifi-camera-voice/python/
  sitecustomize.py        loads ucv.lva_hook when arbitration is enabled (step 4)
  ucv/config.py           options.json -> normalised cameras        (pure, tested)
  ucv/identity.py         stable MAC and port per camera slot       (tested)
  ucv/prepare.py          what run-addon.sh calls: validate, write runtime files
  ucv/scoring.py          RMS, dBFS, score formula                  (pure, tested)
  ucv/arbitration.py      state machine with injected clock         (pure, tested)
  ucv/arbiter.py          asyncio Unix-socket daemon around the core
  ucv/lva_hook.py         the LVA wrapper described in 3.5
  ucv/media.py            fetch-ahead for multi-file announcements  (tested)
tests/
  test_config.py  test_identity.py  test_scoring.py  test_arbitration.py
  test_arbiter_service.py  test_lva_hook.py
  container/arbitration_probe.py   run inside the image by ./test-addon.sh
  container/playlist_probe.py      likewise: two-file announcement on the real player
  container/talkback_probe.mjs     likewise: the real speaker bridge against a stand-in Protect
  js/presence.test.mjs  js/playback.test.mjs   node --test tests/js/
```

Pure modules use the standard library only, so the tests run on any machine
with `python3 -m pytest tests/` and no Docker. CI gains one job for them.

---

## 4. Open questions

Decided in review:

| # | Question | Decision |
|---|---|---|
| 1 | Where does this run? | As a Home Assistant add-on. Multi-camera is built for the add-on only. |
| 2 | Hook stock LVA, or maintain a modified copy? | Hook it (option A). The hook is small and falls back to stock behaviour if a future LVA no longer fits. A proper extension point can be proposed to OHF-Voice later. |
| 3 | Bump the pinned LVA from 1.1.15 to 1.1.18? | Yes. Done as its own commit, verified by the smoke test. |
| 4 | Other Assist satellites within earshot? | None, so HA's cooldown only ever sees the cameras. |
| 5 | Presence source? | Protect smart-detect events, with detection zones drawn per room. |
| 6 | Camera limit? | Four in the first version. |
| 7 | How are cameras entered? | Plain fields per camera on the Configuration tab. No YAML. |
| 8 | What if a camera is already in a conversation? | It keeps it. Every other camera in the group ignores the wake word until it is idle, including follow-up turns. |
| 9 | Stuck in "listening"? | Reset after `listening_timeout_s` (default 15 s) without pipeline progress. |
| 10 | How much should confidence count? | Little: 2 dB by default, below the tie margin. Level decides. |
| 11 | First word after the wake word lost? | Send the audio from the wake word's estimated end onward ahead of the stream, and nothing earlier. `preroll_ms` caps it. |

Answered or still open, by measurement:

7. **Does the AI 360 work at all with this stack?** Answered: yes. One AI 360
   was run on the unmodified upstream add-on (single camera, low-resolution
   RTSP stream) and wake word, pipeline and spoken reply through the camera
   all work well. Still to record: the two latencies, and the same check on
   the LVA 1.1.18 image this branch uses.
8. **Does the camera apply automatic gain control to the microphone?**
   Answered: not in a way that matters. Near and far differed by about 19 dB.
9. **How far apart do the two streams deliver the same utterance?** Answered
   for this pair: 22 to 108 ms, well inside the 250 ms window. The arbiter
   logs the gap on every decision, so it stays visible.
10. **Background noise.** Still open. A kitchen camera under an extractor fan
    has high RMS without anyone being near it. If the decision log shows this
    matters, the energy term becomes "above the camera's rolling noise floor".

Smaller points I intend to settle as written unless you object:

- Area is assigned in HA rather than pushed from config.
- `BUILD.md` and `CLAUDE.md` live in their own commits so they can be left
  out of an upstream pull request.

---

## 5. Step-by-step plan

Each step is one reviewable commit (or small series) and leaves `main`
behaviour intact until the feature is switched on by configuration.

| # | Step | Verifies with |
|---|---|---|
| 0 | **Hardware check, no feature code.** Run the unmodified add-on image against one AI 360, then the other (`./test-addon.sh --run`). Record both mic sources at once while speaking from marked positions; measure level difference, stream skew and round-trip latency. Answers questions 7 to 10. | Measurements written into this file. |
| 1 | **Arbitration core and tests.** `ucv/scoring.py`, `ucv/arbitration.py`, `tests/`, CI job. No runtime change. **Done.** | `python3 -m pytest tests/` |
| 1b | **Bump the pinned LVA to 1.1.18** and use its native `MAC_ADDRESS` option for the persisted identity. **Done.** | `./test-addon.sh` |
| 2 | **Config normalisation.** `ucv/config.py` and `ucv/identity.py` with tests; `config.yaml` schema, field labels and example for the per-camera fields and the `arbitration_*` options. **Done.** | `python3 -m pytest tests/`, existing smoke test. |
| 3 | **Multi-instance plumbing.** N sources and sinks, N RTSP readers, N LVA processes with identity, ports and preferences, N talkback sessions. Cameras now work as independent satellites with HA's first-come behaviour. **Done.** | `./test-addon.sh`: one camera, then a second camera added to the same install. Distinct device names, camera 1 keeps its identity, both stable across restart, each microphone has a reader, no password or RTSP URL in the log. |
| 4 | **Arbiter service and LVA hook.** Deferred wake, score, state reporting, pre-roll, fail-open, decision log, listening watchdog, playback log. **Done.** | Unit tests for the hook and the service; `./test-addon.sh` checks both real assistants load the hook and connect, then runs the arbitration probe against the pinned LVA. Still needed: a run on real cameras. |
| 5 | **Presence tie-break** from Protect events. The speaker bridge watches `client.events()` on its own connection, reports person sightings to the arbiter and repeats them while Protect says the detection is in progress. **Done, not yet run against a real controller.** | `node --test tests/js/`; unit tests for the tie rules; the decision log shows `sees a person` and `tie broken by presence`. |
| 6 | **Follow-up delay.** Echo tail and pre-roll landed with step 4. Remaining: expose `continue_conversation_delay` if follow-up turns pick up the tail of the reply. | A follow-up question round trip on real cameras. |
| 7 | **Docs and release.** README, DOCS.md, calibration guide (stand between the cameras, read the decision log, set `gain_offset_db`), CHANGELOG, version `0.2.0`. | Add-on linter and version check. |
| 8 | **Optional.** Upstream pull request built from steps 1 to 7; extension-point proposal to OHF-Voice; standalone runner for the all-in-one image if anyone needs it. | |

Step 0 gates everything after step 1. If the AI 360 levels its microphone,
the score in step 1 changes before any plumbing is built on it.

---

## 6. Test plan for the arbitration logic

`ucv/arbitration.py` is given the current time on every call and returns
decisions; it does no I/O and reads no clock. Tests feed it detections with
explicit timestamps and scores and assert on the decisions and their timing.
Scenarios 1 to 17 are implemented in `tests/test_arbitration.py` and 18 in
`tests/test_lva_hook.py`. `tests/test_arbiter_service.py` runs the service
over real sockets, and `tests/container/arbitration_probe.py` (run by
`./test-addon.sh`) repeats the key cases against the pinned LVA.

| # | Scenario | Expected |
|---|---|---|
| 1 | One camera detects, nobody else | Granted when the window closes |
| 2 | Two detections inside the window, clear margin | Higher score granted, other denied (`lost`) |
| 3 | Every connected camera reports before the window ends | Decided immediately, not at the deadline |
| 4 | Second detection arrives after the decision | Denied (`busy`), no second pipeline |
| 5 | Scores within `tie_margin_db`, one camera sees a person | That camera wins even with the lower score |
| 6 | Tie, both or neither see a person | Higher score, then earlier arrival, then list order |
| 7 | Presence older than `presence_hold_s` | Ignored |
| 8 | `gain_offset_db` applied | Flips the winner where expected |
| 9 | Same camera detects twice in one window | Counted once, best score kept |
| 10 | Detection while the winner is listening, thinking or speaking | Denied |
| 11 | Detection inside `echo_tail_ms` after `idle`, and just after it | Denied, then accepted |
| 12 | Winner disconnects, or never reports `idle` | Floor released (immediately, or at the hard timeout) |
| 13 | Announcement on one camera, wake word on another | Denied during speech and tail |
| 14 | Cameras in different groups detect together | Both granted |
| 15 | Different wake phrases in one group at once | Separate windows, single floor |
| 16 | A disconnected camera in the group | Not waited for by the early close |
| 17 | Confidence unavailable (openWakeWord) | Scored on energy alone |
| 18 | Hook: arbiter unreachable or silent | Wakes as stock LVA (fail open) |
