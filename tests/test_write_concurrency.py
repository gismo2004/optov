"""A write that arrives while something else is talking to the controller.

The link carries one telegram at a time, but a poll and a write are each several telegrams, so
they interleave. Two things must still hold: a poll that finishes after a write must not put
back the value the write replaced, and two writes to one shared byte must not undo each other.

The coordinator imports Home Assistant, which the test run does not have, so the few names it
takes from there are stubbed and the integration is loaded as a package without its
`__init__`.
"""

import asyncio
import contextlib
import importlib
import sys
import types
from datetime import UTC, datetime
from pathlib import Path

import pytest

PACKAGE = "optov_under_test"
SOURCE = Path(__file__).resolve().parent.parent / "custom_components" / "optov"


class _Names(type):
    """Any attribute is its own name: enough for constants like Platform.SENSOR."""

    def __getattr__(cls, name):
        return name


class _Constants(metaclass=_Names):
    pass


class _Stub:
    """Stands in for any Home Assistant class, subscripted or not."""

    def __init__(self, *args, **kwargs):
        pass

    def __class_getitem__(cls, item):
        return cls


def _stub_home_assistant():
    def module(name, **attrs):
        mod = types.ModuleType(name)
        mod.__dict__.update(attrs)
        sys.modules.setdefault(name, mod)

    module("homeassistant")
    module("homeassistant.config_entries", ConfigEntry=_Stub)
    module("homeassistant.const", Platform=_Constants, EntityCategory=_Constants)
    module("homeassistant.core", HomeAssistant=_Stub, callback=lambda f: f)
    module("homeassistant.helpers")
    for name in ("device_registry", "entity_registry", "issue_registry"):
        module(f"homeassistant.helpers.{name}", DeviceInfo=dict)
    module("homeassistant.helpers.storage", Store=_Stub)
    module(
        "homeassistant.helpers.update_coordinator",
        DataUpdateCoordinator=_Stub,
        UpdateFailed=Exception,
    )
    module(
        "homeassistant.util",
        dt=types.SimpleNamespace(now=lambda: datetime.now(UTC)),
    )


@pytest.fixture(scope="module")
def coordinator_module():
    _stub_home_assistant()
    package = types.ModuleType(PACKAGE)
    package.__path__ = [str(SOURCE)]
    sys.modules[PACKAGE] = package
    return importlib.import_module(f"{PACKAGE}.coordinator")


# Operating mode and a flag sharing one byte, the way the catalog lays them out.
REGISTER = 0x2323
MODE = {
    "id": "mode",
    "name": "mode",
    "address": REGISTER,
    "bytes": 1,
    "bit_start": 0,
    "bit_length": 4,
    # Int keys, as profiles.DeviceProfile turns the catalog's into.
    "options": {0: "off", 2: "heat"},
}
FLAG = {
    "id": "flag",
    "name": "flag",
    "address": REGISTER,
    "bytes": 1,
    "bit_start": 7,
    "bit_length": 1,
}
OTHER = {"id": "other", "name": "other", "address": 0x2400, "bytes": 1}


class FakeController:
    """Memory behind the link. Every telegram yields, so concurrent callers interleave."""

    protocol = "P300"

    def __init__(self):
        self.memory = {REGISTER: bytes([0x00]), OTHER["address"]: bytes([0x05])}
        self.hold = {}  # address -> Event a read of it waits for

    async def read_raw(self, address, length, fc=None):
        await asyncio.sleep(0)
        if address in self.hold:
            await self.hold[address].wait()
        return self.memory[address]

    async def write_raw(self, address, data, fc=None):
        await asyncio.sleep(0)
        self.memory[address] = bytes(data)
        return True


def _coordinator(module, controller):
    c = module.OptolinkCoordinator.__new__(module.OptolinkCoordinator)
    c.__dict__.update(
        client=controller,
        profile=types.SimpleNamespace(
            sensors=[],
            binary_sensors=[],
            numbers=[],
            selects=[MODE],
            switches=[FLAG, OTHER],
            schedules={},
        ),
        data={},
        async_update_listeners=lambda: None,
        _write_lock=asyncio.Lock(),
        _cycle_data=None,
        _cycle_blocks={},
        _unsupported_addresses=set(),
        _skipped_this_session=set(),
        _absent_seen={},
        _absent_by_hand=set(),
        _probe_targets=[],
        _probed_values={},
        _equipment_checked=True,
        _learned={},
        _store=None,
        _nothing_usable={},
        _polling=False,
        _cycle_unreachable=None,
        _cycle_answered=0,
        _current_telegrams=0,
        _current_bytes=0,
        _last_read={},
        _last_publish=0.0,
        _force_full_sweep=False,
        _read_cost=0.05,
        _recent_shares=[],
        _backoff=1.0,
        _error_history_dp=None,
        _gfa_dp=None,
        scan_interval_seconds=15.0,
        update_interval=None,
        sensor_status={},
        sensor_status_raw={},
        custom_writable=set(),
        # Today already started, so the poll does not open a new day of write counts.
        writes_today={},
        _writes_day=datetime.now(UTC).date().isoformat(),
    )
    # Everything a poll does beyond reading and publishing is beside the point here.
    c._should_poll = lambda item, domain: True
    c._select_due = lambda items: {item["id"] for item, _ in items}
    c.clock_datapoint = lambda: None
    c._check_dst_rule = lambda data: None
    c._disable_unsupported_entities = lambda raw: None
    return c


def test_poll_finishing_after_a_write_keeps_the_written_value(coordinator_module):
    async def scenario():
        controller = FakeController()
        c = _coordinator(coordinator_module, controller)
        # The poll reads the mode, then stalls on a later datapoint while the write runs.
        controller.hold[OTHER["address"]] = asyncio.Event()
        poll = asyncio.create_task(c._async_update_data())
        while c._current_telegrams < 2:
            await asyncio.sleep(0)
        await c.async_write_item(MODE, 2)
        assert c.data["mode"] == "heat"
        controller.hold[OTHER["address"]].set()
        return await poll

    data = asyncio.run(scenario())
    assert data["mode"] == "heat"


def test_two_writes_to_one_byte_both_land(coordinator_module):
    async def scenario():
        controller = FakeController()
        c = _coordinator(coordinator_module, controller)
        await asyncio.gather(c.async_write_item(MODE, 2), c.async_write_item(FLAG, 1))
        return controller.memory[REGISTER][0]

    assert (
        asyncio.run(scenario()) == 0x21
    )  # mode 2 in the top four bits, flag in the lowest


def test_a_reading_made_writable_shows_what_the_controller_holds_after_the_write(
    coordinator_module,
):
    # The catalog has these as readings, so a write publishes nothing for them by itself; the
    # entity would show the old state until the next poll, like a write that never happened.
    status = {
        "id": "status",
        "name": "status",
        "address": 0x3303,
        "bytes": 1,
        "options": {0: "Aus", 1: "Ein"},
    }
    bit = {"id": "bit", "name": "bit", "address": 0x3304, "bytes": 1}

    async def scenario():
        controller = FakeController()
        controller.memory.update({0x3303: bytes([0]), 0x3304: bytes([0])})
        c = _coordinator(coordinator_module, controller)
        c.profile.sensors.append(status)
        c.profile.binary_sensors.append(bit)
        c.custom_writable = {"status", "bit"}
        await c.async_write_item(status, 1)
        await c.async_write_item(bit, 1)
        return controller.memory, c.data

    memory, data = asyncio.run(scenario())
    assert memory[0x3303] == bytes([1]) and memory[0x3304] == bytes([1])
    assert data["status"] == "Ein" and data["bit"] is True


PROGRAMME = {
    "address": 0x2000,
    "format": "phase3",
    "day_bytes": 24,
    "default_level": 0,
    "levels": [0, 1, 2, 3],
    "windows_per_day": 8,
    "mapping_type": 5,
}


class FakeProgrammes:
    """A controller holding one weekly programme. The first read can be held halfway."""

    protocol = "P300"

    def __init__(self, decode):
        self.decode = decode
        self.days = {day: bytes(24) for day in range(7)}
        self.hold = asyncio.Event()
        self.held = asyncio.Event()  # set once the first read is waiting
        self.reads = 0
        self.writes = []  # day indexes written

    async def read_circuit_schedule(self, base_addr, *, day_bytes, fmt, **kwargs):
        self.reads += 1
        snapshot = dict(self.days)
        if self.reads == 1:
            self.held.set()
            await self.hold.wait()
        names = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
        return {names[i]: self.decode(raw, fmt, 0) for i, raw in snapshot.items()}

    async def read_schedule_days(self, base_addr, day_indexes, *, fmt, **kwargs):
        await asyncio.sleep(0)
        names = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
        return {names[i]: self.decode(self.days[i], fmt, 0) for i in day_indexes}

    async def write_day_schedule(self, base_addr, day_idx, raw, **kwargs):
        await asyncio.sleep(0)
        self.writes.append(day_idx)
        self.days[day_idx] = bytes(raw)


def test_programme_read_in_the_background_keeps_an_edit(coordinator_module):
    async def scenario():
        controller = FakeProgrammes(coordinator_module.decode_day_schedule)
        c = _coordinator(coordinator_module, controller)
        c.profile.schedules = {"hc1": PROGRAMME}
        c.schedules = {}
        c.schedule_read_at = {}
        c._unsupported_schedules = set()
        background = asyncio.create_task(c.async_refresh_schedules())
        await controller.held.wait()
        edit = asyncio.create_task(
            c.async_set_schedule_window("hc1", "mon", 1, "06:00", "22:00", 2)
        )
        for _ in range(20):
            await asyncio.sleep(0)
        controller.hold.set()
        await asyncio.gather(background, edit)
        return c.schedules["hc1"]["mon"]

    windows = asyncio.run(scenario())
    assert [(w["start"], w["end"], w["mode"]) for w in windows] == [
        ("06:00", "22:00", 2)
    ]


def test_a_command_sends_the_catalogs_bytes_and_nothing_else_can_be_sent(
    coordinator_module,
):
    sent = []

    class Controller(FakeController):
        async def write_raw(self, address, data, fc=None):
            sent.append((address, bytes(data), fc))

    async def scenario():
        c = _coordinator(coordinator_module, Controller())
        c.profile.commands = [
            {"id": "reset", "address": 0xA050, "data": "2E", "fc_write": "Remote_Procedure_Call"},
            {"id": "clear", "address": 0xA009, "data": "", "fc_write": "Remote_Procedure_Call"},
            {"id": "starts", "address": 0x0880, "data": "00000000", "fc_write": "Virtual_WRITE"},
        ]  # fmt: skip

        async def no_refresh():
            pass

        c.async_request_refresh = no_refresh
        for command in ("reset", "clear", "starts"):
            await c.async_run_command(command)
        with pytest.raises(ValueError):
            await c.async_run_command("restart")

    asyncio.run(scenario())
    assert sent == [
        (0xA050, b"\x2e", 0x07),
        (0xA009, b"", 0x07),
        (0x0880, bytes(4), 0x02),
    ]


class _Registry:
    """The entity registry as far as retiring a sensor uses it."""

    def __init__(self, by_hand=()):
        self.entries = {
            f"sensor.{name}": types.SimpleNamespace(
                disabled=False,
                options={"optov": {"manual": True}} if name in by_hand else {},
            )
            for name in ("tank", "collector")
        }
        self.disabled = []

    def async_get_entity_id(self, domain, platform, unique_id):
        return f"{domain}.{unique_id.removeprefix('ctl_')}"

    def async_get(self, entity_id):
        return self.entries.get(entity_id)

    def async_update_entity(self, entity_id, **changes):
        self.entries[entity_id].disabled = True
        self.disabled.append(entity_id)


def _retiring_with(module, registry, monkeypatch):
    c = _coordinator(module, FakeController())
    c.profile.sensors = [
        {"id": name, "name": name, "address": 0x0100 + i, "bytes": 2}
        for i, name in enumerate(("tank", "collector"))
    ]
    c.__dict__.update(hass=None, _retired_item_ids=set(), _retired_addresses=set())
    monkeypatch.setattr(module.OptolinkCoordinator, "stable_id", "ctl")
    monkeypatch.setattr(
        module,
        "er",
        types.SimpleNamespace(
            async_get=lambda hass: registry,
            RegistryEntryDisabler=types.SimpleNamespace(INTEGRATION="integration"),
        ),
    )
    return c, lambda status: module.OptolinkCoordinator._disable_unsupported_entities(
        c, status
    )


NOT_FITTED, FITTED = 6, 0


def test_a_sensor_switched_on_by_hand_stays_on_when_it_reads_as_not_fitted(
    coordinator_module, monkeypatch
):
    registry = _Registry(by_hand={"collector"})
    c, cycle = _retiring_with(coordinator_module, registry, monkeypatch)

    for _ in range(coordinator_module.ABSENT_READINGS_BEFORE_RETIRING + 2):
        cycle({"tank": NOT_FITTED, "collector": NOT_FITTED})

    # The one nobody chose is retired; the one chosen by hand is left to its owner.
    assert registry.disabled == ["sensor.tank"]
    assert c._retired_item_ids == {"tank"}


def test_a_retired_sensor_that_reads_as_fitted_again_is_no_longer_retired(
    coordinator_module, monkeypatch
):
    registry = _Registry()
    c, cycle = _retiring_with(coordinator_module, registry, monkeypatch)
    c._retired_item_ids = {"tank", "collector"}

    cycle({"collector": FITTED})

    assert c._retired_item_ids == {"tank"}
    assert c._learned["retired_items"] == ["tank"]


def test_sensors_retired_as_not_fitted_are_asked_again_after_a_start(
    coordinator_module,
):
    reloads = []

    class Controller(FakeController):
        async def read_raw(self, address, length, fc=None):
            # The status is the second byte: the first sensor is there, the other is not.
            return bytes([0x10, 0x00 if address == 0x0100 else 0x06])

    async def scenario():
        c = _coordinator(coordinator_module, Controller())
        c.profile.sensors = [
            {"id": name, "name": name, "address": 0x0100 + i, "bytes": 2,
             "status_bit_start": 8, "status_bit_length": 8, "enabled_by_default": on}
            for i, (name, on) in enumerate(
                (("tank", True), ("collector", True), ("spare", False))
            )
        ]  # fmt: skip
        c.__dict__.update(
            _retired_item_ids={"tank", "collector", "spare"},
            _retired_addresses=set(),
            config_entry=types.SimpleNamespace(entry_id="entry"),
            hass=types.SimpleNamespace(
                config_entries=types.SimpleNamespace(
                    async_schedule_reload=reloads.append
                )
            ),
        )

        async def saved(**values):
            c._learned.update(values)

        c.async_save_learned_now = saved
        return c, await c._async_recheck_not_fitted()

    c, changed = asyncio.run(scenario())
    assert changed and reloads == ["entry"]
    assert c._learned["retired_items"] == ["collector", "spare"]


def test_raw_write_waits_for_a_setting_write(coordinator_module):
    async def scenario():
        controller = FakeController()
        c = _coordinator(coordinator_module, controller)

        async def no_refresh():
            pass

        c.async_request_refresh = no_refresh
        await asyncio.gather(
            c.async_write_item(MODE, 2),
            c.async_write_custom_datapoint(REGISTER, bytes([0x01])),
        )
        return controller.memory[REGISTER][0]

    # The raw write came second, so its byte stands whole; interleaved, the setting write would
    # have written its patch over it.
    assert asyncio.run(scenario()) == 0x01


def _programme_coordinator(module):
    controller = FakeProgrammes(module.decode_day_schedule)
    controller.hold.set()  # no read is held here
    controller.encode = module.encode_day_schedule
    c = _coordinator(module, controller)
    c.profile.schedules = {"hc1": PROGRAMME}
    c.schedules = {}
    c.schedule_read_at = {}
    c._unsupported_schedules = set()
    return c, controller


def _window(controller, day, start, end):
    phase = [{"window": 1, "start": start, "end": end, "mode": 2}]
    raw = controller.encode(phase, "phase3", 0, [0, 1, 2, 3])
    controller.days[day] = bytes(raw)


def test_a_programme_unchanged_on_the_controller_is_written(coordinator_module):
    async def scenario():
        c, controller = _programme_coordinator(coordinator_module)
        await c.async_refresh_schedules()
        await c.async_set_schedule_window("hc1", "mon", 1, "06:00", "22:00", 2)
        return c, controller

    c, controller = asyncio.run(scenario())
    assert controller.writes == [0]
    assert c.schedules["hc1"]["mon"][0]["start"] == "06:00"
    assert c.schedule_read_at["hc1"]


def test_a_programme_changed_on_the_controller_is_not_written_over(coordinator_module):
    async def scenario():
        c, controller = _programme_coordinator(coordinator_module)
        await c.async_refresh_schedules()
        _window(controller, 3, "07:00", "09:00")  # someone edits Thursday at the panel
        try:
            await c.async_set_schedule_window("hc1", "mon", 1, "06:00", "22:00", 2)
        except coordinator_module.ScheduleChanged as err:
            return c, controller, err
        raise AssertionError("a changed programme must not be written over silently")

    c, controller, err = asyncio.run(scenario())
    assert err.days == ["thu"]
    assert controller.writes == []
    # The controller's version is what the entity shows now.
    assert c.schedules["hc1"]["thu"][0]["start"] == "07:00"


def test_force_writes_over_a_change_on_the_controller(coordinator_module):
    async def scenario():
        c, controller = _programme_coordinator(coordinator_module)
        await c.async_refresh_schedules()
        _window(controller, 0, "07:00", "09:00")
        await c.async_set_schedule_window(
            "hc1", "mon", 1, "06:00", "22:00", 2, force=True
        )
        return c, controller

    c, controller = asyncio.run(scenario())
    assert controller.writes == [0]
    assert c.schedules["hc1"]["mon"][0]["start"] == "06:00"


class FaultBuffer:
    """A heat pump's fault buffer, read by index; entry 0 is the newest."""

    protocol = "P300"

    def __init__(self):
        self.entries = [bytes([0, 1, 2, 3, 4, 0x31, 0, 0])]
        self.reads = 0

    async def read_rpc(self, address, prefix):
        await asyncio.sleep(0)
        self.reads += 1
        index = prefix[-1]
        return self.entries[index] if index < len(self.entries) else bytes(8)


def test_the_fault_history_is_read_again_only_when_its_newest_entry_changed(
    coordinator_module,
):
    async def scenario():
        controller = FaultBuffer()
        c = _coordinator(coordinator_module, controller)
        c._error_history_dp = {
            "address": 0xA801,
            "fc_read": "Remote_Procedure_Call",
            "entry_bytes": 8,
        }
        c._error_history_loaded = True
        c._error_head = controller.entries[0]
        c._gfa_dp = None
        full_reads = []

        async def full():
            full_reads.append(1)
            c._error_head = controller.entries[0]

        c.async_refresh_error_history = full
        await c._check_fault_histories()  # nothing new
        # The same fault again, a second later: same code, new time.
        controller.entries.insert(0, bytes([0, 2, 2, 3, 4, 0x31, 0, 0]))
        await c._check_fault_histories()
        await c._check_fault_histories()  # nothing new since
        return full_reads, controller.reads

    full_reads, reads = asyncio.run(scenario())
    assert full_reads == [1]
    assert reads == 3  # one telegram per check


def test_a_high_byte_first_setting_is_written_in_that_order(coordinator_module):
    async def scenario():
        controller = FakeController()
        controller.memory[0x2500] = bytes(2)
        c = _coordinator(coordinator_module, controller)
        item = {
            "id": "hbf",
            "name": "hbf",
            "address": 0x2500,
            "bytes": 2,
            "parameter_type": "IntHighByteFirst",
        }
        await c.async_write_item(item, 0x1234)
        return controller.memory[0x2500]

    assert asyncio.run(scenario()) == bytes([0x12, 0x34])


def test_writes_are_counted_per_address_and_noticed(coordinator_module):
    calls = []
    issues = sys.modules["homeassistant.helpers.issue_registry"]
    issues.IssueSeverity = _Constants
    issues.async_create_issue = lambda hass, domain, issue_id, **kw: calls.append(
        ("create", issue_id, kw["translation_placeholders"]["addresses"])
    )
    issues.async_delete_issue = lambda hass, domain, issue_id: calls.append(
        ("delete", issue_id)
    )
    c = _coordinator(coordinator_module, FakeController())
    c.__dict__.update(
        hass=None,
        config_entry=types.SimpleNamespace(entry_id="e1"),
        _writes_day=None,
    )
    c.save_learned = lambda **values: None
    c.datapoint_at = lambda address: None

    for _ in range(coordinator_module.WRITES_PER_ADDRESS_NOTICE):
        c._count_write(0x2000)
    # At the limit itself there is no notice yet.
    assert not [call for call in calls if call[0] == "create"]
    c._count_write(0x2000)
    c._count_write(0x7A07)
    assert c.writes_today == {0x2000: 25, 0x7A07: 1}
    assert c.writes_today_total == 26
    created = [call for call in calls if call[0] == "create"]
    assert created[-1] == ("create", "frequent_writes_e1", "0x2000 (25)")

    # Midnight: the count starts over and the notice goes.
    c._writes_day = "2000-01-01"
    assert c.writes_today_total == 0
    assert calls[-1] == ("delete", "frequent_writes_e1")


# --- Saving the controller's values and setting one back -------------------------------------

ROOM = {
    "id": "room",
    "name": "room",
    "address": 0x2000,
    "bytes": 2,
    "conversion": "Div10",
    "parameter_type": "Int",
    "min": 10,
    "max": 30,
}
HOLIDAY = {
    "id": "holiday",
    "name": "holiday",
    "address": 0x2600,
    "bytes": 2,
    "conversion": "DayToDate",
}


def _with_settings(module):
    controller = FakeController()
    controller.memory[ROOM["address"]] = (215).to_bytes(2, "little")
    controller.memory[HOLIDAY["address"]] = bytes(2)
    controller.memory[REGISTER] = bytes([0b0010_0001])  # mode 2, flag set
    c = _coordinator(module, controller)
    c.profile.numbers = [ROOM]
    c.profile.dates = [HOLIDAY]
    c.async_request_refresh = lambda: asyncio.sleep(0)
    return controller, c


def test_everything_writable_is_read_in_the_form_it_is_set_in(coordinator_module):
    async def scenario():
        _, c = _with_settings(coordinator_module)
        return await c.async_read_settings()

    values, refused = asyncio.run(scenario())

    # A number as shown, a select and the switches raw; no date is held, so none is saved.
    assert values == {"room": 21.5, "mode": 2, "flag": 1, "other": 5}
    assert refused == []


def test_a_saved_value_is_written_back_the_way_its_entity_writes_it(coordinator_module):
    async def scenario():
        controller, c = _with_settings(coordinator_module)
        await c.async_write_setting("room", 22.5)
        await c.async_write_setting("mode", 0)
        await c.async_write_setting("holiday", "2026-12-24")
        return controller.memory, await c.async_read_settings()

    memory, (values, _) = asyncio.run(scenario())

    assert memory[ROOM["address"]] == (225).to_bytes(2, "little")
    # The mode's four bits changed, the flag beside them did not.
    assert memory[REGISTER] == bytes([0b0000_0001])
    assert values == {
        "room": 22.5,
        "mode": 0,
        "flag": 1,
        "other": 5,
        "holiday": "2026-12-24",
    }


def test_a_value_the_setting_cannot_take_is_refused_before_any_write(
    coordinator_module,
):
    async def scenario():
        controller, c = _with_settings(coordinator_module)
        before = dict(controller.memory)
        errors = []
        for key, value in (("room", 99), ("mode", 7), ("unknown", 1)):
            try:
                await c.async_write_setting(key, value)
            except (ValueError, KeyError) as err:
                errors.append(type(err).__name__)
        return errors, controller.memory == before

    assert asyncio.run(scenario()) == (["ValueError", "ValueError", "KeyError"], True)


# --- KW: an answer is an answer, silence is the only "no" ------------------------------------


def _kw(module, outside):
    """A KW controller with an outside sensor at 0x0800."""
    controller = FakeController()
    controller.protocol = "KW"
    controller.memory[0x0800] = outside
    c = _coordinator(module, controller)
    c._cycle_answered = 1  # something else answered in this cycle
    return controller, c


def test_minus_a_tenth_is_a_reading_however_long_it_lasts(coordinator_module):
    async def scenario():
        _, c = _kw(coordinator_module, bytes([0xFF, 0xFF]))
        readings = [await c._read_reg(0x0800, 2, fresh=True) for _ in range(60)]
        return readings, c._skipped_this_session

    readings, skipped = asyncio.run(scenario())

    # All bits set is -0.1 degrees, from the first reading on and for as long as it is.
    assert readings == [bytes([0xFF, 0xFF])] * 60
    assert not skipped


def test_an_address_that_stays_silent_is_not_asked_again_this_session(
    coordinator_module,
):
    async def scenario():
        controller, c = _kw(coordinator_module, (2).to_bytes(2, "little"))

        async def silent(address, length, fc=None):
            raise TimeoutError

        controller.read_raw = silent
        for _ in range(coordinator_module.KW_CYCLES_BEFORE_SKIPPING):
            with contextlib.suppress(TimeoutError):
                await c._read_reg(0x0810, 2, fresh=True)
        return c._skipped_this_session

    assert asyncio.run(scenario()) == {0x0810}


# --- Conclusions that stick are drawn from more than one reading ------------------------------


def _retiring(module):
    """A coordinator whose registry knows no entity, with what it retired kept for the test."""
    c = _coordinator(module, FakeController())
    c._retired_item_ids = set()
    c._retired_addresses = set()
    c._persist_retired = lambda: None
    c.hass = None
    module.er = types.SimpleNamespace(
        async_get=lambda hass: types.SimpleNamespace(
            async_get_entity_id=lambda *a: None
        )
    )

    def reading(code):
        module.OptolinkCoordinator._disable_unsupported_entities(c, {"flow": code})

    return c, reading


def test_a_sensor_is_switched_off_only_after_many_readings_say_not_fitted(
    coordinator_module,
):
    c, reading = _retiring(coordinator_module)
    enough = coordinator_module.ABSENT_READINGS_BEFORE_RETIRING

    for _ in range(enough - 1):
        reading(6)
    assert not c._retired_item_ids
    # One healthy reading in between: the plug was out for a moment, the count starts over.
    reading(0)
    for _ in range(enough - 1):
        reading(6)
    assert not c._retired_item_ids
    reading(6)
    assert c._retired_item_ids == {"flow"}


def _rechecking(module, answers):
    """A coordinator that knows register 1 as 0 and reads `answers` for it, in turn."""
    c = _coordinator(module, FakeController())
    c._probe_targets = [{"id": 1}]
    c._probed_values = {1: 0}
    c._equipment_checked = False
    replies = iter(answers)
    done = {"saved": None, "reloads": 0}

    async def probe(targets, values, fresh=False):
        values.update({t["id"]: next(replies) for t in targets})

    async def save(**values):
        done["saved"] = values

    c._probe_equipment = probe
    c.async_save_learned_now = save
    c.config_entry = types.SimpleNamespace(entry_id="e1")
    c.hass = types.SimpleNamespace(
        config_entries=types.SimpleNamespace(
            async_schedule_reload=lambda entry_id: done.__setitem__(
                "reloads", done["reloads"] + 1
            )
        )
    )
    asyncio.run(c._async_recheck_equipment())
    return done


def test_equipment_fitted_later_is_noticed_and_rebuilds_the_entity_set(
    coordinator_module,
):
    done = _rechecking(coordinator_module, [1, 1])

    assert done == {"saved": {"condition_cache": {"1": 1}}, "reloads": 1}


def test_one_odd_reading_of_an_equipment_register_changes_nothing(coordinator_module):
    assert _rechecking(coordinator_module, [1, 0]) == {"saved": None, "reloads": 0}
    assert _rechecking(coordinator_module, [0]) == {"saved": None, "reloads": 0}
