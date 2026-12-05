import asyncio
import contextlib
import dataclasses
import logging
import math
import time
from collections import Counter
from collections.abc import Callable, Coroutine, Iterable
from datetime import timedelta
from typing import Any

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_track_time_interval

from . import zcl
from .engine.source import with_source
from .engine.types import Observation, Source
from .mqtt_source import ObservationSink, normalise_ieee, parse_observation
from .z2m import (
    CALIBRATION_S,
    DEFAULT_PROBES,
    BulbValue,
    Device,
    Devices,
    Setting,
    async_restore_raised,
    is_outglow_model,
)

_LOGGER = logging.getLogger(__name__)
DOMAIN_ZHA = "zha"
SCAN_S = 5.0
LINES_READ_S = 1800.0
NEW_LINK_READ_S = 60.0
ZDO_PROFILE = 0x0000
DEVICE_ANNOUNCE = 0x0013
ACTIVITY_MAX = 5
WATCHED = frozenset({zcl.ON_OFF, zcl.LEVEL, zcl.COLOR, zcl.OCCUPANCY, zcl.SENSE})
LINK_ATTRS = (zcl.A_LINES, zcl.A_LINE_SENSITIVITY, zcl.A_LINE_ACTIVITY, zcl.A_LINE_STATE)
OBSERVED = ("motion_links", "occupancy", "state", "brightness", "color_temp")
ATTRS: dict[Setting, int] = {
    "sensing": zcl.A_PROBES,
    "probes": zcl.A_PROBES,
    "sensitivity": zcl.A_SENSITIVITY,
    "auto_calibration": zcl.A_AUTO_CALIBRATION,
    "self_tuning": zcl.A_SELF_TUNING,
    "calibrate": zcl.A_CALIBRATE,
}
LIGHT_READS = ((zcl.ON_OFF, 0x0000), (zcl.LEVEL, 0x0000), (zcl.COLOR, zcl.A_COLOR_TEMP))


def gateway(hass: HomeAssistant) -> Any:
    from homeassistant.components.zha.helpers import get_zha_gateway

    return get_zha_gateway(hass)


def ready(hass: HomeAssistant) -> bool:
    try:
        return getattr(gateway(hass), "application_controller", None) is not None
    except ImportError, KeyError, ValueError:
        return False


def zha_ieee(ieee: str) -> str:
    digits = ieee.removeprefix("0x")
    return ":".join(digits[i : i + 2] for i in range(0, len(digits), 2))


def ieee_of(value: object) -> str | None:
    if value is None:
        return None
    return normalise_ieee("0x" + str(value).replace(":", ""))


def sense_state(values: dict[int, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    rate = values.get(zcl.A_PROBES)
    if isinstance(rate, int):
        out["motion_probes"] = rate
        out["motion_sensing"] = "ON" if rate else "OFF"
        if not rate:
            out.update(occupancy=False, motion_calibration_left=0)
    for attr, key in ((zcl.A_SENSITIVITY, "motion_sensitivity"), (zcl.A_CALIBRATE, "motion_calibration_left")):
        if isinstance(values.get(attr), int):
            out[key] = values[attr]
    for attr, key in ((zcl.A_SELF_TUNING, "motion_self_tuning"), (zcl.A_AUTO_CALIBRATION, "motion_auto_calibration")):
        if isinstance(values.get(attr), int):
            out[key] = bool(values[attr])
    return out


def sense_value(device: Device, setting: Setting, value: BulbValue) -> int:
    match setting:
        case "sensing":
            probes = device.state.get("motion_probes")
            known = (
                probes if isinstance(probes, int) and not isinstance(probes, bool) and probes > 0 else DEFAULT_PROBES
            )
            return known if value is True else 0
        case "calibrate":
            return CALIBRATION_S if value == "start" else 0
        case _:
            return int(value)


def written(response: object) -> bool:
    records = getattr(response, "status_records", None)
    if records is None:
        status = getattr(response, "status", None)
        return status is not None and int(status) == 0
    return all(int(getattr(record, "status", 1)) == 0 for record in records)


def _noop() -> None:
    return None


class _Quiet:
    def observe(self, obs: Observation) -> None:
        return None

    def bridge_changed(self) -> None:
        return None

    def availability_changed(self, ieee: str, online: bool) -> None:
        return None


class ZhaHub:
    kind = "zha"

    def __init__(
        self, hass: HomeAssistant, devices: Devices, sink: ObservationSink, clock: Callable[[], float]
    ) -> None:
        self._hass = hass
        self.devices = devices
        self._sink = sink
        self._clock = clock
        self.messages = 0
        self._app: Any = None
        self._zigpy: dict[str, Any] = {}
        self._next_scan = -math.inf
        self._unsubs: list[CALLBACK_TYPE] = []
        self._reading: set[str] = set()
        self._link_read: dict[str, float] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    async def async_start(self) -> None:
        self._unsubs.append(async_track_time_interval(self._hass, self._lines_due, timedelta(seconds=LINES_READ_S)))

    @callback
    def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        for task in self._tasks:
            task.cancel()
        self._tasks.clear()
        self._detach()

    def flush(self, t: float) -> None:
        if t >= self._next_scan:
            self.scan(t)

    def _detach(self) -> None:
        if self._app is not None:
            self._app.remove_listener(self)
            self._app = None

    def _gateway(self) -> Any:
        try:
            found = gateway(self._hass)
        except ImportError, KeyError, ValueError:
            found = None
        app = getattr(found, "application_controller", None)
        if app is not self._app:
            self._detach()
            if app is not None:
                app.add_listener(self)
                self._app = app
        return found if app is not None else None

    def _name(self, ieee: str, zdev: Any) -> str:
        for entry in dr.async_get(self._hass).async_get_devices(identifiers={(DOMAIN_ZHA, zha_ieee(ieee))}):
            if entry.name_by_user or entry.name:
                return str(entry.name_by_user or entry.name)
        return str(getattr(zdev, "name", None) or ieee)

    def scan(self, t: float, read: bool = True) -> None:
        self._next_scan = t + SCAN_S
        found = self._gateway()
        online = found is not None
        changed = self.devices.bridge_online != online or self.devices.info_seen != online
        self.devices.bridge_online = online
        self.devices.info_seen = online
        if found is None:
            self._zigpy.clear()
            if changed:
                self._sink.bridge_changed()
            return
        fresh: list[Device] = []
        zigpy: dict[str, Any] = {}
        for zdev in list(found.devices.values()):
            zig = getattr(zdev, "device", None)
            ieee = ieee_of(getattr(zig, "ieee", None))
            if ieee is None or getattr(zdev, "is_coordinator", False):
                continue
            model = str(getattr(zdev, "model", "") or "")
            endpoint = getattr(zig, "endpoints", {}).get(1)
            old = self.devices.get(ieee)
            fresh.append(
                Device(
                    ieee=ieee,
                    name=self._name(ieee, zdev),
                    model=model,
                    outglow=is_outglow_model(model),
                    sensing_capable=zcl.SENSE in getattr(endpoint, "in_clusters", {}),
                    available=bool(getattr(zdev, "available", True)),
                    state=old.state if old is not None else {},
                )
            )
            zigpy[ieee] = zig
        fresh.sort(key=lambda d: d.ieee)
        names = Counter(d.name for d in fresh)
        fresh = [dataclasses.replace(d, name=f"{d.name} ({d.ieee[-4:]})") if names[d.name] > 1 else d for d in fresh]
        self._zigpy = zigpy
        before = {d.ieee: d for d in self.devices.all()}
        shape = [(d.ieee, d.name, d.model, d.outglow, d.sensing_capable) for d in fresh]
        changed = changed or shape != [(d.ieee, d.name, d.model, d.outglow, d.sensing_capable) for d in before.values()]
        self.devices.replace(fresh, t)
        if changed:
            self._sink.bridge_changed()
        for device in fresh:
            old_device = before.get(device.ieee)
            if old_device is not None and old_device.available != device.available:
                self._sink.availability_changed(device.ieee, device.available)
            if read and device.outglow and device.available and (old_device is None or not old_device.available):
                self._read_later(device.ieee, settings=True)

    def _spawn(self, coro: Coroutine[Any, Any, None], name: str) -> None:
        task = self._hass.async_create_background_task(coro, name)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _read_later(self, ieee: str, settings: bool) -> None:
        if ieee in self._reading:
            return
        self._reading.add(ieee)
        self._spawn(self._async_read(ieee, settings), f"outglow read {ieee}")

    @callback
    def _lines_due(self, _now: Any) -> None:
        for device in self.devices.bulbs():
            if device.available and device.sensing_capable and self.devices.sensing(device):
                self._read_later(device.ieee, settings=False)

    def _clusters(self, ieee: str) -> Iterable[int]:
        endpoint = getattr(self._zigpy.get(ieee), "endpoints", {}).get(1)
        return getattr(endpoint, "in_clusters", {})

    async def _async_read(self, ieee: str, settings: bool) -> None:
        try:
            clusters = self._clusters(ieee)
            sense = zcl.SENSE in clusters
            if settings:
                for cluster, attr in LIGHT_READS:
                    if cluster in clusters:
                        await self.async_read(ieee, cluster, [attr], None)
                if sense:
                    await self.async_read(ieee, zcl.SENSE, zcl.SETTINGS)
                if zcl.OCCUPANCY in clusters:
                    await self.async_read(ieee, zcl.OCCUPANCY, [0x0000], None)
            if sense:
                await self.async_read(ieee, zcl.SENSE, [zcl.A_LINES])
                await self.async_read(ieee, zcl.SENSE, [zcl.A_LINE_SENSITIVITY])
        except HomeAssistantError as err:
            _LOGGER.debug("Could not read %s (%s)", ieee, err)
        finally:
            self._reading.discard(ieee)

    async def _request(self, ieee: str, cluster: int, frame: Callable[[int], bytes]) -> Any:
        zig = self._zigpy.get(ieee)
        if zig is None:
            raise HomeAssistantError(f"{ieee} is not in ZHA")
        seq = zig.get_sequence()
        try:
            return await zig.request(zcl.PROFILE_HA, cluster, 1, 1, seq, frame(seq), expect_reply=True)
        except asyncio.CancelledError, HomeAssistantError:
            raise
        except Exception as err:
            raise HomeAssistantError(f"{ieee} did not answer ({str(err) or type(err).__name__})") from err

    async def async_read(
        self, ieee: str, cluster: int, attrs: Iterable[int], manufacturer: int | None = zcl.MANUFACTURER
    ) -> None:
        await self._request(ieee, cluster, lambda seq: zcl.read_frame(seq, list(attrs), manufacturer))

    async def _write(self, ieee: str, attr: int, value: int) -> None:
        response = await self._request(ieee, zcl.SENSE, lambda seq: zcl.write_frame(seq, attr, value))
        if not written(response):
            raise HomeAssistantError(f"{ieee} refused the write of 0x{attr:04x}")

    async def async_write(self, device: Device, setting: Setting, value: BulbValue) -> None:
        attr, number = ATTRS[setting], sense_value(device, setting, value)
        await self._write(device.ieee, attr, number)
        self.devices.update_state(device.ieee, sense_state({attr: number}))
        with contextlib.suppress(HomeAssistantError):
            await self.async_read(device.ieee, zcl.SENSE, zcl.SETTINGS)

    async def async_activity_rate(self, ieee: str, rate: float) -> None:
        value = max(0, min(ACTIVITY_MAX, round(rate)))
        await self._write(ieee, zcl.A_ACTIVITY_RATE, value)
        self.devices.options.setdefault(ieee, {})["motion_activity_rate"] = value

    def identifiers(self, ieee: str) -> set[tuple[str, str]]:
        return {(DOMAIN_ZHA, zha_ieee(ieee))}

    def follow_reconnect(self, sent: Callable[[], Iterable[set[str]]], retry: Callable[[], None]) -> CALLBACK_TYPE:
        return _noop

    def _neighbour(self, nwk: int) -> str | None:
        try:
            return ieee_of(self._app.get_device(nwk=nwk).ieee)
        except AttributeError, KeyError:
            return None

    def handle_message(self, sender: Any, profile: int, cluster: int, src_ep: int, dst_ep: int, message: bytes) -> None:
        ieee = ieee_of(getattr(sender, "ieee", None))
        device = self.devices.get(ieee) if ieee else None
        if device is None or not device.outglow:
            return
        if profile == ZDO_PROFILE and cluster == DEVICE_ANNOUNCE:
            self._read_later(device.ieee, settings=True)
            return
        if profile != zcl.PROFILE_HA or src_ep != 1 or cluster not in WATCHED:
            return
        frame = zcl.parse(bytes(message))
        if frame is None or not frame.values:
            return
        if frame.manufacturer not in ((None, zcl.MANUFACTURER) if cluster == zcl.SENSE else (None,)):
            return
        self._apply(device, cluster, frame)

    def _apply(self, device: Device, cluster: int, frame: zcl.Frame) -> None:
        values = frame.values
        update: dict[str, Any] = {}
        new_link = False
        source: Source = "unknown"
        match cluster:
            case zcl.SENSE:
                update = sense_state(values)
                if isinstance(values.get(zcl.A_ACTIVITY_RATE), int):
                    self.devices.options.setdefault(device.ieee, {})["motion_activity_rate"] = values[
                        zcl.A_ACTIVITY_RATE
                    ]
                if any(attr in values for attr in LINK_ATTRS):
                    known = device.state.get("motion_links")
                    update["motion_links"] = zcl.merge_links(
                        known if isinstance(known, list) else [], values, self._neighbour
                    )
                    new_link = zcl.unknown_links(update["motion_links"], values)
                    if zcl.A_LINE_ACTIVITY in values:
                        source = "activity"
                    elif zcl.A_LINES in values and frame.command == zcl.READ_RSP:
                        source = "lines"
            case zcl.OCCUPANCY if isinstance(values.get(0x0000), int):
                update["occupancy"] = bool(values[0x0000] & 1)
            case zcl.ON_OFF if isinstance(values.get(0x0000), int):
                update["state"] = "ON" if values[0x0000] else "OFF"
            case zcl.LEVEL if isinstance(values.get(0x0000), int):
                update["brightness"] = values[0x0000]
            case zcl.COLOR if isinstance(values.get(zcl.A_COLOR_TEMP), int):
                update["color_temp"] = values[zcl.A_COLOR_TEMP]
        self.messages += 1
        self.devices.update_state(device.ieee, update)
        if new_link:
            self._links_changed(device.ieee)
        if not any(key in update for key in OBSERVED):
            return
        obs = parse_observation(self._clock(), device.ieee, device.state)
        if obs is not None:
            self._sink.observe(with_source(obs, source))

    def _links_changed(self, ieee: str) -> None:
        t = self._clock()
        if t - self._link_read.get(ieee, -math.inf) < NEW_LINK_READ_S:
            return
        self._link_read[ieee] = t
        self._read_later(ieee, settings=False)

    async def async_read_rates(self, ieees: Iterable[str]) -> None:
        for ieee in ieees:
            device = self.devices.get(ieee)
            if device is None or not device.available:
                continue
            try:
                await self.async_read(ieee, zcl.SENSE, [zcl.A_ACTIVITY_RATE])
            except HomeAssistantError as err:
                _LOGGER.debug("Could not read the activity rate of %s (%s)", ieee, err)


async def async_probe(hass: HomeAssistant, wait: float) -> dict[str, str]:
    hub = ZhaHub(hass, Devices(), _Quiet(), time.time)
    hub.scan(time.time(), read=False)
    bulbs = hub.devices.bulbs()
    try:
        async with asyncio.timeout(wait):
            for device in bulbs:
                if device.available and device.sensing_capable:
                    with contextlib.suppress(HomeAssistantError):
                        await hub.async_read(device.ieee, zcl.SENSE, [zcl.A_PROBES, zcl.A_ACTIVITY_RATE])
    except TimeoutError:
        _LOGGER.debug("Not every bulb answered within %s s", wait)
    finally:
        hub.async_stop()
    devices = hub.devices
    return {
        "bulbs": str(len(bulbs)),
        "sensing": str(sum(1 for d in bulbs if d.sensing_capable and devices.sensing(d))),
        "reporting": str(sum(1 for d in bulbs if (devices.activity_rate(d.ieee) or 0) > 0)),
    }


async def async_restore_left(hass: HomeAssistant, rates: dict[str, float]) -> bool:
    hub = ZhaHub(hass, Devices(), _Quiet(), time.time)
    hub.scan(time.time(), read=False)
    try:
        if not hub.devices.bridge_online:
            return False
        await hub.async_read_rates(sorted(rates))
        known = {ieee: rate for ieee, rate in rates.items() if hub.devices.activity_rate(ieee) is not None}
        asked = set(known)
        await async_restore_raised(hub.devices, known, set(), hub.async_activity_rate)
    finally:
        hub.async_stop()
    for ieee in asked - set(known):
        del rates[ieee]
    return not rates
