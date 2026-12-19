"""Minimal Annex-B helpers: NAL scanning and SPS/PPS repair for IDR frames."""

from __future__ import annotations

from typing import Iterator, Optional

NAL_SLICE = 1
NAL_IDR = 5
NAL_SEI = 6
NAL_SPS = 7
NAL_PPS = 8
NAL_AUD = 9

_START_CODE = b"\x00\x00\x01"


def iter_nal_units(access_unit: bytes) -> Iterator[tuple[int, bytes]]:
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
        yield access_unit[start] & 0x1F, access_unit[start:end]


def nal_types(access_unit: bytes) -> list[int]:
    return [nal_type for nal_type, _ in iter_nal_units(access_unit)]


class ParameterSetCache:
    """Guarantee that every IDR access unit carries SPS and PPS.

    Some encoders emit parameter sets only once. Android needs them on every
    IDR so a client that joins (or recovers) mid-stream can start decoding.
    """

    def __init__(self) -> None:
        self._sps: Optional[bytes] = None
        self._pps: Optional[bytes] = None

    def process(self, access_unit: bytes) -> tuple[bytes, bool]:
        """Return (access_unit, is_idr), prepending cached SPS/PPS when missing."""
        units = list(iter_nal_units(access_unit))
        has_sps = has_pps = is_idr = False
        for nal_type, nal in units:
            if nal_type == NAL_SPS:
                self._sps, has_sps = nal, True
            elif nal_type == NAL_PPS:
                self._pps, has_pps = nal, True
            elif nal_type == NAL_IDR:
                is_idr = True
        if not is_idr or (has_sps and has_pps) or not (self._sps and self._pps):
            return access_unit, is_idr

        # Rebuild the access unit; an AUD must stay the first NAL unit.
        missing = []
        if not has_sps:
            missing.append(self._sps)
        if not has_pps:
            missing.append(self._pps)
        ordered = []
        if units and units[0][0] == NAL_AUD:
            ordered.append(units.pop(0)[1])
        ordered.extend(missing)
        ordered.extend(nal for _, nal in units)
        return b"".join(b"\x00\x00\x00\x01" + nal for nal in ordered), True
