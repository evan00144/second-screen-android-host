"""SSV1 wire protocol shared with the Windows host and the Android client.

Every packet starts with a 24-byte little-endian header:

    u32 magic ("SSV1" = 0x31565353)
    u32 length        (bit 31 set = control packet)
    u64 frame_id      (0 for heartbeats)
    u64 timestamp_us  (host monotonic clock; informational only)

A zero-length packet is a heartbeat. The handshake is a single JSON line in
each direction before the first packet.

Optional behaviour is negotiated: the client lists `features` (and decoders in
preference order) in its hello, the host answers with the subset it accepts, and
either side only uses what both listed. After the handshake a client that
negotiated a feature may send control packets (`client_control_packet`); the host
sends new control types only to clients that negotiated them.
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


# Feature names (see docs/linux-0.24-spec.md).
FEATURE_INPUT = "input"                  # client sends TOUCH / POINTER
FEATURE_REPORT = "report"                # client sends RECEIVER_REPORT
FEATURE_KEYFRAME_REQUEST = "keyframe-request"
FEATURE_INPUT_STATE = "input-state"      # host sends INPUT_STATE
KNOWN_FEATURES = frozenset({FEATURE_INPUT, FEATURE_REPORT, FEATURE_KEYFRAME_REQUEST,
                            FEATURE_INPUT_STATE})
CODECS = ("h264", "h265")

# Host -> client control types.
CONTROL_CURSOR = 1
CONTROL_INPUT_STATE = 2
INPUT_STATE_ACCEPTED = 1
INPUT_STATE_LOCKED = 2

# Client -> host control types.
CONTROL_TOUCH = 16
CONTROL_POINTER = 17
CONTROL_KEYFRAME_REQUEST = 32
CONTROL_RECEIVER_REPORT = 33
MAX_CLIENT_CONTROL_BYTES = 256

TOUCH_DOWN, TOUCH_MOVE, TOUCH_UP, TOUCH_CANCEL = 0, 1, 2, 3
MAX_TOUCH_SLOTS = 10
POINTER_MOVE, POINTER_BUTTON, POINTER_SCROLL = 0, 1, 2
POINTER_LEFT, POINTER_MIDDLE, POINTER_RIGHT = 1, 2, 3

_TOUCH = struct.Struct("<BBHff")
_POINTER = struct.Struct("<BBBBffff")
_REPORT = struct.Struct("<QQIIIIII")


class ProtocolError(ValueError):
    """A client sent a malformed packet after the handshake."""


@dataclass(frozen=True)
class ClientHello:
    device: str
    width: int
    height: int
    features: frozenset = frozenset()
    decoders: tuple = ("h264",)


@dataclass(frozen=True)
class Touch:
    action: int
    slot: int
    x: float
    y: float


@dataclass(frozen=True)
class Pointer:
    kind: int
    button: int
    pressed: bool
    x: float
    y: float
    scroll_dx: float
    scroll_dy: float


@dataclass(frozen=True)
class ReceiverReport:
    last_received_id: int
    last_rendered_id: int
    received: int
    rendered: int
    dropped: int
    queue_depth: int
    decode_p50_us: int
    decode_max_us: int


class KeyframeRequest:
    pass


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
    ordered = []
    for item in decoders:
        name = item.lower() if isinstance(item, str) else None
        if name in CODECS and name not in ordered:
            ordered.append(name)
    features = message.get("features")
    if not isinstance(features, list):
        features = []
    offered = frozenset(item for item in features if isinstance(item, str)) & KNOWN_FEATURES
    return ClientHello(device=device[:256], width=width, height=height,
                       features=offered, decoders=tuple(ordered))


def server_hello(width: int, height: int, fps: int, bitrate: int, codec: str = "h264",
                 features: frozenset = frozenset()) -> bytes:
    response = {"codec": codec, "width": width, "height": height, "fps": fps, "bitrate": bitrate}
    if features:
        response["features"] = sorted(features)
    return (json.dumps(response, separators=(",", ":")) + "\n").encode("ascii")


def control_packet(control_type: int, body: bytes, timestamp_us: int = 0) -> bytes:
    payload = struct.pack("<I", control_type) + body
    return HEADER.pack(MAGIC, CONTROL_LENGTH_FLAG | len(payload), 0, timestamp_us) + payload


def input_state_packet(accepted: bool, locked: bool) -> bytes:
    flags = (INPUT_STATE_ACCEPTED if accepted else 0) | (INPUT_STATE_LOCKED if locked else 0)
    return control_packet(CONTROL_INPUT_STATE, struct.pack("<I", flags))


def _decode_control(control_type: int, body: bytes):
    if control_type == CONTROL_TOUCH and len(body) >= _TOUCH.size:
        action, slot, _, x, y = _TOUCH.unpack_from(body)
        if action > TOUCH_CANCEL or slot >= MAX_TOUCH_SLOTS:
            raise ProtocolError(f"bad touch event (action {action}, slot {slot})")
        return Touch(action, slot, _unit(x), _unit(y))
    if control_type == CONTROL_POINTER and len(body) >= _POINTER.size:
        kind, button, pressed, _, x, y, dx, dy = _POINTER.unpack_from(body)
        if kind > POINTER_SCROLL or (kind == POINTER_BUTTON and button not in (1, 2, 3)):
            raise ProtocolError(f"bad pointer event (kind {kind}, button {button})")
        return Pointer(kind, button, bool(pressed), _unit(x), _unit(y),
                       _finite(dx), _finite(dy))
    if control_type == CONTROL_KEYFRAME_REQUEST:
        return KeyframeRequest()
    if control_type == CONTROL_RECEIVER_REPORT and len(body) >= _REPORT.size:
        return ReceiverReport(*_REPORT.unpack_from(body))
    if control_type in (CONTROL_TOUCH, CONTROL_POINTER, CONTROL_RECEIVER_REPORT):
        raise ProtocolError(f"control type {control_type} is too short ({len(body)} bytes)")
    return None  # unknown types are ignored


def _unit(value: float) -> float:
    if value != value:  # NaN
        raise ProtocolError("coordinate is NaN")
    return min(1.0, max(0.0, value))


def _finite(value: float) -> float:
    if value != value or value in (float("inf"), float("-inf")):
        raise ProtocolError("scroll delta is not finite")
    return max(-10_000.0, min(10_000.0, value))


class ClientPacketParser:
    """Splits the client's byte stream into decoded control messages.

    Clients only send control packets after the handshake; anything else (bad magic,
    a video packet, an oversized payload) is a protocol error and ends the session.
    """

    def __init__(self) -> None:
        self._buffer = bytearray()

    def feed(self, data: bytes) -> list:
        self._buffer += data
        messages = []
        buffer = self._buffer
        offset = 0
        while len(buffer) - offset >= HEADER_BYTES:
            magic, raw_length, _frame_id, _timestamp = HEADER.unpack_from(buffer, offset)
            if magic != MAGIC:
                raise ProtocolError(f"bad packet magic 0x{magic:08x}")
            length = raw_length & ~CONTROL_LENGTH_FLAG
            if length == 0:
                offset += HEADER_BYTES  # heartbeat
                continue
            if not raw_length & CONTROL_LENGTH_FLAG:
                raise ProtocolError("clients may only send control packets")
            if not 4 <= length <= MAX_CLIENT_CONTROL_BYTES:
                raise ProtocolError(f"control payload of {length} bytes")
            if len(buffer) - offset < HEADER_BYTES + length:
                break
            start = offset + HEADER_BYTES
            control_type = struct.unpack_from("<I", buffer, start)[0]
            message = _decode_control(control_type, bytes(buffer[start + 4:start + length]))
            if message is not None:
                messages.append(message)
            offset = start + length
        del buffer[:offset]
        return messages


def json_line(message: dict) -> bytes:
    return (json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8")


def error_reply(code: str, message: str) -> bytes:
    """Sent instead of the server hello; the Android app shows `message`."""
    return json_line({"error": code, "message": message})
