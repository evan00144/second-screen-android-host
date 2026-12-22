"""Unit tests that need no display, GPU, or tablet: python3 -m unittest discover -s tests"""

import json
import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from extendo import h264, protocol  # noqa: E402
from extendo.pipeline import EncodedFrame, EncodeSettings  # noqa: E402
from extendo.server import FrameQueue, fit_display_size  # noqa: E402

SPS = bytes([0x67, 0x42, 0xC0, 0x1F, 0xDA])
PPS = bytes([0x68, 0xCE, 0x3C, 0x80])
IDR = bytes([0x65, 0x88, 0x84, 0x21])
SLICE = bytes([0x41, 0x9A, 0x02, 0x10])
AUD = bytes([0x09, 0xF0])


def annexb(*nals, long_codes=True):
    code = b"\x00\x00\x00\x01" if long_codes else b"\x00\x00\x01"
    return b"".join(code + nal for nal in nals)


class ProtocolTests(unittest.TestCase):
    def test_header_layout_matches_android_parser(self):
        header = protocol.video_header(7, 123456, 1000)
        magic, length, frame_id, timestamp = struct.unpack("<IIQQ", header)
        self.assertEqual(len(header), 24)
        self.assertEqual(magic, 0x31565353)
        self.assertEqual((length, frame_id, timestamp), (1000, 7, 123456))
        self.assertEqual(length & protocol.CONTROL_LENGTH_FLAG, 0)

    def test_heartbeat_is_zero_length_zero_id(self):
        self.assertEqual(struct.unpack("<IIQQ", protocol.heartbeat_packet()), (0x31565353, 0, 0, 0))

    def test_video_header_rejects_reserved_values(self):
        with self.assertRaises(ValueError):
            protocol.video_header(0, 0, 10)
        with self.assertRaises(ValueError):
            protocol.video_header(1, 0, 0)
        with self.assertRaises(ValueError):
            protocol.video_header(1, 0, protocol.MAX_ACCESS_UNIT_BYTES + 1)

    def test_android_hello_parses(self):
        line = json.dumps({"protocol": 1, "device": "Xiaomi 25099RP13G", "width": 2560,
                           "height": 1600, "decoder": ["h264"]}).encode()
        hello = protocol.parse_client_hello(line)
        self.assertEqual((hello.device, hello.width, hello.height), ("Xiaomi 25099RP13G", 2560, 1600))

    def test_hello_rejections(self):
        bad = [
            b"not json",
            b"[1,2]",
            b'{"protocol":2,"device":"x","width":1,"height":1,"decoder":["h264"]}',
            b'{"protocol":1,"device":"x","width":0,"height":1,"decoder":["h264"]}',
            b'{"protocol":1,"device":"x","width":1.5,"height":1,"decoder":["h264"]}',
            b'{"protocol":1,"device":"x","width":true,"height":1,"decoder":["h264"]}',
            b'{"protocol":1,"device":"x","width":1,"height":1,"decoder":["hevc"]}',
            b'{"protocol":1,"device":3,"width":1,"height":1,"decoder":["h264"]}',
            b'{"a":' + b"[" * 100_000 + b"]" * 100_000 + b"}",  # deep nesting must not crash
        ]
        for line in bad:
            with self.subTest(line=line[:40]), self.assertRaises(protocol.HandshakeError):
                protocol.parse_client_hello(line)

    def test_server_hello_matches_android_expectations(self):
        response = json.loads(protocol.server_hello(1920, 1200, 60, 8_000_000))
        self.assertEqual(response, {"codec": "h264", "width": 1920, "height": 1200,
                                    "fps": 60, "bitrate": 8_000_000})
        self.assertTrue(protocol.server_hello(1, 1, 1, 1).endswith(b"\n"))


class H264Tests(unittest.TestCase):
    def test_nal_types_with_mixed_start_codes(self):
        au = annexb(SPS, PPS) + annexb(IDR, long_codes=False)
        self.assertEqual(h264.nal_types(au), [7, 8, 5])
        nals = [nal for _, nal in h264.iter_nal_units(au)]
        self.assertEqual(nals, [SPS, PPS, IDR])

    def test_idr_without_parameter_sets_is_repaired(self):
        cache = h264.ParameterSetCache()
        first, idr = cache.process(annexb(SPS, PPS, IDR))
        self.assertTrue(idr)
        self.assertEqual(first, annexb(SPS, PPS, IDR))
        repaired, idr = cache.process(annexb(AUD, IDR))
        self.assertTrue(idr)
        self.assertEqual(h264.nal_types(repaired), [9, 7, 8, 5])

    def test_non_idr_is_untouched(self):
        cache = h264.ParameterSetCache()
        cache.process(annexb(SPS, PPS, IDR))
        au = annexb(SLICE)
        self.assertEqual(cache.process(au), (au, False))


# HEVC NAL headers: type in bits 1-6 of the first byte.
VPS = bytes([32 << 1, 0x01, 0x0C])
HSPS = bytes([33 << 1, 0x01, 0x01])
HPPS = bytes([34 << 1, 0x01, 0xC1])
IDR_W_RADL = bytes([19 << 1, 0x01, 0xAF])
CRA = bytes([21 << 1, 0x01, 0xAF])
TRAIL = bytes([1 << 1, 0x01, 0xD0])
HAUD = bytes([35 << 1, 0x01, 0x50])


class HevcTests(unittest.TestCase):
    def test_nal_types(self):
        self.assertEqual(h264.nal_types(annexb(VPS, HSPS, HPPS, IDR_W_RADL), hevc=True), [32, 33, 34, 19])

    def test_irap_gets_parameter_sets(self):
        cache = h264.ParameterSetCache("h265")
        first, key = cache.process(annexb(VPS, HSPS, HPPS, IDR_W_RADL))
        self.assertTrue(key)
        self.assertEqual(first, annexb(VPS, HSPS, HPPS, IDR_W_RADL))
        repaired, key = cache.process(annexb(HAUD, CRA))
        self.assertTrue(key)
        self.assertEqual(h264.nal_types(repaired, hevc=True), [35, 32, 33, 34, 21])
        partial, _ = cache.process(annexb(HPPS, IDR_W_RADL))
        self.assertEqual(h264.nal_types(partial, hevc=True), [32, 33, 34, 19])

    def test_trailing_picture_untouched(self):
        cache = h264.ParameterSetCache("h265")
        cache.process(annexb(VPS, HSPS, HPPS, IDR_W_RADL))
        au = annexb(TRAIL)
        self.assertEqual(cache.process(au), (au, False))

    def test_h264_rules_do_not_apply(self):
        # 0x65 is an H.264 IDR; as an HEVC header it is type 50, not a keyframe.
        self.assertFalse(h264.ParameterSetCache("h265").process(annexb(IDR))[1])


class CodecChoiceTests(unittest.TestCase):
    def _manager(self, codec="auto", h265=("va",)):
        from unittest import mock
        from extendo import server
        installed = {"h264": ["va", "x264"], "h265": list(h265)}
        with mock.patch.object(server, "available_encoders", lambda c="h264": installed[c]):
            return server.DisplayManager(server.HostConfig(codec=codec))

    def test_auto_follows_the_client(self):
        manager = self._manager()
        self.assertEqual(manager.codecs_for(("h265", "h264")), ["h265", "h264"])
        self.assertEqual(manager.codecs_for(("h264",)), ["h264"])

    def test_forced_h264_and_missing_encoder(self):
        self.assertEqual(self._manager("h264").codecs_for(("h265", "h264")), ["h264"])
        self.assertEqual(self._manager(h265=()).codecs_for(("h265", "h264")), ["h264"])

    def test_forced_h265_prefers_hevc(self):
        self.assertEqual(self._manager("h265").codecs_for(("h264", "h265")), ["h265", "h264"])


class DisplaySizeTests(unittest.TestCase):
    def test_tablet_is_scaled_into_limits_keeping_aspect(self):
        self.assertEqual(fit_display_size(2560, 1600, 1920, 1200), (1920, 1200))
        self.assertEqual(fit_display_size(1600, 2560, 1920, 1200), (1920, 1200))
        self.assertEqual(fit_display_size(3200, 2136, 1920, 1200), (1796, 1200))
        self.assertEqual(fit_display_size(2400, 1080, 1920, 1200), (1920, 864))

    def test_small_display_is_not_upscaled_and_stays_even(self):
        self.assertEqual(fit_display_size(1281, 801, 1920, 1200), (1280, 800))


class FrameQueueTests(unittest.TestCase):
    def setUp(self):
        self.requests = 0
        self.queue = FrameQueue(3, self._request)
        self.next_id = 1

    def _request(self):
        self.requests += 1

    def _frame(self, idr=False):
        frame = EncodedFrame(self.next_id, 0, b"x", idr)
        self.next_id += 1
        return frame

    def test_waits_for_idr_before_first_frame(self):
        self.queue.push(self._frame())
        self.assertIsNone(self.queue.pop(0))
        self.assertEqual(self.requests, 1)
        self.queue.push(self._frame(idr=True))
        self.assertTrue(self.queue.pop(0).idr)

    def test_overflow_drops_until_next_idr(self):
        self.queue.push(self._frame(idr=True))
        self.queue.push(self._frame())
        self.queue.push(self._frame())
        self.queue.push(self._frame())  # overflow -> dropped, now waiting for IDR
        self.queue.push(self._frame())  # still dropped: its reference is gone
        self.assertEqual(self.queue.dropped, 2)
        self.assertGreaterEqual(self.requests, 1)
        ids = [self.queue.pop(0).frame_id for _ in range(3)]
        self.assertEqual(ids, [1, 2, 3])
        self.queue.push(self._frame(idr=True))
        self.assertTrue(self.queue.pop(0).idr)

    def test_idr_flushes_full_queue(self):
        self.queue.push(self._frame(idr=True))
        self.queue.push(self._frame())
        self.queue.push(self._frame())
        self.queue.push(self._frame(idr=True))
        frame = self.queue.pop(0)
        self.assertTrue(frame.idr)
        self.assertEqual(frame.frame_id, 4)
        self.assertIsNone(self.queue.pop(0))


class MonitorRateTests(unittest.TestCase):
    def test_monitor_runs_faster_than_the_stream_by_default(self):
        # Mutter paces RecordVirtual to ~70% of max-framerate; 90 Hz delivers 60 fps.
        self.assertEqual(EncodeSettings(1920, 1200, fps=60).monitor_fps, 90)
        self.assertEqual(EncodeSettings(1920, 1200, fps=30).monitor_fps, 45)
        self.assertEqual(EncodeSettings(1920, 1200, fps=200).monitor_fps, 240)

    def test_explicit_capture_rate_wins(self):
        self.assertEqual(EncodeSettings(1920, 1200, fps=60, capture_fps=60).monitor_fps, 60)


if __name__ == "__main__":
    unittest.main()
