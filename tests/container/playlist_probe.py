"""Prove, inside the add-on image, that a two-file announcement plays with the hook loaded.

Run by ./test-addon.sh with the image's own Python and the add-on's PulseAudio
server. A local web server stands in for Home Assistant. Its "message" file is
only served to a request that arrives within a second of the chime request;
later it answers 404. That reproduces the field failure: stock Linux Voice
Assistant asks for the second file only after the chime has finished playing.

  1. Stock LVA (no hook): the message fails, with the misleading youtube-dl error.
  2. With the hook: the message is fetched at once and plays from a local copy.
  3. With the hook and a file that is really missing: the log names the HTTP error.
"""

import http.server
import json
import logging
import os
import subprocess
import sys
import threading
import time

PYTHON_DIR = "/opt/unifi-camera-voice/python"
SOUNDS = "/app/sounds"
PORT = 8097


def play(case):
    """One player process. Prints a single JSON line."""
    records = []

    class Collect(logging.Handler):
        def emit(self, record):
            records.append(f"{record.name} {record.levelname}: {record.getMessage()}")

    logging.basicConfig(level=logging.INFO, handlers=[Collect()])

    requests = []
    chime_at = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            now = time.time()
            path = self.path
            if path == "/chime.flac":
                chime_at.append(now)
                name = "wake_word_triggered.flac"
            elif path == "/prompt-only/message.flac" and chime_at and now - chime_at[0] < 1.0:
                name = "timer_finished.flac"
            else:
                requests.append([path, 404])
                self.send_error(404)
                return

            requests.append([path, 200])
            data = open(os.path.join(SOUNDS, name), "rb").read()
            self.send_response(200)
            self.send_header("Content-Type", "audio/flac")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    import linux_voice_assistant.satellite  # noqa: F401  (the hook, when armed, installs here)
    from linux_voice_assistant.mpv_player import MpvMediaPlayer

    base = f"http://127.0.0.1:{PORT}"
    second = "/missing.flac" if case == "missing" else "/prompt-only/message.flac"
    player = MpvMediaPlayer(device="pulse/ucv_camera_1_out")
    done = threading.Event()
    started = time.time()
    player.play([f"{base}/chime.flac", base + second], done_callback=done.set)
    finished = done.wait(30)

    print(json.dumps({"finished": finished, "seconds": round(time.time() - started, 1), "requests": requests, "log": records}), flush=True)


def run(case, hook):
    environment = dict(os.environ)
    environment.pop("UCV_CAMERA_ID", None)
    if hook:
        environment.update(PYTHONPATH=PYTHON_DIR, UCV_CAMERA_ID="camera_1", UCV_CAMERA_NAME="Probe", UCV_OUT_SINK="ucv_camera_1_out")
    process = subprocess.run([sys.executable, __file__, "--play", case], env=environment, capture_output=True, text=True, timeout=90, check=False)
    lines = [line for line in process.stdout.splitlines() if line.startswith("{")]
    if process.returncode != 0 or not lines:
        raise SystemExit(f"player process failed (exit {process.returncode}):\n{process.stdout}\n{process.stderr}")
    return json.loads(lines[-1])


def check(condition, message, result):
    if not condition:
        raise SystemExit(f"PLAYLIST PROBE FAILED: {message}\n{json.dumps(result, indent=2)}")
    print(f"ok: {message}")


def main():
    stock = run("prompt", hook=False)
    failed = [line for line in stock["log"] if "Playback failed" in line]
    check(stock["finished"] and failed and "ytdl_hook" in failed[0], "1. stock LVA loses the second file and blames youtube-dl", stock)
    check(["/prompt-only/message.flac", 404] in stock["requests"], "1. because it asks for it only after the chime has played", stock)

    fixed = run("prompt", hook=True)
    check(fixed["finished"] and not [line for line in fixed["log"] if "Playback failed" in line], "2. with the hook both files play", fixed)
    check(fixed["requests"].count(["/prompt-only/message.flac", 200]) == 1 and ["/prompt-only/message.flac", 404] not in fixed["requests"], "2. the second file is requested once, at once", fixed)
    check(any("Announcement on camera_1 (Probe) has 2 files: [1] http://127.0.0.1" in line for line in fixed["log"]), "2. the log lists the exact URLs received", fixed)
    check(any("Playing file 2 on camera_1 (Probe) from a local copy" in line for line in fixed["log"]), "2. the log says the second file played from a local copy", fixed)
    check(fixed["seconds"] > stock["seconds"] + 1, "2. and it takes as long as two files do", fixed)

    missing = run("missing", hook=True)
    check(any("File 2 on camera_1 (Probe) could not be fetched (HTTP 404 Not Found)" in line for line in missing["log"]), "3. a file that is really missing is reported with its HTTP error", missing)
    failed = [line for line in missing["log"] if "Playback failed" in line]
    check(missing["finished"] and failed and "ytdl_hook" not in failed[0], "3. and the player's own error is no longer the youtube-dl one", missing)
    print(f"   player error now reads: {failed[0]}")

    print("PLAYLIST PROBE PASSED")


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--play":
        play(sys.argv[2])
    else:
        main()
