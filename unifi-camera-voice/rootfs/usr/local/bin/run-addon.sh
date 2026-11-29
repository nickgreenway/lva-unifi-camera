#!/usr/bin/env bash
set -Eeuo pipefail

CONFIG_PATH=/data/options.json
RUNTIME_DIR=/run/ucv
PYTHON_DIR=/opt/unifi-camera-voice/python
PIDS=()

log() {
    printf '[unifi-camera-voice] %s\n' "$*"
}

die() {
    log "ERROR: $*"
    exit 1
}

cleanup() {
    local pid

    trap - EXIT INT TERM
    for pid in "${PIDS[@]}"; do
        kill -TERM "$pid" 2>/dev/null || true
    done
    wait "${PIDS[@]}" 2>/dev/null || true
}

trap cleanup EXIT INT TERM

[[ -r "$CONFIG_PATH" ]] || die "Home Assistant add-on configuration is unavailable."

mkdir -p \
    /data/lva/configuration \
    /data/lva/local \
    /data/lva/sounds-custom \
    /data/lva/wakewords-custom

LVA_PYTHON=python3
if [[ -x /app/.venv/bin/python ]]; then
    LVA_PYTHON=/app/.venv/bin/python
fi

# Validate the options, give every camera a stable ESPHome identity, and write
# the runtime description the bridges read. Messages never contain secrets.
if ! PREPARE_OUTPUT="$(cd "$PYTHON_DIR" && "$LVA_PYTHON" -m ucv.prepare "$CONFIG_PATH" "$RUNTIME_DIR" /data 2>&1)"; then
    die "${PREPARE_OUTPUT:-Unable to prepare the add-on configuration.}"
fi
while IFS= read -r line; do
    if [[ -n "$line" ]]; then
        log "$line"
    fi
done <<<"$PREPARE_OUTPUT"

export UCV_RUNTIME_CONFIG="${RUNTIME_DIR}/config.json"

runtime_value() {
    jq -r "$1" "$UCV_RUNTIME_CONFIG"
}

camera_value() {
    jq -r --arg id "$1" --arg key "$2" \
        '.cameras[] | select(.id == $id) | .[$key]' "$UCV_RUNTIME_CONFIG"
}

mapfile -t CAMERA_IDS < <(runtime_value '.cameras[].id')
(( ${#CAMERA_IDS[@]} > 0 )) || die "No cameras are configured."
LEGACY="$(runtime_value '.legacy')"
WAKE_MODEL_OPTION="$(runtime_value '.wake_model // empty')"

rm -rf \
    /app/configuration \
    /app/local \
    /app/sounds/custom \
    /app/wakewords/custom
ln -s /data/lva/configuration /app/configuration
ln -s /data/lva/local /app/local
ln -s /data/lva/sounds-custom /app/sounds/custom
ln -s /data/lva/wakewords-custom /app/wakewords/custom

export HOST=0.0.0.0
export PULSE_SERVER=unix:/run/pulse/native
export PULSE_COOKIE=DISABLED
export XDG_RUNTIME_DIR=/run/pulse
export AUDIO_INPUT_CHANNELS=1
export LISTEN_DURING_WAKE_SOUND=1
export UFP_CREDENTIALS_PATH=/data/ufp.json

if [[ "$(runtime_value '.debug_logging')" == "true" ]]; then
    export ENABLE_DEBUG=1
fi
if [[ -n "$WAKE_MODEL_OPTION" ]]; then
    export WAKE_MODEL="$WAKE_MODEL_OPTION"
fi

sources_ready() {
    local sources id

    sources="$(pactl list sources short 2>/dev/null | awk '{print $2}')" || return 1
    for id in "${CAMERA_IDS[@]}"; do
        grep -qx "$(camera_value "$id" mic_source)" <<<"$sources" || return 1
    done
}

log "Starting private PulseAudio server and camera microphone bridge."
/usr/local/bin/audio-bridge.sh &
PIDS+=("$!")

for _ in $(seq 1 30); do
    if sources_ready; then
        break
    fi
    sleep 1
done
sources_ready || die "The virtual camera microphone did not become ready."

ARBITER_SOCKET="${RUNTIME_DIR}/arbiter.sock"
ARBITRATION="$(runtime_value '.arbitration.enabled')"
HOOK="$(runtime_value '.hook')"

if [[ "$ARBITRATION" == "true" ]]; then
    log "Starting closest-camera selection."
    (
        cd "$PYTHON_DIR"
        exec "$LVA_PYTHON" -u -m ucv.arbiter "$UCV_RUNTIME_CONFIG" "$ARBITER_SOCKET"
    ) &
    PIDS+=("$!")

    for _ in $(seq 1 20); do
        if [[ -S "$ARBITER_SOCKET" ]]; then
            break
        fi
        sleep 0.5
    done
    [[ -S "$ARBITER_SOCKET" ]] || die "Closest-camera selection did not start."
fi

start_assistant() {
    local id="$1"
    local name preferences_file

    name="$(camera_value "$id" name)"
    preferences_file="$(camera_value "$id" preferences_file)"

    log "Starting Linux Voice Assistant as ${name}."
    (
        # Linux Voice Assistant derives its ESPHome identity from MAC_ADDRESS.
        export CLIENT_NAME="$name"
        export PREFERENCES_FILE="$preferences_file"
        export MAC_ADDRESS PORT PERIPHERAL_HOST PERIPHERAL_PORT
        export AUDIO_INPUT_DEVICE AUDIO_OUTPUT_DEVICE
        MAC_ADDRESS="$(camera_value "$id" mac)"
        PORT="$(camera_value "$id" esphome_port)"
        PERIPHERAL_HOST="$(camera_value "$id" peripheral_host)"
        PERIPHERAL_PORT="$(camera_value "$id" peripheral_port)"
        AUDIO_INPUT_DEVICE="$(camera_value "$id" mic_source)"
        AUDIO_OUTPUT_DEVICE="pulse/$(camera_value "$id" out_sink)"

        if [[ "$HOOK" == "true" ]]; then
            # Loads ucv/lva_hook.py into this assistant (see sitecustomize.py).
            export PYTHONPATH="${PYTHON_DIR}${PYTHONPATH:+:$PYTHONPATH}"
            export UCV_CAMERA_ID="$id"
            export UCV_CAMERA_NAME="$name"
            export UCV_OUT_SINK UCV_ENERGY_WINDOW_MS UCV_DECISION_TIMEOUT_MS
            export UCV_LISTENING_TIMEOUT_S UCV_PREROLL_MS
            UCV_OUT_SINK="$(camera_value "$id" out_sink)"
            UCV_ENERGY_WINDOW_MS="$(runtime_value '.arbitration.energy_window_ms')"
            UCV_DECISION_TIMEOUT_MS="$(runtime_value '.arbitration.window_ms + 500')"
            UCV_LISTENING_TIMEOUT_S="$(runtime_value '.listening_timeout_s')"
            UCV_PREROLL_MS="$(runtime_value '.preroll_ms')"
            if [[ "$ARBITRATION" == "true" ]]; then
                export UCV_ARBITER_SOCKET="$ARBITER_SOCKET"
            fi
        fi

        cd /app
        if [[ "$LEGACY" == "true" ]]; then
            exec ./docker-entrypoint.sh
        fi

        # Several assistants share one log: label each line with its camera.
        mkdir -p "$(dirname "$preferences_file")"
        exec ./docker-entrypoint.sh > >(sed -u "s/^/[${id}] /") 2>&1
    ) &
    PIDS+=("$!")
}

for id in "${CAMERA_IDS[@]}"; do
    start_assistant "$id"
done

if [[ "$ARBITRATION" == "true" && "$(runtime_value '.arbitration.presence')" == "protect" ]]; then
    # The speaker bridge also reports which cameras currently see a person.
    export UCV_PRESENCE_SOCKET="$ARBITER_SOCKET"
fi

log "Starting UniFi Protect speaker talkback bridge."
node /opt/unifi-camera-voice/speaker-bridge.mjs &
PIDS+=("$!")

set +e
wait -n "${PIDS[@]}"
STATUS=$?
set -e
die "A required process exited with status ${STATUS}; restarting the add-on."
