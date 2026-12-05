from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

PROFILE_HA = 0x0104
MANUFACTURER = 0x1141
ON_OFF = 0x0006
LEVEL = 0x0008
COLOR = 0x0300
OCCUPANCY = 0x0406
SENSE = 0xFC5E

READ = 0x00
READ_RSP = 0x01
WRITE = 0x02
REPORT = 0x0A

A_SENSITIVITY = 0x0000
A_PROBES = 0x0001
A_LINES = 0x0002
A_CALIBRATE = 0x0003
A_SELF_TUNING = 0x0004
A_LINE_SENSITIVITY = 0x0005
A_AUTO_CALIBRATION = 0x0006
A_ACTIVITY_RATE = 0x0007
A_ZONE = 0xFF43
A_LINE_STATE = 0xFF46
A_LINE_ACTIVITY = 0xFF47
A_COLOR_TEMP = 0x0007

U8 = 0x20
SETTINGS = (A_SENSITIVITY, A_PROBES, A_CALIBRATE, A_SELF_TUNING, A_AUTO_CALIBRATION, A_ACTIVITY_RATE)

FIXED: dict[int, int] = {
    0x08: 1,
    0x09: 2,
    0x0A: 3,
    0x0B: 4,
    0x10: 1,
    0x18: 1,
    0x19: 2,
    0x1A: 3,
    0x1B: 4,
    0x20: 1,
    0x21: 2,
    0x22: 3,
    0x23: 4,
    0x24: 5,
    0x25: 6,
    0x26: 7,
    0x27: 8,
    0x28: 1,
    0x29: 2,
    0x2A: 3,
    0x2B: 4,
    0x2C: 5,
    0x2D: 6,
    0x2E: 7,
    0x2F: 8,
    0x30: 1,
    0x31: 2,
    0x38: 2,
    0x39: 4,
    0x3A: 8,
    0xE0: 4,
    0xE1: 4,
    0xE2: 4,
    0xE8: 2,
    0xE9: 2,
    0xEA: 4,
    0xF0: 8,
    0xF1: 16,
}
SIGNED = range(0x28, 0x30)
STRINGS: dict[int, int] = {0x41: 1, 0x42: 1, 0x43: 2, 0x44: 2}


@dataclass(frozen=True, slots=True)
class Frame:
    seq: int
    command: int
    manufacturer: int | None
    values: dict[int, Any] = field(default_factory=dict)


def _value(data: bytes, at: int, kind: int) -> tuple[Any, int] | None:
    size = FIXED.get(kind)
    if size is not None:
        if at + size > len(data):
            return None
        raw = data[at : at + size]
        if kind in (0x38, 0x39, 0x3A, 0xF0, 0xF1):
            return bytes(raw), at + size
        return int.from_bytes(raw, "little", signed=kind in SIGNED), at + size
    width = STRINGS.get(kind)
    if width is None or at + width > len(data):
        return None
    length = int.from_bytes(data[at : at + width], "little")
    start = at + width
    if length == (1 << (8 * width)) - 1:
        return None, start
    if start + length > len(data):
        return None
    raw = bytes(data[start : start + length])
    return (raw.decode("utf-8", "replace") if kind in (0x42, 0x44) else raw), start + length


def parse(data: bytes) -> Frame | None:
    if len(data) < 3:
        return None
    control = data[0]
    if control & 0x03 != 0 or not control & 0x08:
        return None
    at = 1
    manufacturer = None
    if control & 0x04:
        if len(data) < 5:
            return None
        manufacturer = int.from_bytes(data[1:3], "little")
        at = 3
    seq, command = data[at], data[at + 1]
    at += 2
    if command not in (REPORT, READ_RSP):
        return None
    values: dict[int, Any] = {}
    while at + 3 <= len(data):
        attr = int.from_bytes(data[at : at + 2], "little")
        at += 2
        if command == READ_RSP:
            status = data[at]
            at += 1
            if status != 0:
                continue
            if at >= len(data):
                break
        kind = data[at]
        decoded = _value(data, at + 1, kind)
        if decoded is None:
            break
        values[attr], at = decoded
    return Frame(seq, command, manufacturer, values)


def _header(seq: int, command: int, manufacturer: int | None) -> bytes:
    if manufacturer is None:
        return bytes([0x00, seq & 0xFF, command])
    return bytes([0x04, *manufacturer.to_bytes(2, "little"), seq & 0xFF, command])


def read_frame(seq: int, attrs: Sequence[int], manufacturer: int | None = None) -> bytes:
    return _header(seq, READ, manufacturer) + b"".join(a.to_bytes(2, "little") for a in attrs)


def write_frame(seq: int, attr: int, value: int, manufacturer: int | None = MANUFACTURER) -> bytes:
    return _header(seq, WRITE, manufacturer) + attr.to_bytes(2, "little") + bytes([U8, value & 0xFF])


def _i8(value: int) -> int:
    return value - 256 if value > 127 else value


def merge_links(
    known: Sequence[Mapping[str, Any]], values: Mapping[int, Any], neighbour: Callable[[int], str | None]
) -> list[dict[str, Any]]:
    by = {str(link.get("address")): dict(link) for link in known if isinstance(link, Mapping)}
    lines = values.get(A_LINES)
    if isinstance(lines, bytes):
        seen: set[str] = set()
        for o in range(0, len(lines) - 5, 6):
            nwk = int.from_bytes(lines[o : o + 2], "little")
            address = f"0x{nwk:04x}"
            seen.add(address)
            link = by.get(address, {})
            ieee = neighbour(nwk)
            link.update(
                address=address,
                signal=_i8(lines[o + 2]),
                noise=round(10 * lines[o + 3] / 8) / 10,
                activity=lines[o + 4],
                motion=bool(lines[o + 5] & 1),
                slot=lines[o + 5] >> 4,
            )
            if ieee is not None:
                link["ieee_address"] = ieee
            by[address] = link
        by = {a: link for a, link in by.items() if a in seen}
    sensitivity = values.get(A_LINE_SENSITIVITY)
    if isinstance(sensitivity, bytes):
        for o in range(0, len(sensitivity) - 3, 4):
            address = f"0x{int.from_bytes(sensitivity[o : o + 2], 'little'):04x}"
            if isinstance(lines, bytes) and address not in by:
                continue
            link = by.setdefault(address, {"address": address})
            link.update(sensitivity=sensitivity[o + 2], calibrated_sensitivity=sensitivity[o + 3])
    activity = values.get(A_LINE_ACTIVITY)
    if isinstance(activity, bytes):
        for o in range(0, len(activity) - 2, 3):
            found = by.get(f"0x{int.from_bytes(activity[o : o + 2], 'little'):04x}")
            if found is not None:
                found["activity"] = activity[o + 2]
    state = values.get(A_LINE_STATE)
    if isinstance(state, int):
        for link in by.values():
            slot = link.get("slot")
            if isinstance(slot, int):
                link["motion"] = bool(state & (1 << slot))
    return [by[a] for a in sorted(by)]


def unknown_links(links: Sequence[Mapping[str, Any]], values: Mapping[int, Any]) -> bool:
    activity = values.get(A_LINE_ACTIVITY)
    if not isinstance(activity, bytes):
        return False
    known = {str(link.get("address")) for link in links}
    return any(
        f"0x{int.from_bytes(activity[o : o + 2], 'little'):04x}" not in known for o in range(0, len(activity) - 2, 3)
    )
