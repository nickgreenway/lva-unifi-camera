"""Prove, inside the add-on image, that the hook gates the real Linux Voice Assistant.

Run by ./test-addon.sh with the image's own Python. Each "camera" is a separate
process that imports the pinned `linux_voice_assistant.satellite` with the hook
armed exactly as the add-on arms it (sitecustomize + environment), builds a
satellite object without a Home Assistant connection, feeds it audio and calls
LVA's real `wakeup`. Whether LVA's own wake-up code then ran is the result.

Scenarios:
  A. Two cameras hear the wake word together: only the louder one wakes.
  B. One camera is in a conversation: the other ignores the wake word.
  C. No arbitration service: the camera wakes anyway (fail open).
  D. A camera stuck in "listening" is reset by the watchdog, using LVA's own
     clean-up, and the other camera can answer again.
"""

import json
import os
import struct
import subprocess
import sys
import tempfile
import time
from collections import deque
from types import SimpleNamespace

PYTHON_DIR = "/opt/unifi-camera-voice/python"
RUNTIME_CONFIG = "/run/ucv/config.json"


def camera(camera_id, amplitude, start_at, hold_seconds):
    """One camera process. Prints a single JSON line when it finishes."""
    import linux_voice_assistant.satellite as satellite  # the hook installs here

    from ucv import lva_hook

    protocol = satellite.VoiceSatelliteProtocol
    hook = lva_hook.armed()
    assert hook is not None, "the hook was not armed"
    assert protocol.wakeup.__qualname__.startswith("Hook.install"), "the hook did not wrap LVA's wakeup"

    class Player:
        def __init__(self):
            self.played = []

        def play(self, url, done_callback=None):
            self.played.append(url)

        def duck(self):
            pass

        def unduck(self):
            pass

        def stop(self):
            pass

    sent = []
    player = Player()
    # A real satellite object, minus the Home Assistant connection.
    assistant = object.__new__(protocol)
    assistant.state = SimpleNamespace(
        muted=False,
        satellite=assistant,
        peripheral_api=None,
        listen_during_wake_sound=True,
        tts_player=player,
        music_player=Player(),
        wakeup_sound="wake-chime",
        active_wake_words=set(),
        stop_word=SimpleNamespace(id="stop"),
        pipeline_ended_sound=None,
        continue_conversation_delay=0.5,
    )
    assistant._continue_conversation = False
    assistant._pipeline_active = False
    assistant._is_streaming_audio = False
    assistant._writelines = sent.append
    assistant._loop = None
    assistant._loop_thread_id = None

    link = hook._link
    deadline = time.time() + 5
    while link is not None and not link.connected and time.time() < deadline:
        time.sleep(0.05)

    time.sleep(max(0.0, start_at - time.time()))
    chunk = struct.pack("<1024h", *[amplitude if index % 2 else -amplitude for index in range(1024)])
    for _ in range(16):
        assistant.handle_audio(chunk)
    assistant.wakeup(SimpleNamespace(wake_word="Hey Jarvis", probability_cutoff=0.8, _probabilities=deque([0.95] * 5), sliding_window_size=5, stride=3))
    asked_at = time.time()
    assistant.handle_audio(chunk)  # speech that continues while the decision is pending

    time.sleep(1.2)
    woke = bool(assistant._pipeline_active and player.played == ["wake-chime"] and sent)
    messages = len(sent)
    audio_bytes = sum(len(part) for packet in sent for part in packet)

    time.sleep(hold_seconds)
    idle_again = not assistant._pipeline_active and not assistant._is_streaming_audio
    print(
        json.dumps(
            {
                "camera": camera_id,
                "woke": woke,
                "messages_to_home_assistant": messages,
                "bytes_to_home_assistant": audio_bytes,
                "asked_at": asked_at,
                "idle_after_hold": idle_again,
                "messages_after_hold": len(sent),
            }
        ),
        flush=True,
    )


def spawn(camera_id, amplitude, start_at, hold_seconds, socket_path, listening_timeout=0):
    environment = dict(os.environ)
    environment.update(
        PYTHONPATH=PYTHON_DIR,
        UCV_CAMERA_ID=camera_id,
        UCV_CAMERA_NAME=f"Probe {camera_id}",
        UCV_OUT_SINK=f"ucv_{camera_id}_out",
        UCV_ARBITER_SOCKET=socket_path,
        UCV_DECISION_TIMEOUT_MS="750",
        UCV_PREROLL_MS="400",
        UCV_LISTENING_TIMEOUT_S=str(listening_timeout),
    )
    return subprocess.Popen(
        [sys.executable, __file__, "--camera", camera_id, str(amplitude), str(start_at), str(hold_seconds)],
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def result(process):
    output, errors = process.communicate(timeout=30)
    lines = [line for line in output.splitlines() if line.startswith("{")]
    if process.returncode != 0 or not lines:
        raise SystemExit(f"probe camera failed (exit {process.returncode}):\n{output}\n{errors}")
    return json.loads(lines[-1])


def with_arbiter(scenario):
    with tempfile.TemporaryDirectory(prefix="ucv-probe") as directory:
        socket_path = os.path.join(directory, "arbiter.sock")
        arbiter = subprocess.Popen(
            [sys.executable, "-u", "-m", "ucv.arbiter", RUNTIME_CONFIG, socket_path],
            cwd=PYTHON_DIR,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            deadline = time.time() + 10
            while not os.path.exists(socket_path):
                if time.time() > deadline or arbiter.poll() is not None:
                    raise SystemExit("the arbitration service did not start")
                time.sleep(0.1)
            scenario(socket_path)
        finally:
            arbiter.terminate()
            log, _ = arbiter.communicate(timeout=10)
            print(log, end="")


def check(condition, message):
    if not condition:
        raise SystemExit(f"ARBITRATION PROBE FAILED: {message}")
    print(f"ok: {message}")


def main():
    def together(socket_path):
        start_at = time.time() + 4
        quiet = spawn("camera_1", 300, start_at, 0, socket_path)
        loud = spawn("camera_2", 6000, start_at, 0, socket_path)
        quiet, loud = result(quiet), result(loud)
        check(loud["woke"] and not quiet["woke"], "A. both hear the wake word: only the louder camera runs LVA's wake-up")
        check(loud["messages_to_home_assistant"] >= 2, "A. the winner sends its request and earlier audio ahead of the live stream")
        # The detector's lag is 150 ms: 4.8 kB of 16 kHz 16-bit audio. One 64 ms block (2 kB)
        # arrives while deciding. Anything near 400 ms (12.8 kB) would include the wake word's tail.
        check(4800 <= loud["bytes_to_home_assistant"] < 9000, "A. that is the audio since the wake word ended, and none of the wake word")
        check(quiet["bytes_to_home_assistant"] == 0, "A. the loser sends Home Assistant nothing at all")

    def conversation(socket_path):
        start_at = time.time() + 4
        talking = spawn("camera_2", 300, start_at, 5, socket_path)
        late = spawn("camera_1", 6000, start_at + 2.5, 0, socket_path)
        talking, late = result(talking), result(late)
        check(talking["woke"], "B. a camera alone wakes after the window")
        check(not late["woke"], "B. while it is in a conversation, the other camera ignores the wake word, however loud")

    def stuck(socket_path):
        start_at = time.time() + 4
        # Home Assistant never responds, so this camera would listen forever.
        frozen = spawn("camera_2", 6000, start_at, 5, socket_path, listening_timeout=2)
        later = spawn("camera_1", 300, start_at + 5, 0, socket_path)
        frozen, later = result(frozen), result(later)
        check(frozen["woke"] and frozen["idle_after_hold"], "D. a camera stuck in listening is reset to idle by the watchdog")
        check(frozen["messages_after_hold"] > frozen["messages_to_home_assistant"], "D. the reset tells Home Assistant to drop the run")
        check(later["woke"], "D. after the reset the other camera can answer")

    with_arbiter(together)
    with_arbiter(conversation)
    with_arbiter(stuck)

    alone = result(spawn("camera_1", 300, time.time() + 4, 0, "/nonexistent/arbiter.sock"))
    check(alone["woke"], "C. with no arbitration service the camera still wakes")

    print("ARBITRATION PROBE PASSED")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--camera":
        camera(sys.argv[2], int(sys.argv[3]), float(sys.argv[4]), float(sys.argv[5]))
    else:
        main()
