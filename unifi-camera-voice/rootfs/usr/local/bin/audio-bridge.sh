#!/usr/bin/env bash
set -uo pipefail

: "${UCV_RUNTIME_CONFIG:?UCV_RUNTIME_CONFIG is required}"
PULSE_DIR="${PULSE_DIR:-/run/pulse}"
PA_PID=
STREAM_PIDS=()

camera_value() {
    jq -r --arg id "$1" --arg key "$2" \
        '.cameras[] | select(.id == $id) | .[$key]' "$UCV_RUNTIME_CONFIG"
}

cleanup() {
    local pid

    trap - EXIT INT TERM
    for pid in "${STREAM_PIDS[@]}"; do
        kill -TERM "$pid" 2>/dev/null || true
    done
    [[ -n "$PA_PID" ]] && kill -TERM "$PA_PID" 2>/dev/null || true
    wait 2>/dev/null || true
}

trap cleanup EXIT INT TERM

MIC_RATE="$(jq -r '.mic_rate' "$UCV_RUNTIME_CONFIG")"
mapfile -t CAMERA_IDS < <(jq -r '.cameras[].id' "$UCV_RUNTIME_CONFIG")
(( ${#CAMERA_IDS[@]} > 0 )) ||
    { echo "[audio-bridge] ERROR: no cameras are configured" >&2; exit 1; }

mkdir -p "$PULSE_DIR"
rm -f "${PULSE_DIR}/native" "${PULSE_DIR}/pulse/pid"
export XDG_RUNTIME_DIR="$PULSE_DIR"
export HOME=/root

# One null sink (speaker path) and one pipe source (microphone) per camera.
PA_MODULES=(
    --load="module-native-protocol-unix auth-anonymous=1 socket=${PULSE_DIR}/native"
)
DEFAULT_SINK=
for id in "${CAMERA_IDS[@]}"; do
    source_name="$(camera_value "$id" mic_source)"
    sink_name="$(camera_value "$id" out_sink)"
    source_description="$source_name"
    [[ "$source_name" == "camera_mic" ]] && source_description=UniFi_Camera_Mic
    [[ -z "$DEFAULT_SINK" ]] && DEFAULT_SINK="$sink_name"

    rm -f "${PULSE_DIR}/${source_name}.fifo"
    PA_MODULES+=(
        --load="module-null-sink sink_name=${sink_name} sink_properties=device.description=${sink_name}"
        --load="module-pipe-source source_name=${source_name} file=${PULSE_DIR}/${source_name}.fifo format=s16le rate=${MIC_RATE} channels=1 source_properties=device.description=${source_description}"
    )
done

echo "[audio-bridge] starting PulseAudio"
pulseaudio -n --daemonize=no --exit-idle-time=-1 --disallow-exit \
    --log-target=stderr --log-level=notice \
    "${PA_MODULES[@]}" &
PA_PID=$!

for _ in $(seq 1 30); do
    [[ -S "${PULSE_DIR}/native" ]] && break
    sleep 1
done
chmod -R a+rwX "$PULSE_DIR" 2>/dev/null || true

export PULSE_SERVER="unix:${PULSE_DIR}/native"
pactl set-default-sink "$DEFAULT_SINK" 2>/dev/null || true
pactl info >/dev/null 2>&1 ||
    { echo "[audio-bridge] ERROR: PulseAudio did not start" >&2; exit 1; }

if (( ${#CAMERA_IDS[@]} == 1 )); then
    echo "[audio-bridge] virtual microphone is ready"
else
    echo "[audio-bridge] ${#CAMERA_IDS[@]} virtual microphones are ready"
fi

# ffmpeg names its input when it fails. The URL can carry credentials, so it
# must not reach the log.
redact_urls() {
    sed -u -E 's#rtsps?://[^[:space:]]+#<rtsp-url>#g'
}

stream_camera() {
    local id="$1"
    local label="$2"
    local url fifo ffmpeg_pid=

    url="$(camera_value "$id" rtsp_url)"
    fifo="${PULSE_DIR}/$(camera_value "$id" mic_source).fifo"
    trap '[[ -n "$ffmpeg_pid" ]] && kill -TERM "$ffmpeg_pid" 2>/dev/null; exit 0' INT TERM

    while true; do
        echo "[audio-bridge] ${label}connecting to configured RTSP(S) stream"
        ffmpeg -hide_banner -loglevel warning -nostdin -y \
            -rtsp_transport tcp -fflags nobuffer -flags low_delay \
            -i "$url" \
            -vn -ac 1 -ar "$MIC_RATE" -f s16le "$fifo" 2> >(redact_urls >&2) &
        ffmpeg_pid=$!
        wait "$ffmpeg_pid" || true
        ffmpeg_pid=

        echo "[audio-bridge] ${label}RTSP stream stopped; reconnecting in 3 seconds"
        sleep 3
    done
}

# Each camera reconnects on its own, so one stream dropping never stalls another.
for id in "${CAMERA_IDS[@]}"; do
    label=
    (( ${#CAMERA_IDS[@]} > 1 )) && label="${id}: "
    stream_camera "$id" "$label" &
    STREAM_PIDS+=("$!")
done

wait "$PA_PID"
echo "[audio-bridge] ERROR: PulseAudio exited" >&2
exit 1
