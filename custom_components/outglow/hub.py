from collections.abc import Callable, Iterable
from typing import Protocol

from homeassistant.core import CALLBACK_TYPE

from .z2m import BulbValue, Device, Devices, Setting


class Hub(Protocol):
    kind: str
    devices: Devices
    messages: int

    async def async_start(self) -> None: ...

    def async_stop(self) -> None: ...

    def flush(self, t: float) -> None: ...

    async def async_write(self, device: Device, setting: Setting, value: BulbValue) -> None: ...

    async def async_activity_rate(self, ieee: str, rate: float) -> None: ...

    def identifiers(self, ieee: str) -> set[tuple[str, str]]: ...

    def follow_reconnect(self, sent: Callable[[], Iterable[set[str]]], retry: Callable[[], None]) -> CALLBACK_TYPE: ...
