"""SSV1 wire protocol shared with the Windows host and the Android client.

Every packet starts with a 24-byte little-endian header:

    u32 magic ("SSV1" = 0x31565353)
    u32 length        (bit 31 set = control packet)
    u64 frame_id      (0 for heartbeats)
    u64 timestamp_us  (host monotonic clock; informational only)

A zero-length packet is a heartbeat. The handshake is a single JSON line in
each direction before the first packet.
"""

from __future__ import annotations

import json
import struct
from dataclasses import dataclass

MAGIC = 0x31565353
HEADER = struct.Struct("<IIQQ")
HEADER_BYTES = HEADER.size
CONTROL_LENGTH_FLAG = 0x80000000
MAX_ACCESS_UNIT_BYTES = 16 * 1024 * 1024
MAX_HANDSHAKE_BYTES = 64 * 1024
PROTOCOL_VERSION = 1
MAX_DIMENSION = 16_384

assert HEADER_BYTES == 24


class HandshakeError(ValueError):
    """The client handshake is malformed or unsupported."""


@dataclass(frozen=True)
class ClientHello:
    device: str
    width: int
    height: int


def video_header(frame_id: int, timestamp_us: int, payload_length: int) -> bytes:
    if frame_id <= 0:
        raise ValueError("video frame IDs must be positive; 0 is reserved for heartbeats")
    if not 0 < payload_length <= MAX_ACCESS_UNIT_BYTES:
        raise ValueError(f"access unit length {payload_length} is out of range")
    return HEADER.pack(MAGIC, payload_length, frame_id, timestamp_us)


def heartbeat_packet() -> bytes:
    return HEADER.pack(MAGIC, 0, 0, 0)


def parse_message(line: bytes) -> dict:
    """Decode one handshake line (a JSON object)."""
    if len(line) > MAX_HANDSHAKE_BYTES:
        raise HandshakeError("handshake exceeds 64 KiB")
    try:
        message = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise HandshakeError(f"handshake is not valid JSON: {error}") from None
    if not isinstance(message, dict):
        raise HandshakeError("handshake must be a JSON object")
    return message


def parse_client_hello(line: bytes) -> ClientHello:
    return client_hello_from(parse_message(line))


def client_hello_from(message: dict) -> ClientHello:
    protocol = message.get("protocol")
    if type(protocol) is not int or protocol != PROTOCOL_VERSION:
        raise HandshakeError(f"unsupported protocol {protocol!r}")
    device = message.get("device")
    if not isinstance(device, str):
        raise HandshakeError("device must be a string")
    width = message.get("width")
    height = message.get("height")
    for name, value in (("width", width), ("height", height)):
        if type(value) is not int or not 0 < value <= MAX_DIMENSION:
            raise HandshakeError(f"{name} must be an integer in 1..{MAX_DIMENSION}")
    decoders = message.get("decoder")
    if not isinstance(decoders, list) or not any(
        isinstance(item, str) and item.lower() == "h264" for item in decoders
    ):
        raise HandshakeError("client does not support h264")
    return ClientHello(device=device[:256], width=width, height=height)


def server_hello(width: int, height: int, fps: int, bitrate: int) -> bytes:
    response = {"codec": "h264", "width": width, "height": height, "fps": fps, "bitrate": bitrate}
    return (json.dumps(response, separators=(",", ":")) + "\n").encode("ascii")


def json_line(message: dict) -> bytes:
    return (json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8")


def error_reply(code: str, message: str) -> bytes:
    """Sent instead of the server hello; the Android app shows `message`."""
    return json_line({"error": code, "message": message})
