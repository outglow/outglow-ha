from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.typing import MqttMockHAClient

from custom_components.outglow import leftover, repairs, zcl, zha
from custom_components.outglow.const import CONF_HUB, DOMAIN, HUB_ZHA, ISSUE_RATES_LEFT, LEFTOVER_ZHA
from custom_components.outglow.coordinator import OutglowCoordinator
from tests.integration.common import Clock

A = "0x0000000000000001"
B = "0x0000000000000002"
PLUG = "0x00000000000000aa"
NWK = {A: 0x1001, B: 0x1002, PLUG: 0x10AA}
SENSE_CLUSTERS = (zcl.ON_OFF, zcl.LEVEL, zcl.COLOR, zcl.OCCUPANCY, zcl.SENSE)


def colon(ieee: str) -> str:
    return zha.zha_ieee(ieee)


def u8(value: int) -> bytes:
    return bytes([zcl.U8, value])


def octets(data: bytes) -> bytes:
    return bytes([0x41, len(data)]) + data


def line(tx: str, rssi: int, activity: int, slot: int, motion: bool = False) -> bytes:
    return NWK[tx].to_bytes(2, "little") + bytes([rssi & 0xFF, 4, activity, slot << 4 | int(motion)])


def activity_report(seq: int, levels: dict[str, int], mask: int) -> bytes:
    body = b"".join(NWK[tx].to_bytes(2, "little") + bytes([level]) for tx, level in levels.items())
    head = bytes([0x1C, 0x41, 0x11, seq, zcl.REPORT, 0x47, 0xFF])
    return head + octets(body) + bytes([0x46, 0xFF, 0x19]) + mask.to_bytes(2, "little")


class FakeApp:
    def __init__(self) -> None:
        self.listeners: list[Any] = []
        self.by_nwk: dict[int, Any] = {}

    def add_listener(self, listener: Any) -> int:
        self.listeners.append(listener)
        return id(listener)

    def remove_listener(self, listener: Any) -> None:
        self.listeners.remove(listener)

    def get_device(self, nwk: int) -> Any:
        return self.by_nwk[nwk]

    def deliver(self, sender: Any, cluster: int, data: bytes) -> None:
        for listener in list(self.listeners):
            listener.handle_message(sender, zcl.PROFILE_HA, cluster, 1, 1, data)


class FakeBulb:
    def __init__(self, app: FakeApp, ieee: str, clusters: tuple[int, ...] = SENSE_CLUSTERS) -> None:
        self.app = app
        self.ieee = colon(ieee)
        self.nwk = NWK[ieee]
        self.endpoints = {1: SimpleNamespace(in_clusters=dict.fromkeys(clusters))}
        self.seq = 0
        self.sent: list[tuple[int, bytes]] = []
        self.fail = False
        self.refuse = False
        self.attrs: dict[tuple[int, int], bytes] = {
            (zcl.ON_OFF, 0): bytes([0x10, 1]),
            (zcl.LEVEL, 0): u8(120),
            (zcl.COLOR, zcl.A_COLOR_TEMP): bytes([0x21]) + (300).to_bytes(2, "little"),
            (zcl.OCCUPANCY, 0): bytes([0x18, 0]),
            (zcl.SENSE, zcl.A_SENSITIVITY): u8(40),
            (zcl.SENSE, zcl.A_PROBES): u8(5),
            (zcl.SENSE, zcl.A_CALIBRATE): u8(0),
            (zcl.SENSE, zcl.A_SELF_TUNING): u8(0),
            (zcl.SENSE, zcl.A_AUTO_CALIBRATION): u8(1),
            (zcl.SENSE, zcl.A_ACTIVITY_RATE): u8(2),
        }
        app.by_nwk[self.nwk] = self

    def lines(self, *items: bytes) -> None:
        self.attrs[(zcl.SENSE, zcl.A_LINES)] = octets(b"".join(items))

    def get_sequence(self) -> int:
        self.seq = (self.seq + 1) & 0xFF
        return self.seq

    def writes(self) -> list[tuple[int, int]]:
        out = []
        for cluster, data in self.sent:
            frame = data[3:] if data[0] & 0x04 else data[1:]
            if frame[1] == zcl.WRITE:
                out.append((int.from_bytes(frame[2:4], "little"), frame[5]))
                assert cluster == zcl.SENSE
                assert data[:3] == bytes([0x04, 0x41, 0x11])
        return out

    async def request(
        self, profile: int, cluster: int, src_ep: int, dst_ep: int, seq: int, data: bytes, expect_reply: bool = True
    ) -> Any:
        assert (profile, src_ep, dst_ep, data[3 if data[0] & 0x04 else 1]) == (zcl.PROFILE_HA, 1, 1, seq)
        self.sent.append((cluster, bytes(data)))
        if self.fail:
            raise TimeoutError
        mfr = data[0] & 0x04
        at = 3 if mfr else 1
        command = data[at + 1]
        body = data[at + 2 :]
        if command == zcl.WRITE:
            attr = int.from_bytes(body[:2], "little")
            if self.refuse:
                return SimpleNamespace(status_records=[SimpleNamespace(status=0x86, attrid=attr)])
            self.attrs[(cluster, attr)] = bytes(body[2:4])
            if attr == zcl.A_SENSITIVITY:
                self.attrs[(cluster, zcl.A_AUTO_CALIBRATION)] = u8(0)
            return SimpleNamespace(status_records=[SimpleNamespace(status=0)])
        records = b""
        for o in range(0, len(body), 2):
            attr = int.from_bytes(body[o : o + 2], "little")
            value = self.attrs.get((cluster, attr))
            records += body[o : o + 2] + (bytes([0]) + value if value is not None else bytes([0x86]))
        head = bytes([0x1C, 0x41, 0x11]) if mfr else bytes([0x18])
        self.app.deliver(self, cluster, head + bytes([seq, zcl.READ_RSP]) + records)
        return SimpleNamespace(status_records=[])


class FakeZha:
    def __init__(self) -> None:
        self.app = FakeApp()
        self.a = FakeBulb(self.app, A)
        self.b = FakeBulb(self.app, B)
        self.plug = FakeBulb(self.app, PLUG, (zcl.ON_OFF,))
        self.a.lines(line(B, -60, 3, 0))
        self.b.lines(line(A, -62, 2, 0))
        self.zdevs = {
            A: SimpleNamespace(
                device=self.a, model="outglow-tw", available=True, name="Outglow A", is_coordinator=False
            ),
            B: SimpleNamespace(
                device=self.b, model="outglow-tw", available=True, name="Outglow B", is_coordinator=False
            ),
            PLUG: SimpleNamespace(device=self.plug, model="TS011F", available=True, name="Plug", is_coordinator=False),
        }
        self.coordinator = SimpleNamespace(
            device=None, model="", available=True, name="Coordinator", is_coordinator=True
        )
        self.up = True

    @property
    def devices(self) -> dict[str, Any]:
        return {**self.zdevs, "coordinator": self.coordinator}

    @property
    def application_controller(self) -> FakeApp:
        return self.app


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeZha:
    found = FakeZha()

    def gateway(hass: HomeAssistant) -> FakeZha:
        if not found.up:
            raise ValueError("No gateway object exists")
        return found

    monkeypatch.setattr(zha, "gateway", gateway)
    return found


async def _setup(hass: HomeAssistant, clock: Clock) -> tuple[MockConfigEntry, OutglowCoordinator]:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HUB: HUB_ZHA}, unique_id=HUB_ZHA)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry, entry.runtime_data


def test_zcl_parses_the_firmware_frames_and_builds_requests() -> None:
    frame = zcl.parse(activity_report(9, {B: 7}, 0x0001))
    assert frame == zcl.Frame(9, zcl.REPORT, 0x1141, {0xFF47: bytes([0x02, 0x10, 7]), 0xFF46: 1})
    rsp = bytes([0x18, 3, zcl.READ_RSP, 0x00, 0x00, 0x86, 0x05, 0x00, 0x00, 0x42, 2]) + b"hi"
    assert zcl.parse(rsp) == zcl.Frame(3, zcl.READ_RSP, None, {5: "hi"})
    signed = bytes([0x18, 1, zcl.REPORT, 0, 0, 0x29, 0xFE, 0xFF, 1, 0, 0x99, 1])
    assert zcl.parse(signed) == zcl.Frame(1, zcl.REPORT, None, {0: -2})
    assert zcl.parse(bytes([0x18, 1, zcl.REPORT, 0, 0, 0x41, 0xFF])) == zcl.Frame(1, zcl.REPORT, None, {0: None})
    assert zcl.parse(bytes([0x18, 1, zcl.REPORT, 0, 0, 0x41, 5, 1])) == zcl.Frame(1, zcl.REPORT, None, {})
    assert zcl.parse(bytes([0x19, 1, 0x01])) is None
    assert zcl.parse(bytes([0x00, 1, zcl.REPORT, 0, 0, 0x10, 1])) is None
    assert zcl.parse(bytes([0x18, 1, zcl.READ_RSP, 0, 0, 0])) == zcl.Frame(1, zcl.READ_RSP, None, {})
    assert zcl.parse(bytes([0x18, 1, zcl.READ])) is None
    assert zcl.parse(bytes([0x1C, 0x41])) is None
    assert zcl.read_frame(7, [0x0002], zcl.MANUFACTURER) == bytes([0x04, 0x41, 0x11, 7, 0x00, 0x02, 0x00])
    assert zcl.read_frame(8, [0x0000]) == bytes([0x00, 8, 0x00, 0x00, 0x00])
    assert zcl.write_frame(9, 0x0007, 4) == bytes([0x04, 0x41, 0x11, 9, 0x02, 0x07, 0x00, 0x20, 4])


def test_links_merge_lines_sensitivities_levels_and_motion_bits() -> None:
    names = {NWK[B]: B}
    lines = line(B, -60, 3, 1) + NWK[PLUG].to_bytes(2, "little") + bytes([0xC4, 8, 1, 0x00])
    links = zcl.merge_links([], {zcl.A_LINES: lines}, names.get)
    assert links == [
        {
            "address": "0x1002",
            "ieee_address": B,
            "signal": -60,
            "noise": 0.5,
            "activity": 3,
            "motion": False,
            "slot": 1,
        },
        {"address": "0x10aa", "signal": -60, "noise": 1.0, "activity": 1, "motion": False, "slot": 0},
    ]
    sens = NWK[B].to_bytes(2, "little") + bytes([30, 35]) + (0x2222).to_bytes(2, "little") + bytes([1, 1])
    links = zcl.merge_links(links, {zcl.A_LINE_SENSITIVITY: sens}, names.get)
    assert [(lk["address"], lk.get("sensitivity")) for lk in links] == [("0x1002", 30), ("0x10aa", None), ("0x2222", 1)]
    levels = NWK[B].to_bytes(2, "little") + bytes([9]) + (0x3333).to_bytes(2, "little") + bytes([4])
    links = zcl.merge_links(links, {zcl.A_LINE_ACTIVITY: levels, zcl.A_LINE_STATE: 0b10}, names.get)
    assert links[0]["activity"] == 9
    assert links[0]["motion"] is True
    assert links[1]["motion"] is False
    links = zcl.merge_links(links, {zcl.A_LINES: line(B, -61, 3, 1), zcl.A_LINE_SENSITIVITY: sens}, names.get)
    assert [(lk["address"], lk["signal"], lk["sensitivity"]) for lk in links] == [("0x1002", -61, 30)]


async def test_zha_bulbs_are_read_and_their_reports_observed(hass: HomeAssistant, fake: FakeZha, clock: Clock) -> None:
    zha_entry = MockConfigEntry(domain="zha")
    zha_entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=zha_entry.entry_id, identifiers={("zha", colon(A))}, name="Kitchen"
    )
    light = er.async_get(hass).async_get_or_create("light", "zha", "a-light", device_id=device.id)
    _entry, c = await _setup(hass, clock)
    assert [(d.ieee, d.name, d.sensing_capable) for d in c.devices.bulbs()] == [
        (A, "Kitchen", True),
        (B, "Outglow B", True),
    ]
    assert c.devices.get(PLUG) is not None
    assert c.light_entities == {light.entity_id: A}
    assert fake.plug.sent == []
    assert [cluster for cluster, _ in fake.a.sent] == [
        *SENSE_CLUSTERS[:3],
        zcl.SENSE,
        zcl.OCCUPANCY,
        zcl.SENSE,
        zcl.SENSE,
    ]
    assert fake.a.writes() == []
    state = c.devices.get(A).state  # type: ignore[union-attr]
    assert state["state"] == "ON"
    assert (state["brightness"], state["color_temp"], state["occupancy"]) == (120, 300, False)
    assert (state["motion_probes"], state["motion_sensing"], state["motion_auto_calibration"]) == (5, "ON", True)
    assert c.devices.activity_rate(A) == 2
    assert state["motion_links"][0]["ieee_address"] == B
    assert state["motion_links"][0]["signal"] == -60
    messages = c.source.messages
    fake.app.deliver(fake.a, zcl.SENSE, activity_report(40, {B: 12}, 0x0001))
    fake.app.deliver(fake.a, zcl.SENSE, activity_report(41, {B: 12}, 0x0001)[:3] + b"\x2a\x0a")
    fake.app.deliver(fake.plug, zcl.ON_OFF, bytes([0x18, 1, zcl.REPORT, 0, 0, 0x10, 0]))
    fake.app.deliver(fake.a, 0x0B05, bytes([0x18, 1, zcl.REPORT, 0, 0, 0x20, 0]))
    fake.app.deliver(fake.a, zcl.SENSE, bytes([0x1C, 0x22, 0x11, 1, zcl.REPORT, 0x01, 0, 0x20, 0]))
    assert c.source.messages == messages + 1
    assert c.last_activity[A] == clock()
    assert state["motion_links"][0]["activity"] == 12
    assert state["motion_links"][0]["motion"] is True
    fake.app.deliver(fake.a, zcl.OCCUPANCY, bytes([0x18, 2, zcl.REPORT, 0, 0, 0x18, 1]))
    fake.app.deliver(fake.a, zcl.ON_OFF, bytes([0x18, 3, zcl.REPORT, 0, 0, 0x10, 0]))
    assert (state["occupancy"], state["state"]) == (True, "OFF")
    fake.zdevs[A].available = False
    clock.advance(zha.SCAN_S)
    c.tick()
    assert c.devices.offline() == frozenset({A})
    fake.zdevs[A].available = True
    sent = len(fake.a.sent)
    clock.advance(zha.SCAN_S)
    c.tick()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert c.devices.offline() == frozenset()
    assert len(fake.a.sent) == sent + 7


async def test_zha_writes_a_setting_and_the_activity_rate_of_a_session(
    hass: HomeAssistant, fake: FakeZha, clock: Clock
) -> None:
    _entry, c = await _setup(hass, clock)
    preview = c.writer.preview(A, "probes", 3, clock())
    await c.writer.async_write(A, "probes", 3, preview["confirm_token"], clock())
    assert fake.a.writes() == [(zcl.A_PROBES, 3)]
    for value in (False, True):
        token = c.writer.preview(A, "sensing", value, clock())["confirm_token"]
        await c.writer.async_write(A, "sensing", value, token, clock())
    token = c.writer.preview(A, "calibrate", "start", clock())["confirm_token"]
    await c.writer.async_write(A, "calibrate", "start", token, clock())
    token = c.writer.preview(A, "sensitivity", 55, clock())["confirm_token"]
    await c.writer.async_write(A, "sensitivity", 55, token, clock())
    assert fake.a.writes()[1:] == [(zcl.A_PROBES, 0), (zcl.A_PROBES, 5), (zcl.A_CALIBRATE, 60), (zcl.A_SENSITIVITY, 55)]
    assert c.devices.current(c.devices.get(A), "calibrate") == "start"  # type: ignore[arg-type]
    assert c.devices.current(c.devices.get(A), "auto_calibration") is False  # type: ignore[arg-type]
    fake.a.refuse = True
    token = c.writer.preview(A, "sensitivity", 50, clock())["confirm_token"]
    with pytest.raises(HomeAssistantError, match="refused"):
        await c.writer.async_write(A, "sensitivity", 50, token, clock())
    fake.a.refuse = False
    c.devices.update_state(B, {"motion_sensing": "OFF"})
    await c.sessions.async_start("Evening", True)
    assert fake.a.writes()[-1] == (zcl.A_ACTIVITY_RATE, 4)
    assert fake.b.writes() == []
    assert c.sessions.rate_restore == {A: 2.0}
    assert await c.sessions.async_restore_rates()
    assert fake.a.writes()[-1] == (zcl.A_ACTIVITY_RATE, 2)
    assert c.sessions.rate_restore == {}
    fake.a.fail = True
    with pytest.raises(HomeAssistantError, match="did not answer"):
        await c.source.async_activity_rate(A, 4)
    assert c.devices.activity_rate(A) == 2


async def test_zha_hub_follows_the_gateway_and_says_when_zha_is_gone(
    hass: HomeAssistant, fake: FakeZha, clock: Clock
) -> None:
    entry, c = await _setup(hass, clock)
    assert len(fake.app.listeners) == 1
    fake.up = False
    clock.advance(zha.SCAN_S)
    c.tick()
    assert c.devices.bridge_online is False
    assert repairs.wanted(c)["bridge_offline"] == ("zha_offline", {})
    assert c.frame is not None
    assert c.frame.status == "degraded"
    assert fake.app.listeners == []
    fake.up = True
    fake.zdevs[A].name = "Renamed"
    clock.advance(zha.SCAN_S)
    c.tick()
    assert c.devices.get(A).name == "Renamed"  # type: ignore[union-attr]
    assert len(fake.app.listeners) == 1
    await hass.config_entries.async_unload(entry.entry_id)
    assert fake.app.listeners == []


async def test_zha_setup_waits_for_zha(hass: HomeAssistant, fake: FakeZha) -> None:
    fake.up = False
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HUB: HUB_ZHA}, unique_id=HUB_ZHA)
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_config_flow_finds_the_bulbs_in_zha(hass: HomeAssistant, fake: FakeZha) -> None:
    MockConfigEntry(domain="zha").add_to_hass(hass)
    fake.b.attrs[(zcl.SENSE, zcl.A_ACTIVITY_RATE)] = u8(0)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "zha_summary"
    assert result["description_placeholders"] == {"bulbs": "2", "sensing": "2", "reporting": "1"}
    assert fake.app.listeners == []
    assert fake.a.writes() == []
    assert [len(bulb.sent) for bulb in (fake.a, fake.b, fake.plug)] == [1, 1, 0]
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_HUB: HUB_ZHA}


async def test_config_flow_asks_for_the_hub_when_both_are_there(
    hass: HomeAssistant, mqtt_mock: MqttMockHAClient, fake: FakeZha
) -> None:
    MockConfigEntry(domain="zha").add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["z2m", "zha"]
    fake.up = False
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "zha"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "zha_not_ready"


async def test_rates_left_by_a_removed_zha_entry_are_restored_through_zha(hass: HomeAssistant, fake: FakeZha) -> None:
    fake.a.attrs[(zcl.SENSE, zcl.A_ACTIVITY_RATE)] = u8(4)
    fake.b.attrs[(zcl.SENSE, zcl.A_ACTIVITY_RATE)] = u8(1)
    fake.zdevs[B].available = False
    assert not await leftover.async_keep(hass, LEFTOVER_ZHA, {A: 0.0, B: 0.0})
    assert fake.a.writes() == [(zcl.A_ACTIVITY_RATE, 0)]
    assert await leftover.async_peek(hass, LEFTOVER_ZHA) == {B: 0.0}
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_RATES_LEFT)
    assert issue is not None
    assert issue.translation_key == "rates_not_restored_zha"
    fake.zdevs[B].available = True
    assert await leftover.async_retry(hass)
    assert fake.b.writes() == []
    assert await leftover.async_peek(hass, LEFTOVER_ZHA) == {}
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_RATES_LEFT) is None
    fake.up = False
    assert not await leftover.async_keep(hass, LEFTOVER_ZHA, {A: 0.0})
    fake.up = True
    await leftover.async_forget(hass, LEFTOVER_ZHA)


async def test_zha_names_stay_apart_and_a_restarted_or_new_neighbour_is_read(
    hass: HomeAssistant, fake: FakeZha, clock: Clock
) -> None:
    fake.zdevs[A].name = fake.zdevs[B].name = "Outglow outglow-tw"
    _entry, c = await _setup(hass, clock)
    assert [d.name for d in c.devices.bulbs()] == ["Outglow outglow-tw (0001)", "Outglow outglow-tw (0002)"]
    sent = len(fake.a.sent)
    for listener in fake.app.listeners:
        listener.handle_message(fake.a, 0x0000, 0x0013, 0, 0, bytes(12))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(fake.a.sent) == sent + 7
    sent = len(fake.a.sent)
    fake.app.deliver(fake.a, zcl.ON_OFF, bytes([0x1C, 0x41, 0x11, 1, zcl.REPORT, 0, 0, 0x10, 0]))
    assert c.devices.get(A).state["state"] == "ON"  # type: ignore[union-attr]
    NWK["0x0000000000000003"] = 0x1003
    fake.a.lines(line(B, -60, 3, 0), line("0x0000000000000003", -70, 1, 1))
    for seq in (50, 51):
        fake.app.deliver(fake.a, zcl.SENSE, activity_report(seq, {"0x0000000000000003": 9}, 0x0002))
        await hass.async_block_till_done(wait_background_tasks=True)
    assert [cluster for cluster, _ in fake.a.sent[sent:]] == [zcl.SENSE, zcl.SENSE]
    links = c.devices.get(A).state["motion_links"]  # type: ignore[union-attr]
    assert [link["address"] for link in links] == ["0x1002", "0x1003"]
    del NWK["0x0000000000000003"]
