"""Wi-Fi pairing: a 6-digit PIN shown on the host, typed on the device.

The PIN authenticates a SPAKE2 exchange (RFC 9382 construction over the RFC 3526
2048-bit MODP group) that is bound to the TLS certificate fingerprint the device
saw. A man in the middle therefore needs the PIN, and a wrong guess costs one
online attempt: the transcript gives nothing to brute-force offline. After both
confirmations match, the host issues a random 256-bit token that the device sends
in every later Wi-Fi handshake; only its SHA-256 is stored.

The Android client (Spake2.java) implements the same arithmetic; the test vectors
in tests/test_wifi.py pin both sides to it.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

log = logging.getLogger(__name__)

# RFC 3526 group 14. 2 generates the subgroup of prime order q = (p - 1) / 2.
P = int(
    "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD129024E088A67CC74020BBEA63B139B22514A0879"
    "8E3404DDEF9519B3CD3A431B302B0A6DF25F14374FE1356D6D51C245E485B576625E7EC6F44C42E9A637ED6B"
    "0BFF5CB6F406B7EDEE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3DC2007CB8A163BF0598DA4836"
    "1C55D39A69163FA8FD24CF5F83655D23DCA3AD961C62F356208552BB9ED529077096966D670C354E4ABC9804"
    "F1746C08CA18217C32905E462E36CE3BE39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9DE2BCBF6"
    "955817183995497CEA956AE515D2261898FA051015728E5A8AACAA68FFFFFFFFFFFFFFFF", 16)
Q = (P - 1) // 2
G = 2
ELEMENT_BYTES = 256
PIN_DIGITS = 6
PIN_LIFETIME_S = 120.0
PIN_ATTEMPTS = 3
TOKEN_BYTES = 32


def _hash(*parts: bytes) -> bytes:
    digest = hashlib.sha256()
    for part in parts:
        digest.update(part)
    return digest.digest()


def _element_from_label(label: str) -> int:
    """Element of the order-q subgroup with no known discrete log (hash, then square)."""
    seed = label.encode()
    wide = b"".join(_hash(seed, bytes([counter])) for counter in range(ELEMENT_BYTES // 32))
    return pow(int.from_bytes(wide, "big") % P, 2, P)


M = _element_from_label("extendo-spake2-M")
N = _element_from_label("extendo-spake2-N")


def encode(value: int) -> bytes:
    return value.to_bytes(ELEMENT_BYTES, "big")


def decode_element(text: object) -> int:
    """Parse a hex group element and check it lies in the prime-order subgroup."""
    if not isinstance(text, str) or len(text) != ELEMENT_BYTES * 2:
        raise PairingError("malformed group element")
    try:
        value = int(text, 16)
    except ValueError:
        raise PairingError("malformed group element") from None
    if not 1 < value < P - 1 or pow(value, Q, P) != 1:
        raise PairingError("invalid group element")
    return value


def pin_scalar(pin: str) -> int:
    return int.from_bytes(_hash(b"extendo-pin-v1:", pin.encode()), "big") % Q


def _confirm_keys(fingerprint: bytes, x: int, y: int, k: int, w: int) -> tuple[bytes, bytes]:
    key = _hash(b"extendo-pair-v1", fingerprint, encode(x), encode(y), encode(k), w.to_bytes(32, "big"))
    server = hmac.new(key, b"server-confirm", hashlib.sha256).digest()
    client = hmac.new(key, b"client-confirm", hashlib.sha256).digest()
    return server, client


class PairingError(Exception):
    """Pairing failed; the message is safe to show to the device."""


def client_start(pin: str, x: Optional[int] = None) -> tuple[int, int]:
    """Client side (used by tests and tools/probe_client.py): returns (x, X)."""
    x = x if x is not None else secrets.randbelow(Q - 1) + 1
    return x, pow(G, x, P) * pow(M, pin_scalar(pin), P) % P


def client_finish(pin: str, fingerprint: bytes, x: int, big_x: int, big_y: int) -> tuple[bytes, bytes]:
    """Client side: returns (expected server confirm, client confirm)."""
    w = pin_scalar(pin)
    k = pow(big_y * pow(N, Q - w, P) % P, x, P)
    return _confirm_keys(fingerprint, big_x, big_y, k, w)


@dataclass
class ServerExchange:
    """One SPAKE2 run on the host after the device sent X."""
    y_hex: str
    server_confirm: bytes
    client_confirm: bytes


def server_respond(pin: str, fingerprint: bytes, big_x: int, y: Optional[int] = None) -> ServerExchange:
    w = pin_scalar(pin)
    y = y if y is not None else secrets.randbelow(Q - 1) + 1
    big_y = pow(G, y, P) * pow(N, w, P) % P
    k = pow(big_x * pow(M, Q - w, P) % P, y, P)
    server, client = _confirm_keys(fingerprint, big_x, big_y, k, w)
    return ServerExchange(encode(big_y).hex(), server, client)


def token_digest(token_hex: str) -> str:
    return hashlib.sha256(token_hex.encode("ascii", "replace")).hexdigest()


class PairingManager:
    """Owns the current PIN and the list of paired devices (stored in Settings).

    `on_change()` fires when the PIN appears/disappears or the device list changes.
    """

    def __init__(self, settings, on_change: Callable[[], None] = lambda: None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._settings = settings
        self._on_change = on_change
        self._clock = clock
        self._lock = threading.Lock()
        self._pin = ""
        self._pin_device = ""
        self._expires = 0.0
        self._attempts = 0
        self._timer: Optional[threading.Timer] = None

    # ----- state -----------------------------------------------------------

    @property
    def code(self) -> str:
        with self._lock:
            return self._pin if self._active_locked() else ""

    @property
    def code_device(self) -> str:
        with self._lock:
            return self._pin_device if self._active_locked() else ""

    def devices(self) -> list[dict]:
        return list(self._settings.get("paired"))

    def verify_token(self, token: object) -> Optional[dict]:
        if not isinstance(token, str) or len(token) != TOKEN_BYTES * 2:
            return None
        digest = token_digest(token)
        found = None
        for device in self._settings.get("paired"):
            if hmac.compare_digest(str(device.get("token_sha256", "")), digest):
                found = device
        return found

    def forget_all(self) -> None:
        self._settings.set("paired", [])
        log.info("forgot all paired devices")
        self._on_change()

    # ----- pairing ---------------------------------------------------------

    def begin(self, device: str) -> None:
        """Show a PIN for `device` unless one is already showing (it is then reused)."""
        changed = False
        with self._lock:
            if not self._active_locked():
                self._pin = f"{secrets.randbelow(10 ** PIN_DIGITS):0{PIN_DIGITS}d}"
                self._pin_device = device
                self._attempts = 0
                self._expires = self._clock() + PIN_LIFETIME_S
                self._arm_timer_locked()
                changed = True
                log.info("pairing requested by %s; code shown on the host", device)
        if changed:
            self._on_change()

    def exchange(self, fingerprint: bytes, x_hex: object) -> ServerExchange:
        """Run the host half of SPAKE2; each call spends one of the PIN's attempts."""
        big_x = decode_element(x_hex)
        with self._lock:
            if not self._active_locked():
                raise PairingError("the pairing code expired or was cancelled on the computer; start pairing again")
            self._attempts += 1
            pin = self._pin
            exhausted = self._attempts >= PIN_ATTEMPTS
        result = server_respond(pin, fingerprint, big_x)
        if exhausted:
            # The attempt still runs (so a right PIN on the last try works), but the
            # code disappears afterwards; finish() succeeds only with this exchange.
            self._clear(reason="attempts used up")
        return result

    def finish(self, exchange: ServerExchange, client_confirm: object, device: str) -> str:
        try:
            received = bytes.fromhex(client_confirm) if isinstance(client_confirm, str) else b""
        except ValueError:
            received = b""
        if not hmac.compare_digest(received, exchange.client_confirm):
            raise PairingError("wrong pairing code")
        token = secrets.token_hex(TOKEN_BYTES)
        paired = [d for d in self._settings.get("paired") if d.get("name") != device]
        paired.append({"name": device[:128], "token_sha256": token_digest(token),
                       "paired_at": int(time.time())})
        self._settings.set("paired", paired)
        log.info("paired with %s", device)
        self._clear(reason="paired")
        return token

    def cancel(self) -> None:
        self._clear(reason="cancelled")

    def _clear(self, reason: str) -> None:
        with self._lock:
            had = bool(self._pin)
            self._pin = self._pin_device = ""
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
        if had:
            log.info("pairing code removed (%s)", reason)
            self._on_change()

    def _active_locked(self) -> bool:
        # The timer clears (and announces) an expired code; until it fires, treat it as gone.
        return bool(self._pin) and self._clock() < self._expires

    def _arm_timer_locked(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        timer = threading.Timer(PIN_LIFETIME_S, self._clear, kwargs={"reason": "expired"})
        timer.daemon = True
        self._timer = timer
        timer.start()
