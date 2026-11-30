"""Room and satellite health, defined once (domovoi/room_health.py).

Every state and reason a satellite can get, the room roll-up, the icon
kind, and the fields GET /v1/admin/rooms carries for the dashboard and the
phone apps (docs/API_REFERENCE.md, "Room and satellite health").
"""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest

from domovoi import room_devices, room_health
from domovoi.main import app as core_app
from domovoi.room_health import Signals, room_health as rollup, satellite_health
from domovoi.satellite_abilities import Abilities
from domovoi.tests.auth_testkit import _db  # noqa: F401 — fixture
from domovoi.tests.conftest import requires_db
from domovoi.tests.test_rooms_registry import _core, admin, house  # noqa: F401 — fixtures

IDLE = {"mic_expected": True, "mic_fps": 31.2, "idle": True, "wake_loop_age_s": 0.1}


def _codes(sig: Signals) -> list[str]:
    return [r["code"] for r in satellite_health(sig)["reasons"]]


# ─── per satellite: every state ───────────────────────────────────────────


def test_online_and_fine_is_ok_and_hears() -> None:
    h = satellite_health(Signals(connected=True, sample=IDLE, synced_sha="abc", server_sha="abc"))
    assert h == {"state": "ok", "reasons": [], "label": "online", "hears": True}


def test_offline_is_down_and_deaf() -> None:
    h = satellite_health(Signals(connected=False))
    assert h["state"] == "down" and h["hears"] is False
    assert h["label"] == "offline" and _codes(Signals(connected=False)) == ["offline"]


def test_never_paired_never_seen_is_off_not_set_up() -> None:
    sig = Signals(connected=False, paired=False, ever_seen=False)
    h = satellite_health(sig)
    assert h["state"] == "off" and h["label"] == "not set up yet" and h["hears"] is False
    # Paired, or heard from once: it is set up, so it is offline.
    assert satellite_health(Signals(connected=False, paired=True, ever_seen=False))["state"] == "down"
    assert satellite_health(Signals(connected=False, paired=False, ever_seen=True))["state"] == "down"


def test_needs_upgrade_is_warn_and_still_hears() -> None:
    sig = Signals(connected=True, sample=IDLE, synced_sha="old1234", server_sha="new5678")
    h = satellite_health(sig)
    assert h["state"] == "warn" and h["hears"] is True
    assert h["label"] == "online, needs upgrade"
    assert h["reasons"] == [{"code": "needs_upgrade", "label": "needs upgrade", "severity": "warn"}]


@pytest.mark.parametrize("sig", [
    Signals(connected=True, synced_sha=None, server_sha="new"),        # never reported a version
    Signals(connected=True, synced_sha="old", server_sha=None),        # no git on the server
    Signals(connected=True, synced_sha="old", server_sha="unknown"),
    Signals(connected=True, synced_sha="old", server_sha="new", can_code_sync=False),  # a phone
])
def test_an_unknown_version_or_a_device_that_updates_itself_is_not_behind(sig) -> None:
    assert "needs_upgrade" not in _codes(sig)


# ─── per satellite: every reason ──────────────────────────────────────────


REASON_CASES = [
    (Signals(connected=True, sample={**IDLE, "mic_blocked": True}), "mic_blocked", "down", False),
    (Signals(connected=True, sample={**IDLE, "mic_fps": 0.0}), "mic_silent", "down", False),
    (Signals(connected=True, sample={**IDLE, "mic_fps": 8.0}), "mic_dropping", "warn", True),
    (Signals(connected=True, sample={**IDLE, "wake_loop_age_s": 95.0}), "not_listening", "down", False),
    (Signals(connected=True, sample={**IDLE, "wake_loop_age_s": None}), "not_listening", "down", False),
    (Signals(connected=True, upgrade_state="running"), "upgrading", "warn", True),
    (Signals(connected=False, upgrade_state="running"), "upgrading", "warn", False),
    (Signals(connected=True, upgrade_state="rolled_back"), "upgrade_rolled_back", "warn", True),
    (Signals(connected=True, synced_sha="a", server_sha="b"), "needs_upgrade", "warn", True),
    (Signals(connected=True, cannot_claim=True), "update_on_device", "warn", True),
    (Signals(connected=True, sample={"reboot_needed": "network settings"}), "reboot_needed", "warn", True),
    (Signals(connected=True, sample={"throttled_flags": ["under_voltage"]}), "power_weak", "warn", True),
    (Signals(connected=True, settings_ignored=("music device setting ignored",)),
     "setting_ignored", "warn", True),
    (Signals(connected=True, sample={"settings_ignored": ["x"]}), "setting_ignored", "warn", True),
    (Signals(connected=True, sample={"battery": {"percent": 12, "charging": False, "on_power": False}}),
     "battery_low", "warn", True),
    (Signals(connected=True, mic_enabled=False), "mic_off", "ok", False),
    (Signals(connected=False), "offline", "down", False),
    (Signals(connected=False, paired=False, ever_seen=False), "not_set_up", "off", False),
]


@pytest.mark.parametrize("sig, code, state, hears", REASON_CASES)
def test_each_reason(sig, code, state, hears) -> None:
    h = satellite_health(sig)
    assert code in _codes(sig)
    assert h["state"] == state and h["hears"] is hears
    label = room_health.REASONS[code][1]
    assert label in h["label"]


def test_every_reason_code_is_covered_by_a_case() -> None:
    covered = {case[1] for case in REASON_CASES}
    assert covered == set(room_health.REASONS)


@pytest.mark.parametrize("sample", [
    {**IDLE, "wake_loop_age_s": 95.0, "idle": False},                 # a turn is open
    {**IDLE, "mic_fps": 0.0, "mic_expected": False},                  # a mic-less build
    {"throttled_flags": ["under_voltage_occurred"]},                  # in the past only
    {"battery": {"percent": 12, "charging": True}},                   # on its charger
    {"battery": {"percent": 40, "charging": False}},
    {"mic_fps": 31.0},                                                # no wake-loop field at all
])
def test_signals_that_are_not_problems(sample) -> None:
    assert satellite_health(Signals(connected=True, sample=sample))["state"] == "ok"


def test_the_most_serious_reason_comes_first_and_sets_the_state() -> None:
    sig = Signals(connected=True, sample={**IDLE, "mic_blocked": True},
                  synced_sha="a", server_sha="b")
    h = satellite_health(sig)
    assert h["state"] == "down" and _codes(sig) == ["mic_blocked", "needs_upgrade"]
    assert h["label"] == "online, microphone blocked, needs upgrade"


def test_a_mic_less_device_is_not_called_broken_for_a_silent_mic() -> None:
    sig = Signals(connected=True, mic_enabled=False, sample={**IDLE, "mic_fps": 0.0})
    assert _codes(sig) == ["mic_off"]


def test_a_stale_sample_says_nothing() -> None:
    old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=30)).isoformat()
    fresh = dt.datetime.now(dt.timezone.utc).isoformat()
    live = SimpleNamespace(mic_enabled=True, abilities=Abilities(declared=False, names=frozenset()))
    for at, expect in ((old, []), (fresh, ["mic_blocked"])):
        state = SimpleNamespace(satellite_health={"s1": {"received_at": at, "sample": {"mic_blocked": True}}},
                                satellite_synced_sha={})
        sig = room_health.signals_for(state, satellite_id="s1", live=live, paired=True, ever_seen=True,
                                      server_sha=None, cannot_claim=False, upgrades={})
        assert _codes(sig) == expect


# ─── the room roll-up ─────────────────────────────────────────────────────


def _h(state, hears):
    return {"state": state, "hears": hears}


@pytest.mark.parametrize("sats, state", [
    ([], "empty"),
    ([_h("ok", True)], "ok"),
    ([_h("ok", True), _h("ok", True)], "ok"),
    ([_h("ok", True), _h("off", False)], "ok"),           # a satellite not set up yet is no problem
    ([_h("ok", True), _h("warn", True)], "warn"),
    ([_h("ok", True), _h("down", False)], "warn"),        # one offline, the room still hears
    ([_h("warn", True)], "warn"),
    ([_h("down", False)], "deaf"),
    ([_h("down", False), _h("down", False)], "deaf"),
    ([_h("off", False)], "deaf"),                         # nothing in the room can hear
    ([_h("ok", False)], "deaf"),                          # a mic-less device alone
    ([_h("warn", False), _h("off", False)], "deaf"),      # upgrading, offline for now
])
def test_room_rollup(sats, state) -> None:
    r = rollup(sats)
    assert r["state"] == state and r["total"] == len(sats)
    assert r["hearing"] == sum(1 for s in sats if s["hears"])
    assert r["label"]


def test_room_rollup_labels() -> None:
    assert rollup([])["label"] == "no satellites"
    assert rollup([_h("down", False)])["label"] == "can't hear"
    assert rollup([_h("ok", True), _h("warn", True)])["label"] == "a satellite needs attention"
    assert rollup([_h("ok", True), _h("warn", True), _h("down", False)])["label"] == \
        "2 satellites need attention"
    assert rollup([_h("ok", True), _h("ok", True)])["label"] == "all satellites fine"


# ─── icon kind ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("board, sat_type, kind", [
    (None, "voice", "voice"), ("raspberry_pi_zero_2_w", None, "voice"), ("linux_pc", "voice", "voice"),
    ("windows_pc", "voice", "voice"), ("android_room", "voice", "phone"), ("ios_room", None, "phone"),
    (None, "video", "video"), ("android_room", "video", "video"),
])
def test_kind(board, sat_type, kind) -> None:
    assert room_health.satellite_kind(board, sat_type) == kind


# ─── the API carries it ───────────────────────────────────────────────────


@requires_db
async def test_the_rooms_api_carries_satellite_and_room_health(house, admin, monkeypatch) -> None:  # noqa: F811
    from domovoi import git_version

    async def sha(*a, **kw):
        return "new5678"

    monkeypatch.setattr(git_version, "cached_current_sha", sha)
    h = house
    reg = room_devices.registry(core_app)
    await reg.refresh()
    pi = SimpleNamespace(satellite_id=h["a"], room_id=h["kitchen"], mic_enabled=True,
                         abilities=Abilities(declared=True,
                                             names=frozenset({"code_sync", "wake_claim"})))
    reg.satellites.update({h["a"]: pi})
    monkeypatch.setattr(core_app.state, "satellite_synced_sha", {h["a"]: "old1234"}, raising=False)
    async with _core() as c:
        body = (await c.get("/v1/admin/rooms", headers=admin)).json()
    rooms = {r["room_id"]: r for r in body["rooms"]}
    kitchen, den = rooms[h["kitchen"]], rooms[h["den"]]
    sats = {s["satellite_id"]: s for s in kitchen["satellites"]}
    a, b = sats[h["a"]], sats[h["b"]]
    # Every old field is still there.
    for key in ("satellite_id", "name", "sat_type", "board", "paired", "connected",
                "speaks_for_room", "output_latency_us", "calibrated_at", "needs_update"):
        assert key in a
    assert a["kind"] == "voice" and a["version"] == "old1234"
    assert a["health"]["state"] == "warn" and a["health"]["hears"] is True
    assert a["health"]["label"] == "online, needs upgrade"
    assert [r["code"] for r in a["health"]["reasons"]] == ["needs_upgrade"]
    assert b["health"]["state"] == "down" and b["health"]["label"] == "offline"
    assert "last_seen_at" in b
    assert kitchen["health"] == {"state": "warn", "label": "2 satellites need attention",
                                 "hearing": 1, "total": 2, "problems": 2}
    assert den["health"]["state"] == "deaf"
