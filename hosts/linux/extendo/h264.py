"""Minimal Annex-B helpers: NAL scanning and parameter-set repair for keyframes.

Handles H.264 and H.265/HEVC (the NAL header differs; the Annex-B framing does not).
"""

from __future__ import annotations

from typing import Iterator, Optional

NAL_SLICE = 1
NAL_IDR = 5
NAL_SEI = 6
NAL_SPS = 7
NAL_PPS = 8
NAL_AUD = 9

# HEVC (ITU-T H.265 table 7-1)
HEVC_IRAP = range(16, 22)  # BLA 16-18, IDR 19-20, CRA 21
HEVC_IDR = (19, 20)
HEVC_VPS = 32
HEVC_SPS = 33
HEVC_PPS = 34
HEVC_AUD = 35

_START_CODE = b"\x00\x00\x01"


def iter_nal_units(access_unit: bytes, hevc: bool = False) -> Iterator[tuple[int, bytes]]:
    """Yield (nal_type, nal_payload_without_start_code) for each NAL unit."""
    positions = []
    index = access_unit.find(_START_CODE)
    while index >= 0:
        positions.append(index + 3)
        index = access_unit.find(_START_CODE, index + 3)
    for number, start in enumerate(positions):
        if start >= len(access_unit):
            continue
        end = positions[number + 1] - 3 if number + 1 < len(positions) else len(access_unit)
        # A 4-byte start code leaves one zero byte at the end of the previous NAL.
        while end > start and number + 1 < len(positions) and access_unit[end - 1] == 0:
            end -= 1
        header = access_unit[start]
        yield ((header >> 1) & 0x3F) if hevc else (header & 0x1F), access_unit[start:end]


def nal_types(access_unit: bytes, hevc: bool = False) -> list[int]:
    return [nal_type for nal_type, _ in iter_nal_units(access_unit, hevc)]


class ParameterSetCache:
    """Guarantee that every keyframe access unit carries its parameter sets.

    Some encoders emit parameter sets only once. Android needs them on every
    keyframe so a client that joins (or recovers) mid-stream can start decoding.
    H.264: SPS + PPS before IDR slices. HEVC: VPS + SPS + PPS before IRAP pictures.
    """

    def __init__(self, codec: str = "h264") -> None:
        self.hevc = codec == "h265"
        if self.hevc:
            self._kinds = (HEVC_VPS, HEVC_SPS, HEVC_PPS)
            self._aud = HEVC_AUD
        else:
            self._kinds = (NAL_SPS, NAL_PPS)
            self._aud = NAL_AUD
        self._cache: dict[int, bytes] = {}

    def _is_key(self, nal_type: int) -> bool:
        return nal_type in HEVC_IRAP if self.hevc else nal_type == NAL_IDR

    def process(self, access_unit: bytes) -> tuple[bytes, bool]:
        """Return (access_unit, is_keyframe), prepending cached parameter sets when missing."""
        units = list(iter_nal_units(access_unit, self.hevc))
        present: set[int] = set()
        is_key = False
        for nal_type, nal in units:
            if nal_type in self._kinds:
                self._cache[nal_type] = nal
                present.add(nal_type)
            elif self._is_key(nal_type):
                is_key = True
        missing_kinds = [kind for kind in self._kinds if kind not in present]
        if not is_key or not missing_kinds or any(kind not in self._cache for kind in self._kinds):
            return access_unit, is_key

        # Rebuild the access unit; an AUD must stay the first NAL unit. Parameter sets go
        # in VPS, SPS, PPS order ahead of the ones already present.
        ordered = []
        if units and units[0][0] == self._aud:
            ordered.append(units.pop(0)[1])
        ordered.extend(self._cache[kind] for kind in missing_kinds)
        ordered.extend(nal for _, nal in units)
        return b"".join(b"\x00\x00\x00\x01" + nal for nal in ordered), True
