#!/usr/bin/env bash
set -Eeuo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
IMAGE="${ADDON_TEST_IMAGE:-lva-unifi-camera-addon:test}"
APP_VERSION="$(
    sed -nE 's/^version: *"?([^"]+)"?$/\1/p' \
        "$ROOT_DIR/unifi-camera-voice/config.yaml"
)"
ESPHOME_PORT="${ADDON_ESPHOME_PORT:-16053}"
PERIPHERAL_PORT="${ADDON_PERIPHERAL_PORT:-16055}"
MODE="${1:---smoke}"
DATA_DIR=
CONTAINER_ID=
FIRST_DEVICE_NAME=

usage() {
    cat <<'EOF'
Usage: ./test-addon.sh [--smoke | --run OPTIONS_JSON]

  --smoke             Build the add-on and verify all processes start using
                      unreachable test endpoints, first with one camera and
                      then with two. This is the default.
  --run OPTIONS_JSON  Build and run against real settings in Home Assistant's
                      options.json format. Press Ctrl+C to stop.

Environment overrides:
  ADDON_ESPHOME_PORT    Host port mapped to container port 6053 (default 16053).
                        Further cameras follow at +10, +20 and +30.
  ADDON_PERIPHERAL_PORT Host port mapped to container port 6055 (default 16055)
  ADDON_TEST_IMAGE      Local Docker image name
EOF
}

cleanup() {
    trap - EXIT INT TERM
    if [[ -n "$CONTAINER_ID" ]]; then
        docker rm -f "$CONTAINER_ID" >/dev/null 2>&1 || true
    fi
    if [[ -n "$DATA_DIR" && -d "$DATA_DIR" ]]; then
        rm -rf -- "$DATA_DIR"
    fi
}

trap cleanup EXIT INT TERM

case "$(uname -m)" in
    x86_64) BUILD_ARCH=amd64 ;;
    arm64|aarch64) BUILD_ARCH=aarch64 ;;
    *) printf 'Unsupported local architecture: %s\n' "$(uname -m)" >&2; exit 1 ;;
esac

build_image() {
    printf 'Building %s for %s...\n' "$IMAGE" "$BUILD_ARCH"
    docker build \
        --build-arg "BUILD_ARCH=${BUILD_ARCH}" \
        --build-arg "BUILD_VERSION=${APP_VERSION}-local" \
        --tag "$IMAGE" \
        "$ROOT_DIR/unifi-camera-voice"
}

prepare_data() {
    DATA_DIR="$(mktemp -d "${TMPDIR:-/tmp}/lva-addon-test.XXXXXX")"
    chmod 700 "$DATA_DIR"
}

fail() {
    if [[ -n "$CONTAINER_ID" ]]; then
        docker logs "$CONTAINER_ID" >&2 || true
    fi
    printf '%s\n' "$*" >&2
    exit 1
}

# Replace any running test container with a fresh one on the same data.
start_container() {
    if [[ -n "$CONTAINER_ID" ]]; then
        docker rm -f "$CONTAINER_ID" >/dev/null
    fi
    CONTAINER_ID="$(docker run -d -v "$DATA_DIR:/data" "$IMAGE")"
}

# wait_for_logs LABEL PATTERN... : every pattern must appear within 60 seconds.
# A pattern starting with "[" is a camera label followed by a basic regex.
wait_for_logs() {
    local label="$1"
    local pattern logs missing
    shift

    for _ in $(seq 1 60); do
        docker inspect --format '{{.State.Running}}' "$CONTAINER_ID" | grep -qx true ||
            fail "Add-on exited during ${label}."

        logs="$(docker logs "$CONTAINER_ID" 2>&1)"
        missing=
        for pattern in "$@"; do
            if [[ "$pattern" == \[* ]]; then
                grep -q "^\\${pattern}" <<<"$logs" || missing="$pattern"
            else
                grep -qF -- "$pattern" <<<"$logs" || missing="$pattern"
            fi
        done
        [[ -z "$missing" ]] && return 0
        sleep 1
    done

    fail "Timed out waiting for ${label}; missing: ${missing}"
}

# Neither the Protect password nor an RTSP URL may ever reach the log.
assert_no_secrets() {
    local logs
    logs="$(docker logs "$CONTAINER_ID" 2>&1)"

    ! grep -q 'smoke-test-secret' <<<"$logs" ||
        fail 'Add-on exposed the configured password in its log.'
    ! grep -q -e 'smoke-stream-secret' -e 'rtsp://' <<<"$logs" ||
        fail 'Add-on exposed a configured RTSP URL in its log.'
}

# device_name CAMERA_ID : the ESPHome device name logged for that camera
# (pass an empty id for the single-camera configuration).
device_name() {
    local prefix=
    [[ -n "$1" ]] && prefix="\\[$1\\] "

    docker logs "$CONTAINER_ID" 2>&1 |
        sed -nE "s/^${prefix}.*Device name: (lva-[[:xdigit:]]+)\$/\\1/p" |
        tail -1
}

case "$MODE" in
    --smoke)
        [[ $# -le 1 ]] || { usage >&2; exit 1; }
        build_image
        prepare_data

        # Phase 1: the single-camera configuration every existing install uses.
        cat >"$DATA_DIR/options.json" <<'EOF'
{
  "rtsp_url": "rtsp://127.0.0.1:8554/smoke-stream-secret",
  "protect_camera": "Test Camera",
  "protect_controller": "127.0.0.1:8443",
  "protect_username": "test-user",
  "protect_password": "smoke-test-secret",
  "verify_tls": false,
  "client_name": "test-satellite",
  "mic_rate": 16000,
  "debug_logging": false
}
EOF
        chmod 600 "$DATA_DIR/options.json"

        start_container
        wait_for_logs "single-camera startup" \
            'virtual microphone is ready' \
            'Server started (host=0.0.0.0, port=6053)' \
            'Starting UniFi Protect speaker talkback bridge' \
            'Device name: lva-'
        assert_no_secrets
        FIRST_DEVICE_NAME="$(device_name '')"
        [[ -n "$FIRST_DEVICE_NAME" ]] ||
            fail 'Unable to determine the initial ESPHome device name.'

        start_container
        wait_for_logs "single-camera restart" 'Device name: lva-'
        [[ "$(device_name '')" == "$FIRST_DEVICE_NAME" ]] ||
            fail "ESPHome device identity changed after restart: ${FIRST_DEVICE_NAME} -> $(device_name '')"
        printf 'Single-camera smoke and restart tests passed.\n'

        # Phase 2: add a second camera to the same installation.
        cat >"$DATA_DIR/options.json" <<'EOF'
{
  "rtsp_url": "rtsp://127.0.0.1:8554/smoke-stream-secret",
  "protect_camera": "Test Camera",
  "client_name": "test-satellite",
  "camera_2_rtsp_url": "rtsp://127.0.0.1:8554/smoke-stream-secret-2",
  "camera_2_protect_camera": "Test Camera 2",
  "camera_2_name": "",
  "protect_controller": "127.0.0.1:8443",
  "protect_username": "test-user",
  "protect_password": "smoke-test-secret",
  "verify_tls": false,
  "mic_rate": 16000,
  "debug_logging": false
}
EOF

        start_container
        wait_for_logs "two-camera startup" \
            '2 virtual microphones are ready' \
            '[camera_1] .*Server started (host=0.0.0.0, port=6053)' \
            '[camera_2] .*Server started (host=0.0.0.0, port=6063)' \
            '[camera_1] .*Device name: lva-' \
            '[camera_2] .*Device name: lva-' \
            'Starting UniFi Protect speaker talkback bridge'
        assert_no_secrets
        CAMERA_1_DEVICE_NAME="$(device_name camera_1)"
        CAMERA_2_DEVICE_NAME="$(device_name camera_2)"

        [[ "$CAMERA_1_DEVICE_NAME" == "$FIRST_DEVICE_NAME" ]] ||
            fail "Camera 1 did not keep its identity when camera 2 was added: ${FIRST_DEVICE_NAME} -> ${CAMERA_1_DEVICE_NAME}"
        [[ -n "$CAMERA_2_DEVICE_NAME" && "$CAMERA_2_DEVICE_NAME" != "$CAMERA_1_DEVICE_NAME" ]] ||
            fail 'The two cameras do not have distinct ESPHome device names.'

        # With no name given, each satellite is named after its Protect camera.
        wait_for_logs "two-camera naming" \
            'Camera 2 (Test Camera 2): ESPHome port 6063' \
            'Starting Linux Voice Assistant as Test Camera 2.'

        # Each assistant must be recording from its own virtual microphone.
        MIC_READERS=0
        for _ in $(seq 1 15); do
            MIC_READERS="$(
                docker exec -e PULSE_SERVER=unix:/run/pulse/native "$CONTAINER_ID" \
                    pactl list source-outputs short | awk '{print $2}' | sort -u | wc -l
            )"
            (( MIC_READERS >= 2 )) && break
            sleep 1
        done
        (( MIC_READERS >= 2 )) ||
            fail "Expected both virtual microphones to have a reader; found ${MIC_READERS}."

        # Closest-camera selection: the service is up and both assistants carry
        # the hook. The probe then drives LVA's real wake-up code through it.
        wait_for_logs "closest-camera selection" \
            '[arbiter] ready: 2 cameras' \
            '[arbiter] camera_1 (test-satellite) connected' \
            '[arbiter] camera_2 (Test Camera 2) connected' \
            'Camera hook active for camera_1 (test-satellite): arbitration on, listening watchdog 15 s, pre-roll 400 ms, replies play on ucv_camera_1_out.' \
            'Camera hook active for camera_2 (Test Camera 2): arbitration on, listening watchdog 15 s, pre-roll 400 ms, replies play on ucv_camera_2_out.' \
            'presence: reconnecting in 15 seconds'
        docker cp "$ROOT_DIR/tests/container/arbitration_probe.py" \
            "$CONTAINER_ID:/tmp/arbitration_probe.py" >/dev/null
        docker exec "$CONTAINER_ID" /app/.venv/bin/python /tmp/arbitration_probe.py ||
            fail 'The arbitration probe failed.'

        # A two-file announcement (chime, then message) through LVA's real player.
        wait_for_logs "announcement handling" \
            'Announcement files for camera_1 (test-satellite) are fetched ahead of playback.'
        docker cp "$ROOT_DIR/tests/container/playlist_probe.py" \
            "$CONTAINER_ID:/tmp/playlist_probe.py" >/dev/null
        docker exec -e PULSE_SERVER=unix:/run/pulse/native "$CONTAINER_ID" \
            /app/.venv/bin/python /tmp/playlist_probe.py ||
            fail 'The playlist probe failed.'

        # The real speaker bridge against a stand-in for Protect: one talkback
        # session per playback, and the audio that reaches Protect is not silent.
        docker cp "$ROOT_DIR/tests/container/talkback_probe.mjs" \
            "$CONTAINER_ID:/tmp/talkback_probe.mjs" >/dev/null
        docker exec -e PULSE_SERVER=unix:/run/pulse/native "$CONTAINER_ID" \
            node /tmp/talkback_probe.mjs ||
            fail 'The talkback probe failed.'

        start_container
        wait_for_logs "two-camera restart" \
            '[camera_1] .*Device name: lva-' \
            '[camera_2] .*Device name: lva-'
        [[ "$(device_name camera_1)" == "$CAMERA_1_DEVICE_NAME" &&
           "$(device_name camera_2)" == "$CAMERA_2_DEVICE_NAME" ]] ||
            fail 'A camera changed its ESPHome device identity after restart.'

        printf 'Two-camera smoke, identity, arbitration, announcement, talkback and restart tests passed.\n'
        exit 0
        ;;
    --run)
        [[ $# -eq 2 ]] || { usage >&2; exit 1; }
        OPTIONS_PATH="$(cd -- "$(dirname -- "$2")" && pwd)/$(basename -- "$2")"
        [[ -f "$OPTIONS_PATH" ]] || {
            printf 'Options file not found: %s\n' "$OPTIONS_PATH" >&2
            exit 1
        }

        build_image
        prepare_data
        cp "$OPTIONS_PATH" "$DATA_DIR/options.json"
        chmod 600 "$DATA_DIR/options.json"

        printf 'Starting on ESPHome port %s and peripheral port %s...\n' \
            "$ESPHOME_PORT" "$PERIPHERAL_PORT"
        printf 'Press Ctrl+C to stop. Persistent test data will be removed.\n'
        docker run --rm \
            --cap-add SYS_NICE \
            --publish "${ESPHOME_PORT}:6053" \
            --publish "${PERIPHERAL_PORT}:6055" \
            --publish "$((ESPHOME_PORT + 10)):6063" \
            --publish "$((ESPHOME_PORT + 20)):6073" \
            --publish "$((ESPHOME_PORT + 30)):6083" \
            --volume "$DATA_DIR:/data" \
            "$IMAGE"
        CONTAINER_ID=
        ;;
    -h|--help)
        usage
        ;;
    *)
        usage >&2
        exit 1
        ;;
esac
