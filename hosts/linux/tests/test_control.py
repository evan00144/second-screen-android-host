"""0.24 protocol: negotiation, client control packets, and the session loop."""

import json
import math
import select
import socket
import struct
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from extendo import protocol, server  # noqa: E402
from extendo.pipeline import EncodedFrame  # noqa: E402
from test_wifi import HELLO, _FakeDisplay, _free_port  # noqa: E402

ALL_FEATURES = ["input", "report", "keyframe-request", "input-state"]


def client_packet(control_type, body=b""):
    payload = struct.pack("<I", control_type) + body
    return protocol.HEADER.pack(protocol.MAGIC, protocol.CONTROL_LENGTH_FLAG | len(payload), 0, 123) + payload


def touch(action, slot, x, y):
    return client_packet(protocol.CONTROL_TOUCH, struct.pack("<BBHff", action, slot, 0, x, y))


def pointer(kind, button, pressed, x, y, dx=0.0, dy=0.0):
    return client_packet(protocol.CONTROL_POINTER,
                         struct.pack("<BBBBffff", kind, button, pressed, 0, x, y, dx, dy))


def report(last_received, last_rendered, received=10, rendered=10):
    return client_packet(protocol.CONTROL_RECEIVER_REPORT,
                         struct.pack("<QQIIIIII", last_received, last_rendered, received, rendered,
                                     0, 1, 4000, 9000))


class ParserTests(unittest.TestCase):
    def setUp(self):
        self.parser = protocol.ClientPacketParser()

    def test_decodes_every_type(self):
        data = (touch(0, 3, 0.25, 0.75) + pointer(2, 0, 0, 0.5, 0.5, 0.0, -1.5)
                + client_packet(protocol.CONTROL_KEYFRAME_REQUEST) + report(9, 7)
                + protocol.heartbeat_packet())
        messages = self.parser.feed(data)
        self.assertEqual(messages[0], protocol.Touch(0, 3, 0.25, 0.75))
        self.assertEqual(messages[1].kind, protocol.POINTER_SCROLL)
        self.assertEqual(messages[1].scroll_dy, -1.5)
        self.assertIsInstance(messages[2], protocol.KeyframeRequest)
        self.assertEqual((messages[3].last_received_id, messages[3].last_rendered_id), (9, 7))
        self.assertEqual(len(messages), 4)

    def test_split_reads_and_unknown_types(self):
        data = client_packet(99, b"future") + touch(1, 0, 0.125, 0.25)
        self.assertEqual(self.parser.feed(data[:10]), [])
        self.assertEqual(self.parser.feed(data[10:30]), [])
        self.assertEqual(self.parser.feed(data[30:]), [protocol.Touch(1, 0, 0.125, 0.25)])

    def test_clamps_coordinates(self):
        message = self.parser.feed(touch(0, 0, -0.5, 7.0))[0]
        self.assertEqual((message.x, message.y), (0.0, 1.0))

    def test_rejects_malformed_packets(self):
        bad = [
            protocol.HEADER.pack(0x12345678, protocol.CONTROL_LENGTH_FLAG | 4, 0, 0) + b"\0" * 4,
            protocol.video_header(1, 0, 4) + b"\0" * 4,
            protocol.HEADER.pack(protocol.MAGIC, protocol.CONTROL_LENGTH_FLAG | 300, 0, 0),
            touch(0, 10, 0.5, 0.5),
            touch(4, 0, 0.5, 0.5),
            touch(0, 0, math.nan, 0.5),
            pointer(1, 7, 1, 0.5, 0.5),
            pointer(2, 0, 0, 0.5, 0.5, math.inf, 0.0),
            client_packet(protocol.CONTROL_TOUCH, b"\0\0"),
        ]
        for data in bad:
            with self.subTest(data=data[:8].hex()), self.assertRaises(protocol.ProtocolError):
                protocol.ClientPacketParser().feed(data)


class NegotiationTests(unittest.TestCase):
    def test_old_hello_has_no_features(self):
        hello = protocol.client_hello_from(dict(HELLO))
        self.assertEqual(hello.features, frozenset())
        self.assertEqual(hello.decoders, ("h264",))

    def test_features_and_decoders(self):
        hello = protocol.client_hello_from(dict(
            HELLO, decoder=["H265", "vp9", "h264", "h265"], features=ALL_FEATURES + ["teleport", 3]))
        self.assertEqual(hello.decoders, ("h265", "h264"))
        self.assertEqual(hello.features, frozenset(ALL_FEATURES))

    def test_server_hello(self):
        self.assertNotIn("features", json.loads(protocol.server_hello(1, 1, 60, 1)))
        reply = json.loads(protocol.server_hello(1, 1, 60, 1, features=frozenset({"report", "input"})))
        self.assertEqual(reply["features"], ["input", "report"])

    def test_input_state_packet(self):
        packet = protocol.input_state_packet(True, False)
        magic, length, frame_id, _ = protocol.HEADER.unpack_from(packet)
        self.assertEqual((magic, length, frame_id), (protocol.MAGIC, protocol.CONTROL_LENGTH_FLAG | 8, 0))
        self.assertEqual(struct.unpack_from("<II", packet, 24), (protocol.CONTROL_INPUT_STATE, 1))


class FrameQueueWakeTests(unittest.TestCase):
    def test_readable_while_frames_wait(self):
        queue = server.FrameQueue(3, lambda: None)
        self.addCleanup(queue.close)
        self.assertEqual(select.select([queue], [], [], 0)[0], [])
        queue.push(EncodedFrame(1, 0, b"x", True))
        self.assertEqual(select.select([queue], [], [], 0)[0], [queue])
        queue.clear_wake()
        self.assertEqual(select.select([queue], [], [], 0)[0], [])
        self.assertEqual(queue.pop_nowait().frame_id, 1)
        self.assertIsNone(queue.pop_nowait())
        queue.close()
        queue.wake()  # no-op once closed
        queue.push(EncodedFrame(2, 0, b"x", True))


class ReportRateTests(unittest.TestCase):
    def test_two_high_reports_back_off(self):
        display = _FakeDisplay(1920, 1200)
        clock = [1000.0]
        with mock.patch.object(server.time, "monotonic", lambda: clock[0]):
            rate = server._RateController(display, 8_000_000, 1_500_000, fps=60)
            clock[0] += 3.0
            rate.update(clock[0], 0)
            rate.on_report(10)
            clock[0] += 0.3
            rate.update(clock[0], 0)
            self.assertEqual(display.bitrate, 8_000_000)  # one report is not enough
            rate.on_report(10)
            clock[0] += 0.3
            rate.update(clock[0], 0)
            self.assertEqual(display.bitrate, 5_600_000)
            rate.on_report(2)
            for _ in range(20):
                clock[0] += 0.3
                rate.update(clock[0], 0)
            self.assertGreater(display.bitrate, 5_600_000)


class _CountingDisplay(_FakeDisplay):
    connector = "Meta-0"

    def __init__(self, width, height):
        super().__init__(width, height)
        self.keyframes = 0

    def request_keyframe(self, force=False):
        self.keyframes += 1


class _Manager:
    def __init__(self, *_args):
        self.display = None

    def codecs_for(self, decoders):
        return [codec for codec in decoders if codec in ("h264", "h265")] or ["h264"]

    def acquire(self, width, height, codecs=("h264",)):
        if self.display is None:
            self.display = _CountingDisplay(width, height)
            self.display.codec = codecs[0]
        return self.display

    def release(self, display):
        pass

    def shutdown(self):
        self.display = None


class _FakeInjector:
    def __init__(self):
        self.ready = False
        self.events = []
        self.released = 0
        self.stopped = False

    def ensure(self):
        self.ready = True
        return True

    def touch(self, event):
        self.events.append(event)

    def pointer(self, event):
        self.events.append(event)

    def release_all(self):
        self.released += 1

    def stop(self):
        self.stopped = True


class SessionLoopTests(unittest.TestCase):
    def setUp(self):
        self.config = server.HostConfig(port=_free_port(), linger_s=0.1)
        patcher = mock.patch.object(server, "DisplayManager", _Manager)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.injector = _FakeInjector()
        self.control = server.InputControl(lambda display: self.injector)
        self.states = []
        self.control.on_state = self.states.append
        self.host = server.Host(self.config, input_control=self.control)
        self.host.start()
        self.addCleanup(self.host.stop)

    def _connect(self, hello):
        sock = socket.create_connection(("127.0.0.1", self.config.port), timeout=5)
        self.addCleanup(sock.close)
        reader = sock.makefile("rb")
        sock.sendall(protocol.json_line(hello))
        return sock, reader, json.loads(reader.readline())

    @staticmethod
    def _next_control(reader, control_type):
        while True:
            magic, length, _frame_id, _ = protocol.HEADER.unpack(reader.read(protocol.HEADER_BYTES))
            assert magic == protocol.MAGIC
            payload = reader.read(length & ~protocol.CONTROL_LENGTH_FLAG)
            if length & protocol.CONTROL_LENGTH_FLAG and struct.unpack_from("<I", payload)[0] == control_type:
                return struct.unpack_from("<I", payload, 4)[0]

    @staticmethod
    def _wait(predicate, timeout=3.0):
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() > deadline:
                raise AssertionError("condition not met in time")
            time.sleep(0.01)

    def test_negotiated_session(self):
        sock, reader, reply = self._connect(dict(HELLO, features=ALL_FEATURES))
        self.assertEqual(reply["features"], sorted(ALL_FEATURES))
        display = self.host._manager.display
        # The first control packet comes from the stream loop, after the session is set up.
        self.assertEqual(self._next_control(reader, protocol.CONTROL_INPUT_STATE), 1)
        self.assertEqual(display.idr_interval_ms, server.SAFETY_IDR_INTERVAL_MS)
        self.assertEqual(self.states[-1], "on")

        sock.sendall(touch(0, 1, 0.5, 0.5) + touch(2, 1, 0.5, 0.5)
                     + client_packet(protocol.CONTROL_KEYFRAME_REQUEST) + report(1, 1))
        self._wait(lambda: len(self.injector.events) == 2 and display.keyframes >= 1)
        self.assertEqual(self.injector.events[0], protocol.Touch(0, 1, 0.5, 0.5))

        self.host.set_touch(False)
        self.assertEqual(self._next_control(reader, protocol.CONTROL_INPUT_STATE), 0)
        self.assertGreaterEqual(self.injector.released, 1)
        sock.sendall(touch(0, 2, 0.5, 0.5))
        self.host.set_locked(True)
        self.host.set_touch(True)
        self.assertEqual(self._next_control(reader, protocol.CONTROL_INPUT_STATE), protocol.INPUT_STATE_LOCKED)
        self.assertEqual(self.states[-1], "locked")
        self.host.set_locked(False)
        self.assertEqual(self._next_control(reader, protocol.CONTROL_INPUT_STATE), 1)
        self.assertEqual(len(self.injector.events), 2)  # nothing got through while off

        reader.close()  # the file object keeps the socket open otherwise
        sock.close()
        self._wait(lambda: self.injector.stopped)
        self._wait(lambda: self.states[-1] == "")

    def test_old_client_gets_0_23_behaviour(self):
        sock, reader, reply = self._connect(dict(HELLO))
        self.assertNotIn("features", reply)
        display = self.host._manager.display
        self.assertEqual(display.idr_interval_ms, self.config.idr_interval_ms)
        # Even a stray control packet is ignored without the feature.
        sock.sendall(client_packet(protocol.CONTROL_KEYFRAME_REQUEST) + touch(0, 0, 0.5, 0.5))
        time.sleep(0.2)
        self.assertEqual(display.keyframes, 0)
        self.assertEqual(self.injector.events, [])
        self.assertEqual(self.states, [])

    def test_hevc_when_the_client_lists_it(self):
        _, _, reply = self._connect(dict(HELLO, decoder=["h265", "h264"]))
        self.assertEqual(reply["codec"], "h265")

    def test_garbage_closes_the_session(self):
        sock, reader, _ = self._connect(dict(HELLO, features=ALL_FEATURES))
        sock.sendall(b"not a packet at all, definitely" * 2)
        sock.settimeout(5)
        self._wait(lambda: self.host.active_transport == "")


if __name__ == "__main__":
    unittest.main()
