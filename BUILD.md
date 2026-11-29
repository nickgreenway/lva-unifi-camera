# BUILD: multiple cameras with "closest camera answers" arbitration

Status: **steps 1 to 3 of the plan are implemented and covered by unit tests
and the Docker smoke test. One AI 360 has been confirmed working on the
upstream single-camera add-on. Arbitration itself (step 4 onward) is not wired
in yet, and nothing multi-camera has run on real hardware.**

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
 │ PulseAudio (1)   sources: ucv_<id>_mic   sinks: ucv_<id>_out     │
 │ ffmpeg RTSP reader (N)  ── one per camera, own reconnect loop    │
 │ LVA (N)  ── own MAC, port, preferences, source, sink             │
 │    └─ ucv.lva_hook: score + "may I wake?" ──┐                    │
 │ arbiter (1)  ── Unix socket, pure decision core  <───┤           │
 │ speaker-bridge (1 Node process)                      │           │
 │    ├─ one Protect login, N talkback sessions         │           │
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

One schema, the add-on's `options.json`. Existing keys keep their meaning.

```yaml
# Shared (unchanged)
protect_controller: "PROTECT_CONTROLLER"
protect_username: "LOCAL_USERNAME"
protect_password: "LOCAL_PASSWORD"
verify_tls: false
mic_rate: 16000
debug_logging: false

# Legacy single-camera keys (unchanged, used only when `cameras` is empty)
rtsp_url: ""
protect_camera: ""
client_name: unifi-camera-satellite

# New
cameras:
  - id: living_room                 # stable slug, [a-z0-9_]{1,24}; keys identity and state
    name: Living Room Camera        # satellite name shown in Home Assistant
    rtsp_url: "rtsps://PROTECT_CONTROLLER:7441/STREAM_ID_1?enableSrtp"
    protect_camera: "Camera Name 1" # exact Protect display name
    gain_offset_db: 0.0             # optional, calibration added to the energy term
    group: downstairs               # optional, cameras only compete inside a group
  - id: kitchen
    name: Kitchen Camera
    rtsp_url: "rtsps://PROTECT_CONTROLLER:7441/STREAM_ID_2?enableSrtp"
    protect_camera: "Camera Name 2"

wake_model: hey_jarvis              # optional default wake word for new satellites

arbitration:                        # all optional
  enabled: true                     # default: true when 2+ cameras share a group
  window_ms: 250                    # wait after the first detection
  tie_margin_db: 3.0                # scores closer than this are a tie
  confidence_weight_db: 6.0         # how much full confidence is worth, in dB
  energy_window_ms: 1000            # audio before the detection used for RMS
  echo_tail_ms: 3000                # keep the group quiet this long after a reply
  presence: protect                 # tie-break source: protect | none
  presence_hold_s: 10               # a person seen this recently counts as present
  log_decisions: true               # one log line per decision, for calibration
```

Normalisation rules, implemented once in `ucv/config.py` and unit tested:

- `cameras` empty: build one camera from the legacy keys with the legacy
  names (`camera_mic`, `lva_out`), legacy ports, legacy MAC file and legacy
  preferences path. No arbiter, no hook. Behaviour is identical to today.
- `cameras` non-empty and a legacy per-camera key also set: refuse to start
  with a clear message, rather than guess.
- Duplicate `id`, duplicate port, duplicate `protect_camera`, more than the
  supported number of cameras: refuse to start.
- Secrets are never logged. The smoke test keeps asserting that.

The schema change in `config.yaml` makes `rtsp_url`, `protect_camera` and
`client_name` optional (`str?`) and adds `cameras` (list of objects) and
`arbitration` (object of optional fields).

### 3.3 Process and task model

`run-addon.sh` stays the supervisor. It calls `ucv.config` once to turn
`options.json` into a normalised `/run/ucv/cameras.json`, then starts:

| Process | Count | Notes |
|---|---|---|
| PulseAudio | 1 | One `module-pipe-source` and one `module-null-sink` per camera. Names are exact and non-overlapping (`ucv_<id>_mic`, `ucv_<id>_out`) because LVA's `soundcard` library falls back to fuzzy name matching. |
| ffmpeg RTSP reader | N | Same command as today, one reconnect loop per camera. One camera dropping does not disturb the others. |
| Arbiter | 0 or 1 | Only when arbitration is enabled. Python standard library only. |
| LVA | N | Stock entrypoint, per-process environment (see 3.4). |
| Speaker bridge | 1 | One process, one independent loop per camera holding `Protect login -> parec -> ffmpeg -> talkback`, exactly the single-camera loop repeated. A camera that is offline or misnamed never interrupts another. Step 5 moves these onto one shared login together with the `client.events()` loop for presence. |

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
| MAC | Stable, per camera `id`, stored with the port in `/data/lva/cameras/<id>/identity.json`. New ones are generated once as locally administered addresses (`02:xx:xx:xx:xx:xx`). |
| Device name | `lva-<mac>` (LVA's rule), therefore unique and stable. |
| Friendly name | The camera's `name`. |
| ESPHome port | Assigned once per camera `id` from 6053, 6063, 6073, 6083 (lowest free) and stored with the MAC, so editing or reordering the list never moves a camera to another port. `config.yaml` publishes these four, which is why the first version supports four cameras. The add-on log prints each camera's port at start. |
| Peripheral API | The camera on 6053 keeps 6055 as today. Others bind to loopback on their ESPHome port + 2 and are not published (the API is unauthenticated). |
| Preferences | `/data/lva/cameras/<id>/preferences.json`. Wake word, sensitivity, volume and mute are per satellite, as HA expects. Downloaded wake-word models and custom sounds stay shared. |
| Area | Assigned on the device in HA, once. HA stores it against the device, which is keyed by the stable MAC. |
| Assistant and wake word | Chosen per satellite in HA, as today. `wake_model` only sets the initial default. |

Migration from an existing single-camera install: on the first multi-camera
start, if `/data/lva/device-mac` exists and no camera has an identity yet, the
first camera in the list adopts that MAC and gets a copy of the existing
preferences. After that identities are keyed by `id` only. The existing HA
device, its area and its automations survive, and the single-camera files are
left in place so switching back still works.

Identity delivery: the pinned LVA is now 1.1.18, whose native `MAC_ADDRESS`
option carries the persisted address. The `getmac` monkeypatch in
`sitecustomize.py` is no longer needed for identity.

### 3.5 Arbitration flow

#### The hook (inside each LVA process)

`ucv/lva_hook.py`, loaded from `sitecustomize.py` only when
`UCV_ARBITER_SOCKET` is set. LVA internals it touches:

| Internal | Use |
|---|---|
| `VoiceSatelliteProtocol.wakeup` | Wrapped. Sends a detection to the arbiter and returns immediately; the original runs later, only on a grant. Never blocks the audio thread. |
| `VoiceSatelliteProtocol.handle_audio` | Wrapped, read-only. Keeps per-chunk sample counts and sums of squares for the last `energy_window_ms`, plus the raw chunks since the last detection (for pre-roll, see below). |
| `VoiceSatelliteProtocol._emit` | Wrapped, read-only. Forwards `listening`, `thinking`, `tts_speaking`, `tts_finished`, `idle`, `pipeline_error` to the arbiter so it knows when a camera is busy. |
| `MicroWakeWord._probabilities` | Read at detection time for the confidence value. |

At import the hook checks that all four exist. If not, or if the arbiter
cannot be reached, or if it does not answer within `window_ms + 200 ms`, the
hook **fails open**: it logs one warning and LVA behaves exactly like stock.
The cameras then answer independently and HA's first-come de-duplication is
the safety net. Arbitration can degrade; the assistant cannot go deaf.

#### Score

```text
conf_norm = clamp((p - cutoff) / (1 - cutoff), 0, 1)     # 0 when unavailable
score_db  = rms_dbfs + gain_offset_db + confidence_weight_db * conf_norm
```

- `rms_dbfs`: RMS of the `energy_window_ms` of audio ending at the detection,
  in dB relative to full scale.
- `gain_offset_db`: per-camera calibration.
- Confidence is rescaled from the cutoff upward because raw values sit in a
  3 percent band. With the default weight, the most confident detection is
  worth 6 dB over a barely-over-threshold one.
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
hook    -> {"type":"hello","camera":"kitchen"}
hook    -> {"type":"detection","camera":"kitchen","seq":17,"phrase":"Hey Jarvis",
            "confidence":0.991,"cutoff":0.97,"rms_dbfs":-31.2}
arbiter -> {"type":"decision","seq":17,"grant":false,"reason":"lost",
            "winner":"living_room","scores":{"living_room":-24.1,"kitchen":-27.6}}
hook    -> {"type":"state","camera":"kitchen","state":"idle"}
bridge  -> {"type":"presence","camera":"kitchen","person":true}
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

The request leaves up to `window_ms` after the wake word, and the user may
already be speaking. The hook holds the audio captured since the detection
and sends it first when granted, so the command is not clipped. Losers
discard theirs.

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

### 3.8 File layout

```text
unifi-camera-voice/rootfs/opt/unifi-camera-voice/python/
  sitecustomize.py        loads ucv.lva_hook when arbitration is enabled (step 4)
  ucv/config.py           options.json -> normalised cameras        (pure, tested)
  ucv/identity.py         stable MAC and port per camera id         (tested)
  ucv/prepare.py          what run-addon.sh calls: validate, write runtime files
  ucv/scoring.py          RMS, dBFS, score formula                  (pure, tested)
  ucv/arbitration.py      state machine with injected clock         (pure, tested)
  ucv/arbiter.py          asyncio Unix-socket daemon around the core
  ucv/lva_hook.py         the LVA wrapper described in 3.5
tests/
  test_config.py  test_identity.py  test_scoring.py  test_arbitration.py  test_lva_hook.py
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

Still open, to be answered by measurement in step 0, not by opinion:

7. **Does the AI 360 work at all with this stack?** Answered: yes. One AI 360
   was run on the unmodified upstream add-on (single camera, low-resolution
   RTSP stream) and wake word, pipeline and spoken reply through the camera
   all work well. Still to record: the two latencies, and the same check on
   the LVA 1.1.18 image this branch uses.
8. **Does the camera apply automatic gain control to the microphone?** If
   RMS at 1 m and at 5 m differ by only a few dB, energy cannot rank the
   cameras and the score needs another cue (for example the ratio of direct
   to reverberant energy, or energy relative to that camera's own noise
   floor).
9. **How far apart do the two streams deliver the same utterance?** If the
   skew regularly exceeds 250 ms, the window default must rise, or each
   camera needs a `latency_offset_ms`, or both. The arbiter will log
   inter-arrival times so this stays visible after launch.
10. **Background noise.** A kitchen camera under an extractor fan has high
    RMS without anyone being near it. If measurements show this matters, the
    energy term becomes "above the camera's rolling noise floor".

Smaller points I intend to settle as written unless you object:

- Area is assigned in HA rather than pushed from config.
- Legacy keys and `cameras` together are a startup error, not a merge.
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
| 2 | **Config normalisation.** `ucv/config.py` with tests; `config.yaml` schema, translations and example for `cameras` and `arbitration`. Legacy path still the only one wired up. **Done.** | `python3 -m pytest tests/`, existing smoke test. |
| 3 | **Multi-instance plumbing.** N sources and sinks, N RTSP readers, N LVA processes with identity, ports and preferences, N talkback sessions, identity migration. Cameras now work as independent satellites with HA's first-come behaviour. **Done.** | `./test-addon.sh`: one camera, then the same install switched to two. Distinct device names, the first camera keeps the old identity, both stable across restart, each microphone has a reader, no password or RTSP URL in the log. |
| 4 | **Arbiter daemon and LVA hook.** Deferred wake, score, state reporting, fail-open. | Hook unit tests against a fake socket; smoke test asserts the hook reports active on the pinned LVA; real two-camera test. |
| 5 | **Presence tie-break** from Protect events. | Unit tests for the tie rules; decision log on hardware. |
| 6 | **Echo tail, follow-up delay, pre-roll.** | Decision log on hardware; a follow-up question round trip. |
| 7 | **Docs and release.** README, DOCS.md, calibration guide (stand between the cameras, read the decision log, set `gain_offset_db`), CHANGELOG, version `0.2.0`. | Add-on linter and version check. |
| 8 | **Optional.** Upstream pull request built from steps 1 to 7; extension-point proposal to OHF-Voice; standalone runner for the all-in-one image if anyone needs it. | |

Step 0 gates everything after step 1. If the AI 360 levels its microphone,
the score in step 1 changes before any plumbing is built on it.

---

## 6. Test plan for the arbitration logic

`ucv/arbitration.py` is given the current time on every call and returns
decisions; it does no I/O and reads no clock. Tests feed it detections with
explicit timestamps and scores and assert on the decisions and their timing.
Scenarios 1 to 17 are implemented in `tests/test_arbitration.py`; 18 arrives
with the hook in step 4.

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
