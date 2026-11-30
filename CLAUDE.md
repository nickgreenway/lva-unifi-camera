# CLAUDE.md

Guidance for working in this repository.

## What this is

Glue that turns a UniFi Protect camera into a Home Assistant Assist satellite.
There is no voice logic here: wake word, the ESPHome session and playback all
live in the stock
[Linux Voice Assistant](https://github.com/OHF-Voice/linux-voice-assistant)
(LVA) image. This repo supplies:

- a microphone bridge: RTSP(S) -> ffmpeg -> PulseAudio pipe source `camera_mic`
- a speaker bridge: PulseAudio `lva_out.monitor` -> AAC -> Protect talkback
- two ways to run them: an HA app (add-on) and a standalone Compose stack

`BUILD.md` holds the design and plan for multi-camera support with wake-word
arbitration. Read it before touching that work, and keep it current.

## Layout

| Path | Purpose |
|---|---|
| `unifi-camera-voice/` | The HA app: `config.yaml` (options schema, version), `Dockerfile` (LVA base image, pinned), `rootfs/` (supervisor script, bridges, the `ucv` Python package), `translations/`, `DOCS.md`, `CHANGELOG.md` |
| `unifi-camera-voice/rootfs/opt/unifi-camera-voice/python/ucv/` | Multi-camera logic. `config.py` (options to cameras), `identity.py` (stable MAC and port per camera), `prepare.py` (called by `run-addon.sh`), `scoring.py` and `arbitration.py` (pure: no I/O, time passed in), `arbiter.py` (the socket service around the core), `lva_hook.py` (runs inside each LVA process), `media.py` (fetch-ahead for multi-file announcements, installed by the hook). All unit-testable without Docker |
| `unifi-camera-voice/rootfs/opt/unifi-camera-voice/python/sitecustomize.py` | Arms `lva_hook` in LVA processes that have `UCV_CAMERA_ID` set |
| `unifi-camera-voice/rootfs/opt/unifi-camera-voice/presence.mjs` | Person-detection logic for the tie-break, kept free of Protect and socket imports so `tests/js/` can test it |
| `unifi-camera-voice/rootfs/opt/unifi-camera-voice/playback.mjs` | Speaker bridge logic with no I/O: when a playback starts and ends, its peak and RMS level, when a talkback session should be open, and the frame queue that feeds one. `speaker-bridge/playback.mjs` must stay an identical copy (a test checks it) |
| `tests/` | pytest suite for `ucv/`; `conftest.py` puts the package on `sys.path`. The scripts in `tests/container/` are not pytest files: `test-addon.sh` runs them inside the image against the real LVA (wake-up through the hook; a two-file announcement through the real player) and the real speaker bridge (against a stand-in for Protect) |
| `audio-bridge/`, `speaker-bridge/` | Standalone copies of the two bridges, one container each |
| `docker-compose.yml`, `start.sh` | Standalone stack and its interactive setup |
| `test-addon.sh` | Builds the add-on image and smoke-tests it |
| `scripts/check-addon-version.py` | CI check that the add-on version increased |
| `.env.example`, `ufp.json.example`, `unifi-camera-voice/options.example.json` | The only configuration that belongs in Git |

The bridges exist twice (`audio-bridge/entrypoint.sh` and
`rootfs/usr/local/bin/audio-bridge.sh`; both `speaker-bridge.mjs` files). A
fix to one almost always belongs in the other.

## Commands

```bash
./test-addon.sh                          # build the add-on image and run the smoke + restart test (needs Docker)
./test-addon.sh --run options.json       # run the add-on image against real hardware on ports 16053/16055
./start.sh --check                       # validate standalone config and build prerequisites, start nothing
./start.sh                               # standalone: configure on first run, then update, build, start, wait for health
docker compose --profile speaker config --quiet    # validate the Compose file
python3 scripts/check-addon-version.py origin/main # the CI version check, locally
bash -n start.sh test-addon.sh unifi-camera-voice/rootfs/usr/local/bin/*.sh   # shell syntax check
python3 -m pytest tests/                 # unit tests for the pure Python in ucv/ (needs pytest, no Docker)
python3 -m pytest tests/test_arbitration.py -k tie   # a subset
node --test tests/js/                    # unit tests for the speaker bridge's presence and playback logic
```

CI (`.github/workflows/lint.yaml`) runs the version check and
`frenck/action-addon-linter` and the unit tests on pushes and pull requests
to `main`.

The smoke test uses unreachable endpoints. It starts the add-on with one
camera, then adds a second camera to the same data directory. It proves the
processes start, that neither the password nor an RTSP URL appears in the log,
that every ESPHome device name is identical after a restart, that camera 1
keeps its identity when camera 2 is added, and that each assistant is reading
its own virtual microphone. It then checks both assistants loaded the hook and
connected to the arbitration service, and runs the arbitration probe. The
talkback probe then runs the real speaker bridge against a stand-in for
Protect and checks that a sound opens a talkback session, that the audio
arriving there is AAC at the camera's rate and not silent, and that the
session is closed afterwards. None of this proves a camera plays the audio;
that needs `--run` with real cameras.

How the add-on starts: `run-addon.sh` runs `python -m ucv.prepare`, which
validates `/data/options.json` and writes `/run/ucv/config.json` (cameras,
identities, RTSP URLs; mode 0600) and `/data/ufp.json`. The microphone bridge,
one LVA process per camera, and the speaker bridge all read that file.

Cameras are configured in numbered slots of plain fields (no nested options:
Home Assistant renders lists and objects as YAML editors, which users should
never need). Slot 1 is the original `rtsp_url` / `protect_camera` /
`client_name`; slots 2 to 4 are `camera_N_*`. With only slot 1 in use
everything keeps its historical name (`camera_mic`, `lva_out`, port 6053) and
unprefixed log lines. Every schema key needs a label and description in
`translations/en.yaml`; keys without a default in `options:` are hidden behind
"show unused optional configuration options".

## Rules that are easy to break

- **Every change merged to `main` must raise `version` in
  `unifi-camera-voice/config.yaml`**, with a matching `CHANGELOG.md` entry.
  CI fails otherwise, including for documentation-only changes.
- **Never commit real configuration.** No credentials, RTSP URLs, controller
  addresses, camera names or stream IDs, in code, docs, tests or commit
  messages. `.env`, `ufp.json` and `options.json` are local only; examples
  use placeholders such as `PROTECT_CONTROLLER` and `STREAM_ID`.
- **Never print secrets.** Scripts read the RTSP URL and password without
  echo and never log them. Log "connecting to configured RTSP(S) stream", not
  the URL.
- **Do not change single-camera behaviour.** Existing option keys, device
  identity (the persisted MAC in `/data/lva/device-mac`), PulseAudio names
  and ports 6053/6055 are a compatibility surface for installed users.
- **LVA is a pinned dependency, not our code.** Prefer its own options and
  environment variables. The one runtime patch is `ucv/lva_hook.py`, which
  wraps four methods of LVA's satellite class and, through `ucv/media.py`,
  the `play` method of its two player classes. It must keep two properties:
  it checks that what it wraps exists and otherwise leaves LVA untouched, and
  every wrapper falls back to the original method (the assistant wakes as
  stock LVA) if the hook, the arbitration service or the socket fails. Never
  import LVA modules at interpreter start; the hook installs on import.
  The hook may delay or withhold a wake-up, but it must never drop or gate
  audio of a run that is going ahead.
  Whenever the pinned version in the `Dockerfile` changes, re-read the
  wrapped methods in the new LVA source and run `./test-addon.sh`, whose
  probe drives the real `wakeup` through the hook.
- **Pin versions in the add-on `Dockerfile`** (LVA, Node, `unifi-protect`).
- **Do not hold a Protect talkback session open.** The speaker bridge opens
  one when sound starts and closes it shortly after the sound stops. A
  session kept for minutes went silent in the field with no error, and the
  channel is write-only, so the bridge cannot detect it. Every playback must
  keep its log line with level and frames sent: it is the only evidence of
  what left the bridge.

## Conventions

Shell:

- `#!/usr/bin/env bash`, `set -Eeuo pipefail` (the audio bridge uses
  `set -uo pipefail` on purpose, because its reconnect loop expects failures)
- four-space indent, `[[ ... ]]`, quoted expansions, `printf` over `echo` in
  the setup scripts
- `die()` and `log()` helpers; errors go to stderr and say what to do next
- log lines carry a component prefix: `[audio-bridge]`, `[speaker-bridge]`,
  `[unifi-camera-voice]`
- config files are written with `umask 077`, mode `0600`, via a temporary
  file and an atomic `mv`; symlinked config files are refused
- validate input and reject placeholders before starting anything
- long-running children are tracked by PID and cleaned up in a `trap`

JavaScript (speaker bridge): ES modules (`.mjs`), Node 24, top-level `await`,
`await using` for resources, `AbortController` for shutdown, two-space
indent, double quotes, trailing commas, one reconnect loop with a 3 s delay.

Python: standard library only, type hints, double quotes, `main()` returning
an exit code for scripts. Keep decision logic free of I/O and clocks and
cover it with tests named after the behaviour they pin down.

Docs: user-facing behaviour is documented in three places that must agree:
`README.md`, `unifi-camera-voice/DOCS.md` and
`unifi-camera-voice/translations/en.yaml`.

## Git

- `origin` is the working fork; `upstream` is `BrandtWoolf/lva-unifi-camera`.
  Work is intended to be offered upstream, so keep commits small, focused
  and free of anything specific to one installation.
- Commit with the repository's configured git identity. Do not override the
  author.
- Work on a feature branch; `main` tracks upstream.
- Commit subjects are short and imperative, for example "Fix ESPHome identity
  across restarts".
- Keep `BUILD.md` and `CLAUDE.md` changes in their own commits so they can be
  left out of an upstream pull request.
