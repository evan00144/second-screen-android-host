import hashlib
import json
import socket
import ssl
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from extendo import pairing, protocol, server  # noqa: E402
from extendo.adb import is_network_serial  # noqa: E402
from extendo.config import Settings  # noqa: E402
from extendo.pipeline import EncodedFrame  # noqa: E402
from extendo.tls import TlsIdentity  # noqa: E402

FINGERPRINT = bytes(range(32))


class Spake2Tests(unittest.TestCase):
    def test_right_pin_confirms_both_ways(self):
        x, big_x = pairing.client_start("123456")
        exchange = pairing.server_respond("123456", FINGERPRINT, big_x)
        expected_server, client = pairing.client_finish("123456", FINGERPRINT, x, big_x,
                                                        int(exchange.y_hex, 16))
        self.assertEqual(expected_server, exchange.server_confirm)
        self.assertEqual(client, exchange.client_confirm)

    def test_wrong_pin_or_other_certificate_fails(self):
        x, big_x = pairing.client_start("123456")
        exchange = pairing.server_respond("654321", FINGERPRINT, big_x)
        expected, _ = pairing.client_finish("123456", FINGERPRINT, x, big_x, int(exchange.y_hex, 16))
        self.assertNotEqual(expected, exchange.server_confirm)
        # Same PIN, but the device saw a different certificate (a man in the middle).
        exchange = pairing.server_respond("123456", FINGERPRINT, big_x)
        expected, _ = pairing.client_finish("123456", bytes(32), x, big_x, int(exchange.y_hex, 16))
        self.assertNotEqual(expected, exchange.server_confirm)

    def test_group_constants(self):
        self.assertEqual(pow(pairing.G, pairing.Q, pairing.P), 1)
        for element in (pairing.M, pairing.N):
            self.assertEqual(pow(element, pairing.Q, pairing.P), 1)
            self.assertGreater(element, 1)

    def test_invalid_elements_are_rejected(self):
        for value in (0, 1, pairing.P - 1, pairing.P - 4, pairing.P + 3):
            with self.subTest(value=value), self.assertRaises(pairing.PairingError):
                pairing.decode_element(f"{value:0512x}"[-512:] if value < pairing.P else "f" * 512)
        for text in (None, "zz" * 256, "00" * 10):
            with self.assertRaises(pairing.PairingError):
                pairing.decode_element(text)

    def test_vector_shared_with_android(self):
        # Spake2.selfTest() in the Android app checks the same numbers before every pairing.
        x, y = 0x1234567890ABCDEF, 0xFEDCBA0987654321
        _, big_x = pairing.client_start("482915", x=x)
        exchange = pairing.server_respond("482915", FINGERPRINT, big_x, y=y)
        self.assertEqual(hashlib.sha256(pairing.encode(pairing.M)).hexdigest()[:16], VECTOR["M"])
        self.assertEqual(hashlib.sha256(pairing.encode(pairing.N)).hexdigest()[:16], VECTOR["N"])
        self.assertEqual(pairing.encode(big_x).hex()[:16], VECTOR["X"])
        self.assertEqual(exchange.y_hex[:16], VECTOR["Y"])
        self.assertEqual(exchange.server_confirm.hex(), VECTOR["server"])
        self.assertEqual(exchange.client_confirm.hex(), VECTOR["client"])


# Regenerate with `python3 tests/test_wifi.py` only if the construction changes on purpose
# (and update Spake2.selfTest() to match, or the app refuses to pair).
VECTOR = {
    "M": "2168e98349fa5c75", "N": "297522ffb0c19462",
    "X": "e64510bb507deda7", "Y": "b448885fd5e64764",
    "server": "7e886db0985fa93f15e1b0738cae6d88ae2802aa01c3de718bb2dea60a4e6179",
    "client": "081ba26bb22d61432e04b439a698318f862cbf6e0c865d9494fc99028bdc6c8e",
}


class PairingManagerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.settings = Settings(Path(self.directory.name) / "config.json")
        self.changes = 0
        self.manager = pairing.PairingManager(self.settings, on_change=self._changed)

    def tearDown(self):
        self.manager.cancel()
        self.directory.cleanup()

    def _changed(self):
        self.changes += 1

    def _run(self, pin):
        x, big_x = pairing.client_start(pin)
        exchange = self.manager.exchange(FINGERPRINT, pairing.encode(big_x).hex())
        _, client = pairing.client_finish(pin, FINGERPRINT, x, big_x, int(exchange.y_hex, 16))
        return exchange, client

    def test_pairing_issues_a_token_that_verifies(self):
        self.manager.begin("Tablet")
        code = self.manager.code
        self.assertRegex(code, r"^\d{6}$")
        self.assertEqual(self.manager.code_device, "Tablet")
        self.manager.begin("Other")  # reuses the code already on screen
        self.assertEqual(self.manager.code, code)
        exchange, client = self._run(code)
        token = self.manager.finish(exchange, client.hex(), "Tablet")
        self.assertEqual(self.manager.code, "")
        self.assertEqual(self.manager.verify_token(token)["name"], "Tablet")
        self.assertIsNone(self.manager.verify_token("00" * 32))
        self.assertIsNone(self.manager.verify_token(None))
        stored = json.loads((Path(self.directory.name) / "config.json").read_text())
        self.assertNotIn(token, json.dumps(stored))  # only the digest is kept
        self.manager.forget_all()
        self.assertIsNone(self.manager.verify_token(token))
        self.assertGreaterEqual(self.changes, 3)

    def test_wrong_codes_use_up_the_attempts(self):
        self.manager.begin("Tablet")
        code = self.manager.code
        wrong = f"{(int(code) + 1) % 1_000_000:06d}"
        for _ in range(pairing.PIN_ATTEMPTS - 1):
            exchange, client = self._run(wrong)
            with self.assertRaises(pairing.PairingError):
                self.manager.finish(exchange, client.hex(), "Tablet")
            self.assertEqual(self.manager.code, code)
        self._run(wrong)
        self.assertEqual(self.manager.code, "")
        with self.assertRaises(pairing.PairingError):
            self._run(code)

    def test_code_expires(self):
        now = [100.0]
        manager = pairing.PairingManager(self.settings, clock=lambda: now[0])
        manager.begin("Tablet")
        self.assertNotEqual(manager.code, "")
        now[0] += pairing.PIN_LIFETIME_S + 1
        self.assertEqual(manager.code, "")
        with self.assertRaises(pairing.PairingError):
            manager.exchange(FINGERPRINT, pairing.encode(pairing.client_start("000000")[1]).hex())
        manager.cancel()


class AdbSerialTests(unittest.TestCase):
    def test_network_serials(self):
        self.assertTrue(is_network_serial("192.168.1.237:41977"))
        self.assertTrue(is_network_serial("adb-HA2KT1DY-kHu5f0._adb-tls-connect._tcp"))
        self.assertFalse(is_network_serial("HA2KT1DY"))


class _FakeStats:
    source_frames = refresh_frames = encoded_frames = 0

    def take_latency(self):
        return 0.0, 0.0


class _FakeDisplay:
    def __init__(self, width, height):
        self.width, self.height = width, height
        self.alive = True
        self.failed = None
        self.encoder = "fake"
        self.bitrate = 8_000_000
        self.idr_interval_ms = 250
        self.stats = _FakeStats()
        self.consumers = []

    def attach(self, consumer):
        self.consumers.append(consumer)
        consumer(EncodedFrame(1, 0, b"\x00\x00\x00\x01\x65idr", True))

    def detach(self, consumer):
        self.consumers.remove(consumer)

    def request_keyframe(self, force=False):
        pass

    def set_bitrate(self, bitrate):
        self.bitrate = bitrate


class _FakeManager:
    def __init__(self, *_args):
        self.display = None

    def codecs_for(self, decoders):
        return [codec for codec in decoders if codec in ("h264", "h265")] or ["h264"]

    def acquire(self, width, height, codecs=("h264",)):
        if self.display is None:
            self.display = _FakeDisplay(width, height)
            self.display.codec = codecs[0]
        return self.display

    def release(self, display):
        pass

    def shutdown(self):
        self.display = None


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


HELLO = {"protocol": 1, "device": "Test Tablet", "width": 2560, "height": 1600, "decoder": ["h264"]}


class WifiHostTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        self.settings = Settings(root / "config.json")
        self.pairing = pairing.PairingManager(self.settings)
        self.tls = TlsIdentity(root / "tls")
        self.config = server.HostConfig(port=_free_port(), lan_port=_free_port(), linger_s=0.1)
        self.events = []
        patcher = mock.patch.object(server, "DisplayManager", _FakeManager)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.host = server.Host(self.config, on_client=lambda s, d: self.events.append(s),
                                pairing=self.pairing, tls=self.tls)
        self.host.start()
        self.host.start_wifi()

    def tearDown(self):
        self.host.stop()
        self.pairing.cancel()
        self.directory.cleanup()

    def _connect_wifi(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE  # pinned by fingerprint below
        raw = socket.create_connection(("127.0.0.1", self.config.lan_port), timeout=5)
        sock = context.wrap_socket(raw)
        fingerprint = hashlib.sha256(sock.getpeercert(binary_form=True)).digest()
        return sock, sock.makefile("rb"), fingerprint

    def _pair(self, pin_for=lambda code: code):
        sock, reader, fingerprint = self._connect_wifi()
        self.assertEqual(fingerprint, self.tls.fingerprint)
        with sock:
            sock.sendall(protocol.json_line({"protocol": 1, "pair": "start", "device": "Test Tablet"}))
            self.assertEqual(json.loads(reader.readline()), {"pair": "pin"})
            pin = pin_for(self.pairing.code)
            x, big_x = pairing.client_start(pin)
            sock.sendall(protocol.json_line({"pair": "pake", "x": pairing.encode(big_x).hex()}))
            reply = json.loads(reader.readline())
            expected, confirm = pairing.client_finish(pin, fingerprint, x, big_x, int(reply["y"], 16))
            sock.sendall(protocol.json_line({"pair": "confirm", "confirm": confirm.hex()}))
            result = json.loads(reader.readline())
            return result, expected.hex() == reply["confirm"]

    def _stream(self, sock, reader, hello):
        sock.sendall(protocol.json_line(hello))
        reply = json.loads(reader.readline())
        if "error" in reply:
            return reply, None
        header = reader.read(protocol.HEADER_BYTES)
        return reply, struct.unpack("<IIQQ", header)

    def test_pair_then_stream_over_tls(self):
        result, server_ok = self._pair()
        self.assertTrue(server_ok)
        self.assertEqual(result["pair"], "ok")
        self.assertEqual(result["id"], self.tls.fingerprint_hex)
        sock, reader, _ = self._connect_wifi()
        with sock:
            reply, header = self._stream(sock, reader, dict(HELLO, token=result["token"]))
            self.assertEqual(reply["codec"], "h264")
            self.assertEqual(header[0], protocol.MAGIC)
            self.assertEqual(header[2], 1)
            self.assertEqual(self.host.active_transport, "wifi")
            display = self.host._manager.display
            self.assertEqual(display.idr_interval_ms, self.config.lan_idr_interval_ms)

            # A pairing attempt from elsewhere must not interrupt the stream.
            other, reader2, _ = self._connect_wifi()
            with other:
                other.sendall(protocol.json_line({"protocol": 1, "pair": "start", "device": "Intruder"}))
                self.assertEqual(json.loads(reader2.readline()), {"pair": "pin"})
            self.assertEqual(self.host.active_transport, "wifi")

            # USB takes over from Wi-Fi when the cable comes back.
            usb = socket.create_connection(("127.0.0.1", self.config.port), timeout=5)
            with usb:
                usb_reader = usb.makefile("rb")
                reply, header = self._stream(usb, usb_reader, HELLO)
                self.assertEqual(reply["codec"], "h264")
                self.assertEqual(self.host.active_transport, "usb")
                self.assertEqual(display.idr_interval_ms, self.config.idr_interval_ms)
                self.assertEqual(sock.recv(1), b"")  # the Wi-Fi session was closed

    def test_unpaired_and_wrong_pin_are_refused(self):
        sock, reader, _ = self._connect_wifi()
        with sock:
            reply, _ = self._stream(sock, reader, dict(HELLO, token="ab" * 32))
        self.assertEqual(reply["error"], "unpaired")
        sock, reader, _ = self._connect_wifi()
        with sock:
            reply, _ = self._stream(sock, reader, HELLO)
        self.assertEqual(reply["error"], "unpaired")
        result, server_ok = self._pair(pin_for=lambda code: f"{(int(code) + 1) % 1_000_000:06d}")
        self.assertFalse(server_ok)
        self.assertEqual(result["error"], "pairing")
        self.assertEqual(self.settings.get("paired"), [])
        self.assertEqual(self.host.active_transport, "")

    def test_pairing_is_not_offered_over_usb(self):
        usb = socket.create_connection(("127.0.0.1", self.config.port), timeout=5)
        with usb:
            usb.sendall(protocol.json_line({"protocol": 1, "pair": "start", "device": "x"}))
            usb.settimeout(5)
            self.assertEqual(usb.recv(1), b"")
        self.assertEqual(self.pairing.code, "")

    def test_stop_wifi_ends_the_wifi_stream(self):
        result, _ = self._pair()
        sock, reader, _ = self._connect_wifi()
        with sock:
            self._stream(sock, reader, dict(HELLO, token=result["token"]))
            self.host.stop_wifi()
            sock.settimeout(5)
            self.assertEqual(sock.recv(1), b"")
        self.assertFalse(self.host.wifi_running)
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", self.config.lan_port), timeout=1)

    def test_stopping_closes_a_pairing_in_progress(self):
        sock, reader, _ = self._connect_wifi()
        with sock:
            sock.sendall(protocol.json_line({"protocol": 1, "pair": "start", "device": "Test Tablet"}))
            self.assertEqual(json.loads(reader.readline()), {"pair": "pin"})
            self.host.stop_wifi()
            sock.settimeout(5)
            self.assertEqual(reader.readline(), b"")


class RateControllerTests(unittest.TestCase):
    def test_backs_off_on_drops_and_recovers(self):
        display = _FakeDisplay(1920, 1200)
        clock = [1000.0]
        with mock.patch.object(server.time, "monotonic", lambda: clock[0]):
            rate = server._RateController(display, 8_000_000, 1_500_000)
            for dropped in (1, 2, 3, 4, 5, 6, 7, 8):
                clock[0] += 0.6
                rate.update(clock[0], dropped)
            self.assertEqual(display.bitrate, 1_500_000)
            for _ in range(200):
                clock[0] += 0.3
                rate.update(clock[0], 8)
            self.assertEqual(display.bitrate, 8_000_000)

    def test_keyframe_backlog_does_not_block_recovery(self):
        display = _FakeDisplay(1920, 1200)
        clock = [1000.0]
        backlog = [0]
        with mock.patch.object(server.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(server, "_unsent_bytes", lambda sock: backlog[0]):
            rate = server._RateController(display, 8_000_000, 1_500_000)
            rate._set(4_000_000, "test")
            for window in range(80):
                for frame in range(8):
                    backlog[0] = 200_000 if frame == 0 and window % 4 == 0 else 0
                    rate.before_send(None)
                clock[0] += 0.26
                rate.update(clock[0], 0)
            self.assertEqual(rate.bitrate, 8_000_000)

    def test_ignores_start_up_noise(self):
        display = _FakeDisplay(1920, 1200)
        clock = [1000.0]
        with mock.patch.object(server.time, "monotonic", lambda: clock[0]):
            rate = server._RateController(display, 8_000_000, 1_500_000)
            for dropped in (1, 2, 3):
                clock[0] += 0.5
                rate.update(clock[0], dropped)
            self.assertEqual(rate.bitrate, 8_000_000)
            clock[0] += 0.5
            rate.update(clock[0], 3)  # first window after the grace: no new drops
            self.assertEqual(rate.bitrate, 8_000_000)


def _reference_vector():
    x, y = 0x1234567890ABCDEF, 0xFEDCBA0987654321
    _, big_x = pairing.client_start("482915", x=x)
    exchange = pairing.server_respond("482915", FINGERPRINT, big_x, y=y)
    return {
        "M": hashlib.sha256(pairing.encode(pairing.M)).hexdigest()[:16],
        "N": hashlib.sha256(pairing.encode(pairing.N)).hexdigest()[:16],
        "X": pairing.encode(big_x).hex()[:16], "Y": exchange.y_hex[:16],
        "server": exchange.server_confirm.hex(), "client": exchange.client_confirm.hex(),
    }


if __name__ == "__main__":
    print(json.dumps(_reference_vector(), indent=1))
