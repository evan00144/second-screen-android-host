#!/usr/bin/env python3
"""Fake Android client: handshake, validate SSV1 packets, optionally decode.

Mirrors StreamReceiver.java checks so the host can be verified without a tablet:
    python3 tools/probe_client.py --seconds 10 --decode
"""

import argparse
import json
import socket
import struct
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from secondscreen import h264  # noqa: E402

MAGIC = 0x31565353
CONTROL_FLAG = 0x80000000


def read_exact(sock, count):
    data = bytearray()
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            raise EOFError(f"stream ended after {len(data)} of {count} bytes")
        data += chunk
    return bytes(data)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=5000)
    parser.add_argument("--width", type=int, default=2560)
    parser.add_argument("--height", type=int, default=1600)
    parser.add_argument("--seconds", type=float, default=10)
    parser.add_argument("--decode", action="store_true", help="decode with GStreamer avdec_h264")
    args = parser.parse_args()

    decoder = None
    if args.decode:
        import gi
        gi.require_version("Gst", "1.0")
        from gi.repository import Gst
        Gst.init(None)
        decoder = Gst.parse_launch(
            "appsrc name=src is-live=true format=time caps=video/x-h264,stream-format=byte-stream,alignment=au "
            "! avdec_h264 ! fakesink name=sink sync=false")
        decoded = {"n": 0}
        decoder.get_by_name("sink").get_static_pad("sink").add_probe(
            Gst.PadProbeType.BUFFER, lambda *_: decoded.__setitem__("n", decoded["n"] + 1) or Gst.PadProbeReturn.OK)
        decoder.set_state(Gst.State.PLAYING)
        appsrc = decoder.get_by_name("src")

    started = time.monotonic()
    sock = socket.create_connection(("127.0.0.1", args.port), timeout=10)
    sock.sendall((json.dumps({"protocol": 1, "device": "probe-client", "width": args.width,
                              "height": args.height, "decoder": ["h264"]}) + "\n").encode())
    line = b""
    while not line.endswith(b"\n"):
        chunk = sock.recv(1)
        if not chunk:
            raise EOFError("host closed during handshake")
        line += chunk
    hello = json.loads(line)
    print(f"handshake in {(time.monotonic() - started) * 1000:.0f} ms: {hello}")

    stats = {"video": 0, "heartbeat": 0, "control": 0, "idr": 0, "bytes": 0, "gaps": 0}
    first_video_ms = None
    last_id = None
    errors = []
    deadline = time.monotonic() + args.seconds
    while time.monotonic() < deadline:
        magic, raw_length, frame_id, _ts = struct.unpack("<IIQQ", read_exact(sock, 24))
        if magic != MAGIC:
            errors.append(f"bad magic {magic:#x}")
            break
        length = raw_length & ~CONTROL_FLAG
        if length == 0:
            if frame_id != 0:
                errors.append(f"heartbeat with frame id {frame_id}")
            stats["heartbeat"] += 1
            continue
        payload = read_exact(sock, length)
        if raw_length & CONTROL_FLAG:
            stats["control"] += 1
            continue
        types = h264.nal_types(payload)
        idr = 5 in types
        if stats["video"] == 0:
            first_video_ms = (time.monotonic() - started) * 1000
            if not idr:
                errors.append(f"first video packet is not an IDR (NAL types {types})")
            if 7 not in types or 8 not in types:
                errors.append(f"first IDR lacks SPS/PPS (NAL types {types})")
        if idr and (7 not in types or 8 not in types):
            errors.append(f"IDR frame {frame_id} lacks SPS/PPS")
        if last_id is not None and frame_id != last_id + 1:
            stats["gaps"] += 1
            if not idr:
                errors.append(f"gap {last_id}->{frame_id} not followed by IDR")
        last_id = frame_id
        stats["video"] += 1
        stats["idr"] += int(idr)
        stats["bytes"] += length
        if decoder is not None:
            buffer = Gst.Buffer.new_wrapped(payload)
            appsrc.emit("push-buffer", buffer)
    elapsed = args.seconds
    sock.close()
    print(f"first video packet at {first_video_ms:.0f} ms" if first_video_ms else "no video received")
    print(f"video {stats['video']} ({stats['video'] / elapsed:.1f} fps), IDR {stats['idr']}, "
          f"heartbeats {stats['heartbeat']}, gaps {stats['gaps']}, "
          f"{stats['bytes'] * 8 / elapsed / 1e6:.2f} Mbps")
    if decoder is not None:
        appsrc.emit("end-of-stream")
        decoder.get_bus().timed_pop_filtered(5 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
        decoder.set_state(Gst.State.NULL)
        print(f"decoded {decoded['n']} of {stats['video']} frames")
        if decoded["n"] < stats["video"] * 0.95:
            errors.append("decoder rejected frames")
    for error in errors[:10]:
        print("ERROR:", error)
    return 1 if errors or stats["video"] == 0 else 0


if __name__ == "__main__":
    sys.exit(main())
