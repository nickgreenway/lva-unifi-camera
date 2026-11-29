"""The arbitration service over real Unix sockets, with a short window to keep the tests fast."""

import asyncio
import json
import os
import stat
import tempfile
from pathlib import Path

import pytest

from ucv.arbiter import ArbiterService, build_arbiter, serve

LIVING = "camera_1"
KITCHEN = "camera_2"


def runtime(**arbitration):
    settings = {
        "enabled": True,
        "window_ms": 60,
        "tie_margin_db": 3.0,
        "confidence_weight_db": 6.0,
        "energy_window_ms": 1000,
        "echo_tail_ms": 3000,
        "presence": "protect",
        "presence_hold_s": 10,
        "log_decisions": True,
    }
    settings.update(arbitration)
    return {
        "arbitration": settings,
        "cameras": [
            {"id": LIVING, "name": "Living Room", "group": "default", "gain_offset_db": 0.0},
            {"id": KITCHEN, "name": "Kitchen", "group": "default", "gain_offset_db": 0.0},
        ],
    }


class Client:
    opened = []

    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        Client.opened.append(self)

    @classmethod
    async def connect(cls, path, camera=None):
        client = cls(*await asyncio.open_unix_connection(path))
        if camera is not None:
            await client.send({"type": "hello", "camera": camera})
            # Let the service register this camera before the scenario continues;
            # connections are independent, so their messages are not ordered.
            await asyncio.sleep(0.03)
        return client

    async def send(self, message):
        self.writer.write((json.dumps(message) + "\n").encode())
        await self.writer.drain()

    async def raw(self, data):
        self.writer.write(data)
        await self.writer.drain()

    async def decision(self, timeout=2.0):
        return json.loads(await asyncio.wait_for(self.reader.readline(), timeout))

    async def heard(self, seq, level, confidence=None, cutoff=None, phrase="Hey Jarvis"):
        await self.send({"type": "detection", "seq": seq, "phrase": phrase, "rms_dbfs": level, "confidence": confidence, "cutoff": cutoff})

    async def close(self):
        if not self.writer.is_closing():
            self.writer.close()
            await self.writer.wait_closed()


def with_service(scenario, **arbitration):
    """Run `scenario(path, log_lines)` against a live service on a temporary socket."""

    async def main():
        # Unix socket paths are short; pytest's tmp_path can exceed the limit.
        with tempfile.TemporaryDirectory(prefix="ucv", dir="/tmp") as directory:
            path = os.path.join(directory, "arbiter.sock")
            config = runtime(**arbitration)
            lines = []
            service = ArbiterService(
                build_arbiter(config),
                names={camera["id"]: camera["name"] for camera in config["cameras"]},
                log=lines.append,
                log_decisions=config["arbitration"]["log_decisions"],
            )
            server = await asyncio.start_unix_server(service.handle_client, path=path)
            Client.opened = []
            try:
                await scenario(path, lines)
            finally:
                # A server only finishes closing once its clients have gone.
                for client in Client.opened:
                    await client.close()
                server.close()
                await asyncio.wait_for(server.wait_closed(), 2)

    asyncio.run(main())


def test_the_camera_that_heard_it_better_answers():
    async def scenario(path, lines):
        living = await Client.connect(path, LIVING)
        kitchen = await Client.connect(path, KITCHEN)
        await living.heard(1, -34.0, confidence=0.9, cutoff=0.8)
        await kitchen.heard(7, -23.0, confidence=0.99, cutoff=0.8)

        lost, won = await living.decision(), await kitchen.decision()

        assert lost == {"type": "decision", "seq": 1, "grant": False, "reason": "lost", "winner": KITCHEN}
        assert won == {"type": "decision", "seq": 7, "grant": True, "reason": "won", "winner": KITCHEN}

        (line,) = [line for line in lines if "answers" in line]
        assert line.startswith('"Hey Jarvis": camera_2 (Kitchen) answers | camera_2 score -17.3 dB, level -23.0 dBFS, confidence 0.990 (95% above cutoff)')
        assert "camera_1 score -31.0 dB, level -34.0 dBFS, confidence 0.900 (50% above cutoff)" in line
        assert "ms apart" in line

    with_service(scenario)


def test_a_lone_detection_is_granted_after_the_window():
    async def scenario(path, lines):
        living = await Client.connect(path, LIVING)
        await Client.connect(path, KITCHEN)
        started = asyncio.get_running_loop().time()
        await living.heard(1, -30.0)

        decision = await living.decision()

        assert decision["grant"] is True
        assert asyncio.get_running_loop().time() - started >= 0.05
        assert any("no other camera heard it" in line for line in lines)

    with_service(scenario)


def test_a_camera_in_a_conversation_keeps_it():
    """The case from the first real test: one camera is in a follow-up turn, the other hears "Hey Jarvis"."""

    async def scenario(path, lines):
        living = await Client.connect(path, LIVING)
        kitchen = await Client.connect(path, KITCHEN)
        await kitchen.send({"type": "state", "state": "speaking"})
        await kitchen.send({"type": "state", "state": "listening"})  # reply ended in a question
        await asyncio.sleep(0.05)

        await living.heard(3, -15.0, confidence=1.0, cutoff=0.8)
        decision = await living.decision()

        assert decision == {"type": "decision", "seq": 3, "grant": False, "reason": "busy", "winner": None}
        (line,) = [line for line in lines if line.startswith("suppressed")]
        assert line.startswith("suppressed camera_1 (Living Room): camera_2 (Kitchen) in active conversation (listening) | level -15.0 dBFS")

    with_service(scenario)


@pytest.mark.parametrize("state", ["thinking", "speaking"])
def test_the_suppression_line_names_the_conversation_state(state):
    async def scenario(path, lines):
        living = await Client.connect(path, LIVING)
        kitchen = await Client.connect(path, KITCHEN)
        await kitchen.send({"type": "state", "state": "listening"})
        await kitchen.send({"type": "state", "state": state})
        await asyncio.sleep(0.05)

        await living.heard(1, -15.0)
        await living.decision()

        assert any(line.startswith(f"suppressed camera_1 (Living Room): camera_2 (Kitchen) in active conversation ({state})") for line in lines)

    with_service(scenario)


def test_the_echo_guard_and_duplicates_are_explained_in_the_log():
    async def scenario(path, lines):
        living = await Client.connect(path, LIVING)
        kitchen = await Client.connect(path, KITCHEN)
        await kitchen.heard(1, -20.0)
        await living.heard(1, -30.0)
        assert (await kitchen.decision())["grant"] is True
        assert (await living.decision())["grant"] is False

        await kitchen.send({"type": "state", "state": "listening"})
        await kitchen.send({"type": "state", "state": "idle"})  # nothing spoken
        await asyncio.sleep(0.05)
        await living.heard(2, -30.0)
        assert (await living.decision())["reason"] == "duplicate"

        await kitchen.send({"type": "state", "state": "speaking"})
        await kitchen.send({"type": "state", "state": "idle"})
        await asyncio.sleep(0.05)
        await living.heard(3, -30.0)
        assert (await living.decision())["reason"] == "busy"

        suppressed = [line for line in lines if line.startswith("suppressed")]
        assert suppressed[0].startswith("suppressed camera_1 (Living Room): duplicate, this wake word was just decided")
        assert "ms after the last decision" in suppressed[0]
        assert suppressed[1].startswith("suppressed camera_1 (Living Room): echo guard, a reply just ended")

    with_service(scenario)


def test_a_camera_that_disconnects_frees_the_conversation():
    async def scenario(path, lines):
        living = await Client.connect(path, LIVING)
        kitchen = await Client.connect(path, KITCHEN)
        await kitchen.send({"type": "state", "state": "listening"})
        await asyncio.sleep(0.05)

        await kitchen.close()
        await asyncio.sleep(0.05)
        await living.heard(1, -30.0)

        assert (await living.decision())["grant"] is True
        assert "camera_2 (Kitchen) disconnected" in lines

    with_service(scenario)


def test_person_presence_from_another_connection_breaks_a_tie():
    async def scenario(path, lines):
        living = await Client.connect(path, LIVING)
        kitchen = await Client.connect(path, KITCHEN)
        bridge = await Client.connect(path)
        await bridge.send({"type": "presence", "camera": LIVING, "person": True})
        await asyncio.sleep(0.05)

        await kitchen.heard(1, -25.0)
        await living.heard(1, -26.5)

        assert (await living.decision())["grant"] is True
        assert (await kitchen.decision())["grant"] is False
        (line,) = [line for line in lines if "answers" in line]
        assert "tie broken by presence" in line
        assert "camera_1 score -26.5 dB, level -26.5 dBFS, sees a person" in line
        assert "camera_2 score -25.0 dB, level -25.0 dBFS |" in line

    with_service(scenario)


def test_garbage_on_the_socket_is_ignored():
    async def scenario(path, lines):
        living = await Client.connect(path, LIVING)
        await living.raw(b"not json\n[1, 2]\n{\"type\": \"detection\"}\n{\"type\": \"detection\", \"seq\": \"x\", \"rms_dbfs\": -30}\n")
        await living.heard(5, -30.0)

        assert (await living.decision())["seq"] == 5

    with_service(scenario)


def test_a_detection_before_hello_is_not_attributed_to_anyone():
    async def scenario(path, lines):
        stranger = await Client.connect(path)
        await stranger.heard(1, -30.0)

        with pytest.raises(asyncio.TimeoutError):
            await stranger.decision(timeout=0.2)

    with_service(scenario)


def test_decision_logging_can_be_switched_off():
    async def scenario(path, lines):
        living = await Client.connect(path, LIVING)
        await living.heard(1, -30.0)
        await living.decision()

        assert not any("answers" in line for line in lines)

    with_service(scenario, log_decisions=False)


def test_settings_are_converted_from_the_add_on_options():
    arbiter = build_arbiter(runtime(window_ms=400, tie_margin_db=1.5, confidence_weight_db=4, echo_tail_ms=2500, presence_hold_s=20))

    assert arbiter.settings.window_s == pytest.approx(0.4)
    assert arbiter.settings.tie_margin_db == 1.5
    assert arbiter.settings.confidence_weight_db == 4.0
    assert arbiter.settings.echo_tail_s == pytest.approx(2.5)
    assert arbiter.settings.presence_hold_s == 20.0


def test_serve_replaces_a_stale_socket_and_keeps_it_private(capsys):
    async def main():
        with tempfile.TemporaryDirectory(prefix="ucv", dir="/tmp") as directory:
            path = Path(directory) / "run" / "arbiter.sock"
            path.parent.mkdir()
            path.write_text("stale")
            ready = asyncio.Event()
            task = asyncio.ensure_future(serve(runtime(), path, ready))
            await asyncio.wait_for(ready.wait(), 2)

            assert stat.S_ISSOCK(path.stat().st_mode)
            assert stat.S_IMODE(path.stat().st_mode) == 0o600

            client = await Client.connect(str(path), LIVING)
            await client.heard(1, -30.0)
            assert (await client.decision())["grant"] is True
            await client.close()

            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(main())
    assert "[arbiter] ready: 2 cameras, window 60 ms, tie margin 3 dB, echo guard 3000 ms" in capsys.readouterr().out
