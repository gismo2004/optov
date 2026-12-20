"""DataUpdateCoordinator for OptoV integration."""

import asyncio
import logging
import re
import time
from collections import deque
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import catalog_db, optolink
from .const import (
    CONF_ENABLE_CODING2,
    CONF_ENABLE_COMMISSIONING,
    CONF_ENABLE_DIAGNOSTICS,
    CONF_ENABLE_EXPERT,
    CONF_HOST,
    CONF_INSTANCE,
    CONF_LANGUAGE,
    CONF_PROXY_NAME,
    CONF_SYNC_CLOCK,
    DEFAULT_ENABLE_CODING2,
    DEFAULT_ENABLE_COMMISSIONING,
    DEFAULT_ENABLE_DIAGNOSTICS,
    DEFAULT_ENABLE_EXPERT,
    DEFAULT_LANGUAGE,
    DEFAULT_SYNC_CLOCK,
    DOMAIN,
    MANUAL_OPTION,
    option,
)
from .conversions import (
    DAY_INDEX,
    DAYS,
    decode_datetime_bcd,
    decode_day_schedule,
    encode_datetime_bcd,
    encode_day_schedule,
    parse_level,
)
from .custom_entities import (
    SECTIONS,
    onoff_unique_id,
    settings_items,
)
from .decode import (
    byte_order,
    decode_date,
    decode_int,
    decode_value,
    encode_date,
    extract_bitfield,
    insert_bitfield,
    is_signed,
    scale,
    unscale,
)
from .errors import decode_boiler_error_history, decode_wp_error_history
from .optolink import OptolinkClient
from .profiles import DeviceProfile, datapoints, parse_address, stable_object_id

_LOGGER = logging.getLogger(__name__)


# Poll cycles between two looks at the newest fault entry: about a minute at the usual 15 s.
_FAULT_CHECK_EVERY = 4


class ControllerUnreachable(Exception):
    """A read skipped because earlier in the same cycle nothing answered at all."""


class ScheduleChanged(Exception):
    """A programme differs on the controller from the copy an edit was made against."""

    def __init__(self, key: str, days: list[str]) -> None:
        self.key = key
        self.days = days
        super().__init__(f"{key} was changed on the controller: {', '.join(days)}")


# Conversions that cannot be expressed as a bare div_ratio and must go through decode.py's
# catalog-driven logic -- anything here either produces a non-numeric result or applies a
# rule a divisor cannot express.
EXOTIC_CONVERSIONS = {
    "sec2minute",
    "sec2hour",
    "sec2day",
    "sec2week",
    "daytodate",
    "hexbyte2asciibyte",
    "hexbyte2utf16byte",
    "hexbyte2decimalbyte",
    "datetimebcd",
    "datetime_bcd",
    "datebcd",
    "time53",
    "ipaddress",
    "rotatebytes",
    "convert4bytestofloat",
    "multoffset",
    "mult2",
    "mult5",
    "mult10",
    "mult100",
}

# Catalog Priority at or below this is read at the faster of the two reading intervals --
# see OptolinkCoordinator._target_interval().
_URGENT_PRIORITY = 50

# Share of the poll interval the bus may spend reading, and how hard the scheduler chases it.
#
# Nothing here is real-time: if a cycle overruns, the next one simply starts late, so the cost
# of aiming high is a late update rather than a failure. A write is a single telegram (~66 ms)
# and cannot meaningfully overrun a cycle on its own. The headroom that is left exists for the
# bursty work -- a schedule fetch, an error-history sweep, or a resync after a timeout -- which
# can add seconds at a time.
#
# The target is therefore aggressive and the scheduler backs off on evidence rather than on
# assumption: a cycle that comes close to the interval shrinks the next slice sharply, and a
# comfortable one grows it back gradually. That is what makes a high target safe.
_BUS_BUDGET = 0.90

# How often a datapoint wants to be read, as a multiple of the poll interval. The catalog
# supplies the inputs: `Trending` marks the fast-moving process values and `priority` ranks the
# rest. Writable settings are read as often as readings; reading them less often gains nothing
# measurable, since a telegram is ~63 ms and even the full expert set of 428 datapoints is one
# pass in about 27 s.
#
# These are *targets*, not guarantees: the scheduler reads whatever is most overdue relative
# to its target and simply gets further behind when the bus is busy, which is what makes it
# self-levelling instead of starving anything.
_INTERVAL_TRENDING = 1
_INTERVAL_READING_FAST = 2  # catalog priority <= 50
_INTERVAL_READING_SLOW = 3  # lower catalog priority

# The corridor the sweep is allowed to sit in without the budget being touched, and how many
# cycles have to agree before it is.
#
# A single cycle is a noisy measurement: a schedule fetch, an error-history sweep, a resync
# after one timeout, or a write the user just made all land in one cycle and make it look
# overloaded. Reacting to each of those produced a budget that moved almost every cycle and
# never settled, which is worse than a slightly wrong constant one -- the poll set kept
# reshuffling underneath the scheduler.
#
# Two things fix that. The corridor is wide, so ordinary variation changes nothing at all. And
# the decision is made on the *median* of the last few cycles rather than the newest one, so a
# single outlier cannot move it: two of three cycles must agree before the budget shifts.
_OVERRUN_AT = 1.05  # only a sweep that overruns the interval counts as too close
_COMFORTABLE_AT = 0.70  # below this the slice may grow again
_BACKOFF_WINDOW = 3  # cycles the median is taken over
_BACKOFF_DOWN = 0.80
_BACKOFF_UP = 1.10
_BACKOFF_FLOOR = 0.15
_DEFAULT_READ_COST = 0.066

# The controller's clock has no time source of its own and drifts by minutes a month. Every
# weekly programme is read against it, so an hour out means the heating runs an hour late.
# Under a minute is not worth a telegram, and a correction is not repeated within the hour --
# if a write did not take, hammering it will not help.
_CLOCK_TOLERANCE = 60  # seconds of drift tolerated before the clock is set
_CLOCK_RETRY_AFTER = 3600  # seconds before another correction is attempted

# How often a sweep pushes what it has so far to the entities.
_PUBLISH_EVERY = 2.0

# Shortest gap left between the end of one sweep and the start of the next.
_MIN_GAP = 1.0

# What a controller taught us about itself, kept under its stable id rather than in the config
# entry: a re-added entry is a new one while the controller is the same, and writing to the
# entry while polling would wake every listener it has.
STORAGE_VERSION = 1
LEARNED = ("retired_items", "retired_addresses", "condition_cache", "condition_targets")

# How many cycles an address may stay silent, while other datapoints in the same cycle do
# answer, before it stops being asked for. Generous, and never written down: a protocol that
# cannot say no offers no certainty. So the address is only dropped for as long as this session
# lasts, and the next start asks again -- unlike a refusal, which is definitive and is
# remembered. An answer is an answer, whatever its bytes: all bits set is what a controller
# sends for a datapoint it does not use, and equally a reading of -0.1 degrees, and nothing
# tells the two apart. What a unit does not have is the installation rules' to leave out.
KW_CYCLES_BEFORE_SKIPPING = 20
_SAVE_DELAY = 10

# Writes to one address in one day above which a repair notice names it: more than an
# automation that writes every hour. Settings may be kept in memory that wears out with each
# write, and the catalog does not say which.
WRITES_PER_ADDRESS_NOTICE = 24

# Sensor-health code meaning "this sensor is not fitted". The health nibble shares a block with
# the value it describes, so every reading comes with it for free. 0 is healthy and 1..9 are
# various faults, of which only 6 says the hardware is absent rather than broken -- consistent
# across all 69 sensor-status enumerations in the catalog. The distinction matters: an absent
# sensor should disappear, a broken one should stay visible and unavailable so the fault shows.
_SENSOR_NOT_PRESENT = 6
# How many readings in a row have to say "not fitted" before the sensor's entity is switched
# off. Switching it off is for good, and one reading is what a plug pulled for a moment, or a
# sensor being replaced, looks like as well.
ABSENT_READINGS_BEFORE_RETIRING = 20


def tiers_enabled_by(options: dict[str, Any]) -> set[str]:
    """The catalog tiers the options switch on.

    They are *added* to the base set -- the controller's own overview readings plus its
    operation menu -- which is not tier-driven, so leaving every option off gives the everyday
    set, and switching one on brings in that whole branch for as long as it is on.
    """
    tiers: set[str] = set()
    if options.get(CONF_ENABLE_DIAGNOSTICS, DEFAULT_ENABLE_DIAGNOSTICS):
        tiers.update(
            {
                "Trending",
                "Statistic",
                "DiagnosisDiagnosis1",
                "DiagnosisDiagnosis2",
                "DiagnosisDeviceData",
                "Lasterror",
            }
        )
    if options.get(CONF_ENABLE_COMMISSIONING, DEFAULT_ENABLE_COMMISSIONING):
        tiers.update(
            {
                "Installation",
                "ProgrammingWP",
                "ProgrammingPlant",
                "ProgrammingHC",
                "ProgrammingCooling",
            }
        )
    if options.get(CONF_ENABLE_CODING2, DEFAULT_ENABLE_CODING2):
        tiers.update({"Coding2", "DefaultSettings"})
    if options.get(CONF_ENABLE_EXPERT, DEFAULT_ENABLE_EXPERT):
        tiers.update({"Expertlayer", "CodeAccessLevelTD"})
    return tiers


def block_length(item: dict[str, Any]) -> int:
    """How many bytes the controller returns at a datapoint's address: its block, else itself."""
    return item.get("block") or item["bytes"]


def _option(item: dict[str, Any], raw: int) -> str:
    """An enumerated datapoint's name for a raw value; the number itself if the catalog has
    none. Option keys are ints (profiles.DeviceProfile)."""
    return item.get("options", {}).get(raw, str(raw))


class OptolinkCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Class to manage fetching OptoV data dynamically from a DeviceProfile."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: OptolinkClient,
        scan_interval: int,
        config_entry: ConfigEntry,
    ) -> None:
        """Initialize the coordinator."""
        self.client = client
        self.config_entry = config_entry
        self.profile: DeviceProfile | None = None
        # Datapoints the user built a custom entity on. They are read even while their own
        # entity is disabled, since the custom entity shows the same value.
        self.custom_sources: set[str] = set()
        # Readings the user made writable. A write to one publishes the read-back for it,
        # which otherwise only settings get.
        self.custom_writable: set[str] = set()
        # The custom entities per kind (custom_entities.SECTIONS), as the platforms take them.
        self.custom: dict[str, list[dict[str, Any]]] = {s: [] for s in SECTIONS}
        # False while the custom entities file exists but cannot be read; they are then kept.
        self.custom_file_readable = True
        # The controller's catalog row and the probed rule inputs the profile was built from,
        # kept so the entity set for other options can be derived without probing again.
        self._dev: dict[str, Any] | None = None
        self._probed_values: dict[int, int] = {}
        self._probe_targets: list[dict[str, Any]] = []
        self._equipment_checked = False
        # Sensors whose health code said "not fitted", and for how many readings running.
        self._absent_seen: dict[str, int] = {}
        # Not fitted, but switched on by hand and therefore left on; kept so that the question
        # is not asked of the registry again on every cycle.
        self._absent_by_hand: set[str] = set()
        self.device_info: DeviceInfo | None = None
        self._device_fields: dict[str, Any] | None = None
        self.schedules: dict[str, dict[str, list[dict[str, Any]]]] = {}
        # When each programme was last read from the controller (ISO time), shown on its
        # entity. Programmes change almost only through this integration, so they are read
        # once and then only to check them before a write.
        self.schedule_read_at: dict[str, str] = {}
        # Sensor-health status decoded from the same block read as the value it describes
        # (WPR3_SensorStatus_* datapoints). Entities read this via `available`, not a separate
        # entity -- see decode.py for why the status nibble rides along for free.
        self.sensor_status: dict[str, str] = {}
        self.sensor_status_raw: dict[str, int] = {}
        # This controller's catalog. Held here rather than as a module global so two hubs can
        # use two different catalogs; every catalog query is given it explicitly.
        self.db_path: str | None = None
        # See stable_id(). Settled once the node has answered, before any entity is built.
        self._stable_id: str | None = None
        self._language = option(config_entry, CONF_LANGUAGE, DEFAULT_LANGUAGE)

        self.error_history: list[dict[str, Any]] = []
        self.last_error: dict[str, Any] | None = None
        # Catalog entry describing this device's error-history buffer (address, size,
        # block_factor, fc_read) plus its device-specific fault-code texts. Both resolved in
        # async_init_device(); None means this device family has no such buffer in the catalog.
        self._error_history_dp: dict[str, Any] | None = None
        # The controller's own clock, found in the catalog rather than by address, plus how
        # far it was last seen to be out and when it was last corrected. See clock_datapoint().
        self.clock_drift: int | None = None
        # Minus infinity, not zero: `time.monotonic()` counts from system boot, so zero would
        # suppress the first correction for an hour on a machine that has just started -- which
        # is exactly when a controller that lost power most needs its clock back.
        self._clock_corrected_at: float = float("-inf")
        self.clock_corrected: str | None = None
        # Whether the controller's own changeover settings agree with the local time zone.
        self.dst_status: str | None = None
        self._dst_warned: str | None = None
        self._dst_expected: list[dict[str, int]] | None = None
        self._dst_expected_for: tuple[int, str] | None = None
        self._error_codes: dict[str, str] = {}
        # The newest entry of each fault buffer as last read in full, raw. Entries carry the
        # time they were logged, so a new fault -- even a repeat of the last one -- changes
        # these bytes, and so does clearing the list. Checking them costs one telegram; the
        # whole buffer is read only when they differ.
        self._error_head: bytes | None = None
        self._gfa_head: bytes | None = None
        self._fault_check_ticks = 0
        # Whether the error history has been read successfully at least once. An empty
        # history is a valid answer -- a controller that never had a fault -- so emptiness
        # cannot stand in for "not fetched yet".
        self._error_history_loaded = False
        # The burner automat's separate fault buffer, on boilers that have one. Its texts
        # depend on which automat is fitted, so the chip code is read once before the records.
        self.gfa_error_history: list[dict[str, Any]] = []
        self._gfa_dp: dict[str, Any] | None = None
        self._gfa_chip: str | None = None
        self._fa_codes: dict[str, str] = {}
        self._gfa_loaded = False
        # The latest run of each periodic background job, so a run that is still going is not
        # joined by another. See _start_job().
        self._jobs: dict[str, asyncio.Task] = {}
        # Whether a poll cycle is running; why it found neither node nor controller answering,
        # if it did; and how many of its telegrams were answered at all, a refusal included.
        # See _read_reg() and the end of _async_update_data().
        self._polling = False
        self._cycle_unreachable: str | None = None
        self._cycle_answered = 0
        # The running poll's results so far, which it publishes when it ends. A write that lands
        # mid-poll puts its read-back here too, or the poll would publish the value it replaced.
        self._cycle_data: dict[str, Any] | None = None
        # One write at a time. A write reads its register, patches its own bits and writes the
        # register back, so two at once on a shared byte would undo each other.
        self._write_lock = asyncio.Lock()
        # Addresses this controller answered ERR_NOT_IMPLEMENTED for. Learned at runtime from
        # the device itself rather than guessed from the catalog, which describes the whole
        # family and so lists datapoints no individual unit implements. See _read_reg().
        self._unsupported_addresses: set[int] = set()
        # Bytes already read this cycle, keyed exactly as _read_reg() asks for them, so that
        # several entities sharing one register cost one telegram between them. Cleared at the
        # end of every cycle.
        self._cycle_blocks: dict[tuple[int, int, str | None, str | None], bytes] = {}
        # Programmes this controller does not have. The catalog lists every programme of the
        # family; the unit says which ones it has, and it is asked once.
        self._unsupported_schedules: set[str] = set()
        # Addresses already acted on by _disable_unsupported_entities(), so the registry is
        # touched once per address rather than on every cycle.
        self._retired_addresses: set[int] = set()
        # Addresses that stayed silent, and for how many cycles, plus the ones that have given
        # up their turn for this session. Only KW fills these: it has no error telegram, so
        # silence is how it says no. Neither is persisted.
        self._nothing_usable: dict[int, int] = {}
        self._skipped_this_session: set[int] = set()
        self._retired_item_ids: set[str] = set()
        self._store: Store[dict[str, Any]] | None = None
        self._learned: dict[str, Any] = {}
        # Writes the controller accepted today, per address, and which day "today" is (local,
        # ISO). Kept in the store so a restart does not reset the count. See _count_write().
        self.writes_today: dict[int, int] = {}
        self._writes_day: str | None = None
        client.on_write = self._count_write
        # The measured cost of one datapoint read, which sizes each cycle's share of the bus.
        self._read_cost: float = _DEFAULT_READ_COST
        self._backoff: float = 1.0
        # Cycle durations as a share of the interval; the budget follows their median.
        self._recent_shares: deque[float] = deque(maxlen=_BACKOFF_WINDOW)
        self._last_read: dict[str, float] = {}
        self._deferred_last: int = -1
        self._last_publish: float = 0.0
        self._force_full_sweep: bool = True
        self.bus_load: float | None = None
        self.poll_duration: float | None = None
        self.active_channels: int = 0
        self.telegrams_failed: int = 0
        self.avg_response_time_ms: float | None = None
        self.telegram_rate: float | None = None
        # Readings delivered per second; datapoints sharing a block come from one read.
        self.datapoint_rate: float | None = None
        self.datapoints_read: int = 0
        self.bytes_transferred: int = 0
        self.active_wire_load: float | None = None
        self.scan_interval_seconds: float = float(scan_interval)
        self._current_telegrams: int = 0
        self._current_bytes: int = 0

        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=scan_interval),
        )
        # The base class starts with None; an empty dict lets every reader skip that case.
        self.data = {}

    async def async_init_device(self) -> None:
        """Detect controller System ID and load matching device profile.

        DeviceIdent starts with four bytes (the block is eight; the rest are protocol and
        developer versions):

            0x00F8 DeviceGroup      0x00F9 Device
            0x00FA HardwareIndex    0x00FB SoftwareIndex

        System ID is DeviceGroup:Device big-endian. The last two are two independent
        single-byte indices, NOT a little-endian 16-bit version -- reading them as one number
        yields a meaningless "software version". The whole block comes back in one telegram.

        A controller that does not answer this read is not identified at all, and the failure is
        left to speak for itself. Standing in a System ID of 0x0000 instead reported a link that
        never came up, or a controller that does not speak P300, as a catalog that lacks an
        entry.
        """
        ident = await self.client.read_raw(
            optolink.IDENT_ADDRESS, optolink.IDENT_LENGTH
        )
        sys_id = int.from_bytes(ident[0:2], "big")
        hw_index, sw_index = ident[2], ident[3]
        sw_version = f"v{sw_index:02X}"
        _LOGGER.info(
            "DeviceIdent 0x%04X, hardware index 0x%02X, software index 0x%02X "
            "(identification extension %02X%02X)",
            sys_id,
            hw_index,
            sw_index,
            hw_index,
            sw_index,
        )

        # Register 0x00F0 (2 bytes little-endian) is only consulted under a narrow guard --
        # Device byte 0xC0..0xCB and software index >= 200 -- so an ordinary controller never
        # pays for the extra telegram. Within that range it is the only thing that separates
        # several controller variants declaring the same IdentificationExtension range.
        f0 = None
        if (sys_id & 0xFF) in range(0xC0, 0xCC) and sw_index >= 200:
            try:
                f0 = int.from_bytes(await self.client.read_raw(0x00F0, 2), "little")
                _LOGGER.info("DeviceIdentF0 = %d", f0)
            except Exception as err:
                _LOGGER.warning("Could not read DeviceIdentF0 at 0x00F0: %s", err)

        if sys_id in optolink.FOREIGN_PROTOCOL_IDS:
            raise optolink.UnsupportedProtocol(sys_id)

        dev = await self.hass.async_add_executor_job(
            catalog_db.get_device_by_system_id,
            sys_id,
            self.db_path,
            hw_index,
            sw_index,
            f0,
        )
        # Both before the profile: the entity set is built from what this controller taught us
        # before, and that is kept under its stable id.
        self._stable_id = self._compute_stable_id()
        await self._async_load_learned()
        self.profile = await self._async_generate_self_configuring_profile(
            dev, sys_id, sw_version
        )

        host = self.config_entry.data.get(CONF_HOST, "")

        # "Controller", like its circuits are "Warmwasser" and its bridge is "Optical
        # interface": every device here is named after what it is. The product name is not
        # lost, it is the model and the title of the entry above these devices, and putting
        # it here instead would prefix all three hundred and sixty-nine entities that hang
        # directly off this device on every dashboard card.
        #
        # The product description is the model, and the code that identifies the variant is
        # the model id, which is what those two fields are for. Neither affects entity ids;
        # those come from the profile's model code. See profiles.stable_object_id.
        self._device_fields = {
            "identifiers": {(DOMAIN, self.stable_id)},
            "translation_key": "controller",
            "manufacturer": "Viessmann",
            "model": self.profile.device_name,
            "model_id": self.profile.model,
            "sw_version": self.profile.sw_version,
            "configuration_url": f"http://{host}" if host else None,
        }
        self.device_info = DeviceInfo(**self._device_fields)

        # One entry per weekly programme, filled by the first read.
        for programme in self.profile.schedules:
            self.schedules[programme] = {}

        # Error-history buffer geometry + fault-code texts, resolved entirely from the catalog
        # (address, size, element count, wire function code and per-device code texts). No
        # System-ID branching: a new device family works as soon as it is in catalog.db.
        device_id = dev["id"]
        try:
            self._error_history_dp = await self.hass.async_add_executor_job(
                catalog_db.get_error_history_datapoint, device_id, self.db_path
            )
            self._error_codes = await self.hass.async_add_executor_job(
                catalog_db.get_error_codes, device_id, self.db_path, self._language
            )
        except Exception as err:
            _LOGGER.warning("Could not resolve error-history catalog entry: %s", err)

        try:
            self._gfa_dp = await self.hass.async_add_executor_job(
                catalog_db.get_gfa_error_history, device_id, self.db_path
            )
        except Exception as err:
            _LOGGER.warning("Could not resolve burner fault history: %s", err)
        # Records the link cannot ask for would fail on every refresh.
        gfa_fcs = (
            {self._gfa_dp["fc_read"], self._gfa_dp["chip_fc_read"]}
            if self._gfa_dp
            else set()
        )
        if not gfa_fcs <= optolink.reachable_function_codes(self.client.protocol):
            self._gfa_dp = None
        if self._gfa_dp:
            _LOGGER.info(
                "Burner fault history: %d records of %d bytes from 0x%04X, chip code at 0x%04X",
                len(self._gfa_dp["addresses"]),
                self._gfa_dp["entry_bytes"],
                self._gfa_dp["addresses"][0],
                self._gfa_dp["chip_address"],
            )

        if self._error_history_dp:
            _LOGGER.info(
                "Error history: %s @0x%04X, %d bytes / %d entries (%d B each), %s, %d known codes",
                self._error_history_dp["name"],
                self._error_history_dp["address"],
                self._error_history_dp["total_bytes"],
                self._error_history_dp["block_factor"],
                self._error_history_dp["entry_bytes"],
                self._error_history_dp["fc_read"],
                len(self._error_codes),
            )

    def object_id(self, circuit: str | None, name: str) -> str:
        """A stable entity id for one of this controller's datapoints. See profiles.py."""
        circuits = self.profile.circuits
        return stable_object_id(
            self.profile.model, circuits.get(circuit) if circuit else None, name
        )

    def _sub_device_fields(self, suffix: str, **extra: Any) -> dict[str, Any]:
        """The fields of a device under the controller: its product, variant and software.

        Kept as a plain dict next to the DeviceInfo built from it: the registry calls in
        __init__ need to read and pass on single fields, and a DeviceInfo is not read by key.
        """
        fields: dict[str, Any] = {
            "identifiers": {(DOMAIN, f"{self.stable_id}_{suffix}")},
            "manufacturer": "Viessmann",
            "model": self.profile.device_name,
            "model_id": self.profile.model,
            "sw_version": self.profile.sw_version,
            **extra,
        }
        parent_dev = dr.async_get(self.hass).async_get_device_by_identifier(
            (DOMAIN, self.stable_id),
            self.config_entry.entry_id,
        )
        if parent_dev:
            fields["via_device_id"] = parent_dev.id
        return fields

    def _sub_device(self, suffix: str, **extra: Any) -> DeviceInfo:
        """A device under the controller, with the controller's product, variant and software."""
        return DeviceInfo(**self._sub_device_fields(suffix, **extra))

    def get_unlisted_device_info(self) -> DeviceInfo | None:
        """The "uncategorized" sub-device: what the controller's menus do not list."""
        return self._sub_device("uncategorized", translation_key="uncategorized")

    def custom_unique_ids(self) -> set[str]:
        """The unique ids of every custom entity the file currently defines."""
        return {
            e.get("unique_id") or onoff_unique_id(self.stable_id, e["source"])
            for entities in self.custom.values()
            for e in entities
        }

    def get_custom_device_info(self) -> DeviceInfo | None:
        """The sub-device holding the custom entities the user added, next to the circuits."""
        return self._sub_device("custom", translation_key="custom")

    def device_fields(self, circuit: str | None = None) -> dict[str, Any] | None:
        """The fields of the controller's device, or of the sub-device of one of its circuits.

        A circuit's name comes from the catalog's circuit labels, in the catalog language.
        """
        if not circuit:
            return self._device_fields
        host = self.config_entry.data.get(CONF_HOST, "")
        # The circuit alone as the name. The parent's name is prepended by Home Assistant
        # through via_device, and the model is the controller's product and variant.
        return self._sub_device_fields(
            circuit,
            name=self.profile.circuits.get(circuit, circuit),
            configuration_url=f"http://{host}" if host else None,
        )

    def get_device_info(self, circuit: str | None = None) -> DeviceInfo | None:
        """The controller's device, or the sub-device of one of its circuits."""
        if not circuit:
            return self.device_info
        return DeviceInfo(**self.device_fields(circuit))

    def device_identifier(self, circuit: str | None = None) -> tuple[str, str]:
        """The identifier of the controller's device, or of one of its circuits' sub-device."""
        return (DOMAIN, f"{self.stable_id}_{circuit}" if circuit else self.stable_id)

    def gateway_device_fields(self) -> dict[str, Any]:
        """The fields of the Optolink Gateway/Interface device."""
        host = self.config_entry.data.get(CONF_HOST, "")
        esp_info = self.client.esphome_info
        sw_ver = getattr(esp_info, "esphome_version", None)
        board = getattr(esp_info, "model", None)
        model = f"Optolink Bridge ({board})" if board else "Optolink Bridge"
        mac = getattr(esp_info, "mac_address", None)
        connections = {(dr.CONNECTION_NETWORK_MAC, mac)} if mac else None

        # The name is the one this integration invents rather than reads from the catalog, so
        # it comes from translations/<language>.json and follows the Home Assistant language,
        # not the catalog language chosen for datapoint names.
        fields: dict[str, Any] = {
            "identifiers": {(DOMAIN, f"{self.stable_id}_gateway")},
            "translation_key": "gateway",
            "manufacturer": "ESPHome",
            "model": model,
            "sw_version": sw_ver,
            "configuration_url": f"http://{host}" if host else None,
        }
        if connections:
            fields["connections"] = connections
        return fields

    def get_gateway_device_info(self) -> DeviceInfo:
        """Return DeviceInfo for the Optolink Gateway/Interface device."""
        return DeviceInfo(**self.gateway_device_fields())

    @property
    def stable_id(self) -> str:
        """The prefix of every entity's unique id, and the reason they survive a reinstall.

        Home Assistant keeps a removed entity as a tombstone for thirty days and restores it --
        its enabled state, area, custom name, hidden flag, labels -- when an entity with the
        same unique id reappears. Matching is on the unique id alone, so anything in it that
        changes between installations throws all of that away. A config entry id would: a new
        entry gets a new one, so removing and re-adding the integration would silently lose
        every manual change.

        What goes in instead is the name of the ESPHome node and of its serial proxy. Both are
        written by hand in the node's own configuration, so they survive the node being replaced
        -- flash the same configuration and the entities come back -- which the hardware's MAC
        address would not. An unnamed proxy falls back to its port index, which is stable unless
        the ports are reordered; naming it removes even that.

        The config entry id remains the last resort, for a node that never answered. Those
        entities behave as they did before: they work, but they do not survive a reinstall.
        """
        return self._stable_id or self.config_entry.entry_id

    def _compute_stable_id(self) -> str:
        """Build the prefix described in stable_id()."""
        node = getattr(self.client.esphome_info, "name", None)
        if not node:
            return self.config_entry.entry_id
        proxy = (self.config_entry.data.get(CONF_PROXY_NAME) or "").strip()
        instance = self.config_entry.data.get(CONF_INSTANCE, 0)
        port = _slug(proxy) if proxy else f"port{instance}"
        return f"{_slug(node)}_{port}"

    async def _async_load_learned(self) -> None:
        """Take in what this controller taught us before: retired datapoints, the probe cache.

        Addresses already known absent are skipped from the very first poll rather than being
        re-discovered each start. An entry that still carries all this from when it lived in
        the config entry hands it over once.
        """
        # One file per controller, named after the identity its entities carry.
        self._store = Store(self.hass, STORAGE_VERSION, f"{DOMAIN}.{self.stable_id}")
        stored = await self._store.async_load()
        self._learned = (
            stored
            if stored is not None
            else {
                key: value
                for key in LEARNED
                if (value := self.config_entry.data.get(key)) is not None
            }
        )
        if stored is None and self._learned:
            # Taken over from the entry: write it out before the entry stops carrying it, or a
            # restart in between would lose it and every unfitted datapoint would come back.
            self.save_learned()
            self.hass.config_entries.async_update_entry(
                self.config_entry,
                data={
                    k: v for k, v in self.config_entry.data.items() if k not in LEARNED
                },
            )
        learned = self._learned
        # Kept by one release only; nothing reads it.
        learned.pop("answered", None)
        self._retired_item_ids = set(learned.get("retired_items") or [])
        self._retired_addresses = {
            int(a) for a in learned.get("retired_addresses") or []
        }
        self._unsupported_addresses |= self._retired_addresses
        counts = learned.get("write_counts") or {}
        if counts.get("day") == dt_util.now().date().isoformat():
            self._writes_day = counts["day"]
            self.writes_today = {
                int(a): int(n) for a, n in (counts.get("addresses") or {}).items()
            }
            self._check_write_rate()

    @callback
    def _roll_write_day(self) -> None:
        """Start a new day's count at local midnight, and drop yesterday's notice with it."""
        today = dt_util.now().date().isoformat()
        if self._writes_day == today:
            return
        self._writes_day = today
        self.writes_today = {}
        ir.async_delete_issue(
            self.hass, DOMAIN, f"frequent_writes_{self.config_entry.entry_id}"
        )

    @callback
    def _count_write(self, address: int) -> None:
        """Count one write the controller accepted.

        The catalog does not say which settings the controller keeps in memory that wears
        out with every write, so every address is treated as if it did: counted, and named
        in a repair notice once it is written more often in a day than an hourly automation
        would. The count is in the store, so the notice also survives a restart.
        """
        self._roll_write_day()
        self.writes_today[address] = self.writes_today.get(address, 0) + 1
        self.save_learned(
            write_counts={
                "day": self._writes_day,
                "addresses": {str(a): n for a, n in self.writes_today.items()},
            }
        )
        self._check_write_rate()
        self.async_update_listeners()

    @callback
    def _check_write_rate(self) -> None:
        """Raise the frequent-writes notice for today's busiest addresses, if any."""
        busy = sorted(
            (
                (address, count)
                for address, count in self.writes_today.items()
                if count > WRITES_PER_ADDRESS_NOTICE
            ),
            key=lambda pair: -pair[1],
        )
        if not busy:
            return
        listed = []
        for address, count in busy:
            item = self.datapoint_at(address)
            label = f"0x{address:04X}" + (f" {item['name']}" if item else "")
            listed.append(f"{label} ({count})")
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"frequent_writes_{self.config_entry.entry_id}",
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="frequent_writes",
            translation_placeholders={
                "addresses": ", ".join(listed),
                "limit": str(WRITES_PER_ADDRESS_NOTICE),
            },
        )

    @property
    def writes_today_total(self) -> int:
        """All writes accepted today, after starting a new day if midnight has passed."""
        self._roll_write_day()
        return sum(self.writes_today.values())

    @callback
    def save_learned(self, **values: Any) -> None:
        """Record what was learned, here or by another module (see orphaned_statistics).

        Written out shortly after, off the poll path.
        """
        self._learned.update(values)
        if self._store is not None:
            self._store.async_delay_save(lambda: self._learned, _SAVE_DELAY)

    async def async_save_learned_now(self, **values: Any) -> None:
        """Record and write out at once.

        For a fact a person just decided in a dialog: they may reload the entry seconds later,
        and a reload reads the file while the delayed write is still pending, so the decision
        would be lost and the question asked again.
        """
        self._learned.update(values)
        await self.async_flush_learned()

    async def async_flush_learned(self) -> None:
        """Write out whatever is still waiting; called when the entry unloads.

        A tier change reloads the entry at once, and anything learned in the ten seconds before
        it would otherwise be found out again after the reload.
        """
        if self._store is not None:
            await self._store.async_save(self._learned)

    @property
    def learned(self) -> dict[str, Any]:
        """What this controller taught us, as it sits in its store. For diagnostics."""
        return self._learned

    @property
    def retired_items(self) -> set[str]:
        """Datapoints this unit does not have, kept disabled instead of enabled again."""
        return self._retired_item_ids

    async def _probe_equipment(
        self,
        targets: list[dict[str, Any]],
        probed_values: dict[int, int],
        fresh: bool = False,
    ) -> None:
        """Read the equipment registers, which say what hardware is actually fitted.

        One telegram per register. Reading several of them in one wider telegram was tried and
        withdrawn: the controller accepts such a read and answers with bytes that are not what
        those addresses return individually, so cutting the answer up by address silently
        produces wrong values. The whole result is kept with the learned state, so a start
        does not wait for it again; _async_recheck_equipment() asks again while running. A
        register this link has no telegram for is left unread, as a refused one would be,
        without asking.
        """
        reachable = optolink.reachable_function_codes(self.client.protocol)
        for dp in targets:
            fc_read = dp.get("fc_read") or "Virtual_READ"
            if fc_read not in reachable or (
                fc_read == "Remote_Procedure_Call" and not dp.get("prefix_read")
            ):
                continue
            try:
                address = parse_address(dp["address"])
                block = dp.get("block_length") or dp.get("byte_length") or 1
                raw = await self._read_reg(
                    address,
                    block,
                    dp.get("fc_read"),
                    fresh=fresh,
                    prefix=dp.get("prefix_read"),
                )
            except Exception as err:
                _LOGGER.debug(
                    "Equipment probe failed for %s (%s): %s",
                    dp.get("name"),
                    dp.get("address"),
                    err,
                )
                continue
            byte_position = dp.get("byte_position") or 0
            byte_len = dp.get("byte_length") or 1
            bit_length = dp.get("bit_length") or 0
            field = raw if bit_length else raw[byte_position : byte_position + byte_len]
            try:
                probed_values[dp["id"]] = int(
                    decode_value(
                        field,
                        None,
                        parameter_type=dp.get("parameter_type"),
                        bit_start=dp.get("bit_start") or 0,
                        bit_length=bit_length,
                    )
                )
            except Exception as err:
                _LOGGER.debug("Could not decode %s: %s", dp.get("name"), err)

    async def _async_recheck_equipment(self) -> None:
        """Ask the equipment registers again, and rebuild the entity set if they changed.

        Once after every start, at the end of its first cycle: the start itself uses what was
        kept from the first setup, so it does not wait for the controller, and hardware fitted
        since -- a second heating circuit, a solar module -- would otherwise stay hidden for
        as long as the installation lives. Only registers that have answered before are asked
        on a link that cannot refuse, where every other one costs a timeout. A changed value
        has to be read twice before it counts: rebuilding the entity set reloads the entry,
        and one odd reading is not worth that.
        """
        if self._equipment_checked:
            return
        self._equipment_checked = True
        if await self._async_recheck_not_fitted():
            return
        known = self._probed_values
        targets = [
            t
            for t in self._probe_targets
            if self.client.protocol != optolink.PROTO_KW or int(t["id"]) in known
        ]
        first: dict[int, int] = {}
        await self._probe_equipment(targets, first, fresh=True)
        differing = [
            t
            for t in targets
            if first.get(t["id"], known.get(t["id"])) != known.get(t["id"])
        ]
        if not differing:
            _LOGGER.debug(
                "Equipment asked again after the start: %d registers, nothing changed",
                len(first),
            )
            return
        second: dict[int, int] = {}
        await self._probe_equipment(differing, second, fresh=True)
        changed = {k: v for k, v in second.items() if first.get(k) == v}
        if not changed:
            return
        _LOGGER.info(
            "The controller's equipment changed (%d registers); rebuilding the entity set",
            len(changed),
        )
        await self.async_save_learned_now(
            condition_cache={str(k): v for k, v in {**known, **changed}.items()}
        )
        self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)

    async def _async_recheck_not_fitted(self) -> bool:
        """Ask the sensors retired as not fitted once more; True if any is there now.

        Once after every start, like the equipment registers and for the same reason: a
        retired entity is disabled and therefore no longer read, so nothing would ever notice
        a sensor fitted since, or one that only read as missing while the controller was set
        to its delivered state. Only sensors that would be switched on are asked, each read
        twice before it counts, because bringing one back reloads the entry.
        """
        back: list[str] = []
        for item in self.profile.sensors:
            if (
                item["id"] not in self._retired_item_ids
                or not item.get("status_bit_length")
                or not item.get("enabled_by_default")
                or item["address"] in self._retired_addresses
            ):
                continue
            try:
                codes = [
                    decode_value(
                        await self._read_reg(
                            item["address"],
                            block_length(item),
                            item.get("fc_read"),
                            fresh=True,
                        ),
                        bit_start=item.get("status_bit_start", 0),
                        bit_length=item["status_bit_length"],
                    )
                    for _ in range(2)
                ]
            except Exception as err:  # noqa: BLE001 - an unreadable sensor stays retired
                _LOGGER.debug("Could not ask %s again: %s", item["name"], err)
                continue
            if _SENSOR_NOT_PRESENT not in codes:
                back.append(item["id"])
        if not back:
            return False
        _LOGGER.info(
            "%d sensors the controller had reported as not fitted are there now; "
            "rebuilding the entity set",
            len(back),
        )
        self._retired_item_ids -= set(back)
        await self.async_save_learned_now(retired_items=sorted(self._retired_item_ids))
        self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)
        return True

    async def _async_generate_self_configuring_profile(
        self, dev: dict[str, Any], sys_id: int, sw_version: str
    ) -> DeviceProfile:
        """Probe the controller and generate the entity set dynamically from catalog.db.
        No per-device hardcoding: every field comes from the SQLite catalog plus this one-time
        probe.
        """
        probed_values: dict[int, int] = {}
        targets = await self.hass.async_add_executor_job(
            catalog_db.get_probe_targets, dev["id"], self.db_path, self._language
        )
        cached_conditions = self._learned.get("condition_cache")
        cached_targets = self._learned.get("condition_targets")
        target_ids = sorted(int(t["id"]) for t in targets)
        # Reuse the cache only while it was built from the same set of rule inputs. Keying on
        # the *attempted* targets rather than the probed values matters: a register the
        # controller refuses never appears in the cache, so a "does the cache contain every
        # target" test can never be satisfied and the probe would repeat on every start.
        if (
            cached_conditions
            and isinstance(cached_conditions, dict)
            and cached_targets is not None
            and sorted(int(x) for x in cached_targets) == target_ids
        ):
            _LOGGER.info(
                "Self-configuring: using cached condition inputs (%d registers)",
                len(cached_conditions),
            )
            probed_values = {int(k): int(v) for k, v in cached_conditions.items()}
        else:
            if cached_conditions:
                _LOGGER.info(
                    "Self-configuring: the set of rule inputs changed (%d now), re-probing",
                    len(targets),
                )
            _LOGGER.info(
                "Self-configuring: probing %d equipment configuration registers for %s...",
                len(targets),
                dev["model"],
            )
            await self._probe_equipment(targets, probed_values)

            _LOGGER.info(
                "Self-configuring: probed %d/%d equipment configuration registers.",
                len(probed_values),
                len(targets),
            )
            self.save_learned(
                condition_cache={str(k): v for k, v in probed_values.items()},
                condition_targets=target_ids,
            )

        self._dev = dev
        self._probed_values = probed_values
        self._probe_targets = targets
        profile = await self._async_build_profile(
            sys_id, sw_version, self.config_entry.options
        )
        entries = [item for item, _ in datapoints(profile)]
        total = len(entries)
        enabled = sum(1 for e in entries if e.get("enabled_by_default"))
        _LOGGER.info(
            "Self-configuring: generated %d entities (%d enabled by default) for %s (0x%04X)",
            total,
            enabled,
            dev["model"],
            sys_id,
        )
        return profile

    async def _async_build_profile(
        self, sys_id: int, sw_version: str, options: Mapping[str, Any]
    ) -> DeviceProfile:
        """The entity set for these options, from the catalog row and probed rule inputs."""
        generated = await self.hass.async_add_executor_job(
            catalog_db.generate_profile,
            self._dev["id"],
            self.db_path,
            self._language,
            self._probed_values,
            tiers_enabled_by(options),
            optolink.reachable_function_codes(self.client.protocol),
        )
        return DeviceProfile(
            sys_id=sys_id,
            data=generated,
            sw_version=sw_version,
            model_name=self._dev["model"],
        )

    async def async_profile_for_options(
        self, options: dict[str, Any]
    ) -> DeviceProfile | None:
        """The entity set these options would produce, leaving the running profile alone.

        Built from the catalog row and rule inputs the running profile came from, so nothing is
        probed or written. None before the controller has been identified.
        """
        if self.profile is None or self._dev is None:
            return None
        return await self._async_build_profile(
            self.profile.sys_id, self.profile.sw_version, options
        )

    def _should_poll(self, item: dict[str, Any], domain: str) -> bool:
        """Whether this datapoint is read at all.

        The profile carries hundreds of entries that are disabled by default, and polling them
        regardless would turn a 15 s interval into minutes on a 4800-baud link. So a datapoint
        is read only while its entity is enabled, and that is checked against the live entity
        registry rather than the static default: an entity the user switches on later starts
        being read at the next cycle, not at the next restart.
        """
        if item.get("enabled_by_default", True) or item["id"] in self.custom_sources:
            return True
        registry = er.async_get(self.hass)
        unique_id = f"{self.stable_id}_{item['id']}"
        entity_id = registry.async_get_entity_id(domain, DOMAIN, unique_id)
        if entity_id is None:
            return False
        registry_entry = registry.async_get(entity_id)
        return registry_entry is not None and not registry_entry.disabled

    def _target_interval(self, item: dict[str, Any]) -> float:
        """How many poll intervals this datapoint should wait between reads."""
        if (item.get("tier") or "") == "Trending":
            return _INTERVAL_TRENDING
        priority = item.get("priority") or 100
        if priority <= _URGENT_PRIORITY:
            return _INTERVAL_READING_FAST
        return _INTERVAL_READING_SLOW

    def _select_due(self, items: list[tuple[dict[str, Any], str]]) -> set[str]:
        """Decide which datapoints this cycle reads.

        The fast set -- the trending channels, plus anything never read -- goes every cycle.
        The rest is one pool that rotates: each cycle takes the next slice,
        sized so the whole sweep fits the bus budget, and resumes where it left off. A value
        therefore has its own slot in a repeating rotation rather than a fixed bucket, and the
        worst case for noticing a change made at the controller itself is one full turn.

        Sizing from measured bus time rather than a fixed divisor matters because the amount
        enabled varies enormously -- the everyday set is a few dozen datapoints, switching on
        diagnostics and expert tiers makes it several hundred. A fixed divisor either wastes
        the bus in the first case or overruns the interval in the second.
        """
        now = time.monotonic()
        budget_s = self.scan_interval_seconds * _BUS_BUDGET * self._backoff
        capacity = max(1, int(budget_s / self._read_cost))

        scored: list[tuple[float, str]] = []
        for item, _domain in items:
            item_id = item["id"]
            if item_id not in self.data:
                # Never read. Always the most overdue thing there is, so a restart fills in as
                # fast as the bus allows instead of leaving values blank. An address the
                # controller has already refused is skipped: it can never yield a value and
                # would otherwise sit at the top of the list for good.
                if parse_address(item["address"]) not in self._unsupported_addresses:
                    scored.append((float("inf"), item_id))
                continue
            target = self._target_interval(item) * self.scan_interval_seconds
            scored.append(((now - self._last_read.get(item_id, 0.0)) / target, item_id))

        # Most overdue first. Anything not reached this cycle grows more overdue and wins the
        # next one, so nothing starves however tight the budget gets.
        scored.sort(key=lambda entry: -entry[0])
        # A full sweep -- the first cycle after the entry (re)loads, or one requested through
        # refresh_all -- reads everything enabled at once, however long that takes, so no
        # entity waits a turn of the rotation for its first value. The rotation starts after it.
        take = len(scored) if self._force_full_sweep else capacity
        picked: set[str] = {item_id for _, item_id in scored[:take]}
        for item_id in picked:
            self._last_read[item_id] = now

        deferred = len(scored) - len(picked)
        if deferred != self._deferred_last:
            self._deferred_last = deferred
            _LOGGER.debug(
                "Poll schedule: %d of %d datapoints this cycle (capacity %d, budget %.0f%% "
                "of %.0fs); %d deferred to a later cycle",
                len(picked),
                len(scored),
                capacity,
                _BUS_BUDGET * self._backoff * 100,
                self.scan_interval_seconds,
                deferred,
            )
        return picked

    async def async_refresh_all(self) -> None:
        """Read every polled datapoint on the next cycle, ignoring the rotation.

        For use right after changing something at the controller itself: the rotation would
        otherwise take up to a full turn to notice, and there is no change notification in the
        protocol to shortcut that.
        """
        self._force_full_sweep = True
        _LOGGER.info("Full refresh requested; next poll reads every enabled datapoint")
        # The programmes and fault histories too: the programmes are otherwise read only once,
        # the histories only when their newest entry changes.
        self._start_job("programmes", self.async_refresh_schedules)
        if self._error_history_dp:
            self._start_job("faults", self.async_refresh_error_history)
        if self._gfa_dp:
            self._start_job("burner_faults", self.async_refresh_gfa_error_history)
        await self.async_request_refresh()

    def _publish_partial(
        self,
        data: dict[str, Any],
        sensor_status: dict[str, str],
        sensor_status_raw: dict[str, int],
    ) -> None:
        """Push what has been read so far, without waiting for the sweep to finish.

        A DataUpdateCoordinator normally publishes once, when the update coroutine returns, so
        every entity changes at the same instant and nothing changes in between. With a few
        hundred datapoints at ~66 ms each that is a long silence -- and on the first cycle after
        a restart it means no values at all for the length of a full sweep.

        Publishing as results arrive costs nothing on the bus and makes the sweep visible: the
        set fills in progressively rather than appearing in one lump.
        """
        now = time.monotonic()
        if now - self._last_publish < _PUBLISH_EVERY:
            return
        self._last_publish = now
        self.data = {**self.data, **data}
        self.sensor_status = {**self.sensor_status, **sensor_status}
        self.sensor_status_raw = {**self.sensor_status_raw, **sensor_status_raw}
        self.async_update_listeners()

    def _carry_forward(self, data: dict[str, Any], item_id: str) -> None:
        """Reuse the previous reading for a datapoint that is not due this cycle."""
        if item_id in self.data:
            data[item_id] = self.data[item_id]

    async def _read_reg(
        self,
        address: int,
        length: int,
        fc_read: str | None = None,
        fresh: bool = False,
        prefix: str | None = None,
    ) -> bytes:
        """Read raw bytes from Optolink and track telegram and byte counts.

        A remote-procedure reading is called with `prefix`, the catalog's parameter in hex,
        and several of them share one address (one index per entry), so the prefix is part of
        what identifies the read.

        Addresses the controller has declared unimplemented are dropped permanently. The
        catalog describes a whole controller family, so it always lists more datapoints than
        any single unit implements. Such an address answers ERR_NOT_IMPLEMENTED -- the same
        code a nonsense address gets -- so the controller itself is the authority. Without this
        the same handful of absent datapoints is re-asked every cycle forever, each costing a
        full telegram round trip and a failure in the statistics.
        """
        if (
            address in self._unsupported_addresses
            or address in self._skipped_this_session
        ):
            raise optolink.OptolinkDeviceError(
                f"0x{address:04X} is not implemented on this controller",
                address=address,
                code=optolink.ERR_NOT_IMPLEMENTED,
            )

        # Another entity may already have read this exact register in this cycle. Several
        # do -- a value and its sensor-health nibble, or the same reading exposed on two
        # circuits -- and the second one is free.
        #
        # `fresh` is for the write path, where the cache is not merely unhelpful but wrong: the
        # bytes it holds were read before the write, so a read-back served from it always
        # reports the old value and the entity snaps straight back to it.
        key = (address, length, fc_read, prefix)
        if fresh:
            self._cycle_blocks.pop(key, None)
        else:
            cached = self._cycle_blocks.get(key)
            if cached is not None:
                return cached

        if self._polling and self._cycle_unreachable is not None:
            # Earlier in this cycle nothing answered at all. Asking again for each remaining
            # datapoint would cost a full handshake timeout apiece and learn nothing new, so the
            # rest of the cycle is skipped; the next cycle asks again.
            raise ControllerUnreachable(self._cycle_unreachable)

        self._current_telegrams += 1
        self._current_bytes += (
            optolink.PROTO_OVERHEAD.get(self.client.protocol, 18) + length
        )
        try:
            fc = optolink.function_code(fc_read)
            if fc == optolink.FC_RPC:
                raw = await self.client.read_rpc(address, bytes.fromhex(prefix or ""))
            else:
                raw = await self.client.read_raw(address, length, fc)
        except (
            optolink.OptolinkNotConnected,
            optolink.OptolinkControllerSilent,
        ) as err:
            self._cycle_unreachable = str(err)
            raise
        except optolink.OptolinkDeviceError as err:
            # A refusal is still an answer: the controller is there.
            self._cycle_answered += 1
            if err.is_permanent:
                self._unsupported_addresses.add(address)
                _LOGGER.debug(
                    "0x%04X is not implemented on this controller (error 0x%02X); "
                    "dropping it from the poll set (%d dropped so far)",
                    address,
                    err.code,
                    len(self._unsupported_addresses),
                )
            else:
                # ERR_BAD_RANGE and friends mean our request geometry is wrong, which is our
                # bug to fix -- do not hide it by skipping the address.
                _LOGGER.warning(
                    "0x%04X refused with error 0x%02X for a %d-byte read; "
                    "the requested range does not match the controller's layout",
                    address,
                    err.code,
                    length,
                )
            raise
        except TimeoutError:
            # Silence is how a link that cannot refuse says no.
            self._nothing_usable_from(address)
            raise
        self._cycle_answered += 1
        self._nothing_usable.pop(address, None)
        self._cycle_blocks[key] = raw
        return raw

    def _nothing_usable_from(self, address: int) -> None:
        """One more cycle in which this address stayed silent.

        Only counted when something else answered in the same cycle, so a controller nobody can
        reach costs no entity at all. After enough of them the address is no longer asked this
        session, since each try costs a timeout.
        """
        if self.client.protocol != optolink.PROTO_KW or not self._cycle_answered:
            return
        seen = self._nothing_usable.get(address, 0) + 1
        self._nothing_usable[address] = seen
        if seen >= KW_CYCLES_BEFORE_SKIPPING:
            self._skipped_this_session.add(address)
            _LOGGER.debug(
                "0x%04X stayed silent for %d cycles while the bus answered; "
                "not asking again until the next start (%d addresses so far)",
                address,
                seen,
                len(self._skipped_this_session),
            )

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data dynamically for all points defined in the active profile."""
        # A new day starts the write count over even when nothing is written.
        self._roll_write_day()

        start_time = time.monotonic()
        self._polling = True
        self._cycle_unreachable = None
        self._cycle_answered = 0
        self._current_telegrams = 0
        self._current_bytes = 0
        failed = 0

        data: dict[str, Any] = {}
        self._cycle_data = data
        sensor_status: dict[str, str] = {}
        sensor_status_raw: dict[str, int] = {}

        pollable = [
            (item, domain)
            for item, domain in datapoints(self.profile)
            if self._should_poll(item, domain)
        ]
        due = self._select_due(pollable)
        full_sweep, self._force_full_sweep = self._force_full_sweep, False
        self._last_publish = time.monotonic()

        # In platform order. The domains differ only in how the bytes become a value; a
        # sensor's decoder also fills in the health status that rides along in its block.
        decoders = {
            **self._setting_decoders(),
            "sensor": lambda item, raw: self._decode_sensor(
                item, raw, sensor_status, sensor_status_raw
            ),
            "binary_sensor": self._decode_binary,
        }
        for item, domain in pollable:
            decode = decoders[domain]
            if item["id"] not in due:
                self._carry_forward(data, item["id"])
                # Its health code stays with it until the next read, as its value does.
                for kept, previous in (
                    (sensor_status, self.sensor_status),
                    (sensor_status_raw, self.sensor_status_raw),
                ):
                    if item["id"] in previous:
                        kept[item["id"]] = previous[item["id"]]
                continue
            try:
                block = block_length(item)
                raw = await self._read_reg(
                    item["address"],
                    block,
                    item.get("fc_read"),
                    prefix=item.get("prefix_read"),
                )
                data[item["id"]] = decode(item, raw)
            except Exception as err:
                failed += 1
                _LOGGER.debug(
                    "Failed reading %s %s (0x%04X): %s",
                    domain,
                    item["id"],
                    item["address"],
                    err,
                )
                self._carry_forward(data, item["id"])
            self._publish_partial(data, sensor_status, sensor_status_raw)

        # The cached bytes describe this cycle only. Anything reading outside it -- a write
        # and its read-back above all -- must go to the controller, not to a snapshot that is
        # already seconds old.
        self._cycle_blocks = {}
        self._polling = False
        self._cycle_data = None

        duration = time.monotonic() - start_time
        self.poll_duration = round(duration, 2)
        # Duty is the share of the *period* spent talking to the controller, so it must be
        # measured against the configured interval rather than `update_interval`: the latter is
        # shortened by however long the sweep took in order to hold the period steady, so
        # using it as the denominator divides by the idle gap and pins the figure at 100%.
        period = self.scan_interval_seconds
        self.bus_load = (
            round(min(100.0, (duration / period) * 100.0), 1) if period > 0 else 0.0
        )
        self.active_channels = self._current_telegrams
        self.telegrams_failed = failed
        self.bytes_transferred = self._current_bytes
        self.datapoints_read = len(due)
        self.datapoint_rate = round(len(due) / duration, 1) if duration > 0 else 0.0
        if duration > 0 and self._current_telegrams > 0:
            self.avg_response_time_ms = round(
                (duration / self._current_telegrams) * 1000.0, 1
            )
            self.telegram_rate = round(self._current_telegrams / duration, 1)
            # Physical baudrate 4800 (10 bits/char -> 480 B/s maximum wire rate)
            bytes_per_sec = self._current_bytes / duration
            self.active_wire_load = round(
                min(100.0, (bytes_per_sec / 480.0) * 100.0), 1
            )
        else:
            self.avg_response_time_ms = 0.0
            self.telegram_rate = 0.0
            self.active_wire_load = 0.0

        if self._cycle_unreachable is not None and not self._cycle_answered:
            # Nothing in this cycle was answered: the controller is off or restarting, or the
            # node is away. Failing the update marks every entity unavailable rather than
            # presenting the last readings as current, and leaves out the background jobs
            # below. What this cycle picked goes back to the front of the rotation, so it is
            # read first once the controller answers again, and a full sweep stays pending.
            for item_id in due:
                self._last_read.pop(item_id, None)
            self._force_full_sweep = self._force_full_sweep or full_sweep
            raise UpdateFailed(
                f"The controller does not answer: {self._cycle_unreachable}"
            )
        if not data:
            raise UpdateFailed("Failed to communicate with OptoV controller")

        self.sensor_status = sensor_status
        self.sensor_status_raw = sensor_status_raw

        # Weekly programmes, in the background, until each has been read once. After that
        # they are read only to check them before a write (see _set_day_schedule) or when
        # asked to: they change almost only through this integration, and a read costs one
        # telegram per record, up to 56 per programme.
        if self.profile.schedules and self._missing_schedules():
            self._start_job("programmes", self._refresh_missing_schedules)

        # Fault histories: read in full until that has worked once, then only their
        # newest entry every few cycles, and in full again when it changed.
        if self._error_history_dp and not self._error_history_loaded:
            self._start_job("faults", self.async_refresh_error_history)
        if self._gfa_dp and not self._gfa_loaded:
            self._start_job("burner_faults", self.async_refresh_gfa_error_history)
        if self._error_history_dp or self._gfa_dp:
            self._fault_check_ticks += 1
            if self._fault_check_ticks % _FAULT_CHECK_EVERY == 0:
                self._start_job("fault_check", self._check_fault_histories)

        # Learn what a read actually costs on this link, so the next cycle's slice is sized
        # from measurement rather than the compiled-in estimate. Smoothed, because a single
        # cycle that hit a retry would otherwise shrink the slice sharply.
        elapsed = time.monotonic() - start_time
        if self._current_telegrams:
            measured = elapsed / self._current_telegrams
            self._read_cost = (self._read_cost * 3 + measured) / 4

        # Hold the *period* at the configured interval, not the gap between sweeps.
        #
        # A DataUpdateCoordinator schedules the next refresh `update_interval` after the
        # previous one finishes, so the period is duration + interval, not interval. Shrinking
        # the gap by however long the sweep took makes "15 s" mean 15 s between starts, which
        # is what the targets assume.
        gap = max(_MIN_GAP, self.scan_interval_seconds - elapsed)
        wanted = timedelta(seconds=gap)
        if self.update_interval != wanted:
            self.update_interval = wanted

        # Closed-loop correction on the observed cycle duration. This is what catches the
        # things a per-read estimate cannot see: a resync after a timeout, a schedule fetch or
        # an error-history sweep running alongside, or simply a slower controller.
        # A full sweep lasts as long as everything enabled takes, not what the budget chose, so
        # it says nothing about whether the budget fits and is left out.
        share = elapsed / max(1.0, self.scan_interval_seconds)
        if not full_sweep:
            self._recent_shares.append(share)
        previous = self._backoff
        if not full_sweep and len(self._recent_shares) == _BACKOFF_WINDOW:
            # The median, so one unusual cycle -- a schedule fetch, a fault-history sweep, a
            # resync -- cannot move the budget on its own.
            typical = sorted(self._recent_shares)[_BACKOFF_WINDOW // 2]
            if typical > _OVERRUN_AT:
                self._backoff = max(_BACKOFF_FLOOR, self._backoff * _BACKOFF_DOWN)
            elif typical < _COMFORTABLE_AT:
                self._backoff = min(1.0, self._backoff * _BACKOFF_UP)
            if abs(self._backoff - previous) > 0.01:
                _LOGGER.debug(
                    "Poll budget %.0f%% of interval (last %d cycles used %s, median %.0f%%)",
                    _BUS_BUDGET * self._backoff * 100,
                    _BACKOFF_WINDOW,
                    ", ".join(f"{x * 100:.0f}%" for x in self._recent_shares),
                    typical * 100,
                )

        # Keep the controller's clock right. The sweep has just read it, so noticing the
        # drift is free; only the correction itself costs a telegram, and only when it is
        # both wrong enough and not been tried in the last hour.
        clock = self.clock_datapoint()
        if clock is not None:
            self.clock_drift = self._clock_drift(data.get(clock["id"]))
            if (
                self.config_entry.options.get(CONF_SYNC_CLOCK, DEFAULT_SYNC_CLOCK)
                and self.clock_drift is not None
                and abs(self.clock_drift) >= _CLOCK_TOLERANCE
                and time.monotonic() - self._clock_corrected_at >= _CLOCK_RETRY_AFTER
            ):
                self._start_job("clock", self.async_sync_clock)

        self._check_dst_rule(data)

        # Retire entities the controller says it does not have.
        self._disable_unsupported_entities(sensor_status_raw)
        await self._async_recheck_equipment()

        return data

    def _decode_sensor(
        self,
        s: dict[str, Any],
        raw: bytes,
        sensor_status: dict[str, str],
        sensor_status_raw: dict[str, int],
    ) -> Any:
        """A sensor's value from the bytes read for it, filling in its health status on the way."""
        block = block_length(s)
        conv = (s.get("conversion") or "").strip().lower()
        # Sec2Hour/DayToDate/hex-string conversions need decode.py's real logic even when
        # the field isn't block-sliced (most are plain same-size counters) -- a bare
        # div_ratio can't express them: Sec2Hour would silently report seconds
        # labelled as hours otherwise.
        if (
            s.get("bit_length")
            or block != s["bytes"]
            or conv in EXOTIC_CONVERSIONS
            or s["bytes"] > 4
        ):
            # Block-addressed datapoint: the whole telegram the controller expects at this
            # address was read; decode.py cuts the field out of it.
            value = self.decode_datapoint(s, raw)
            # WPR3_SensorStatus_* rides along in the same block as the value (one read,
            # not a second one) -- exposed via the entity's `available` flag/attributes
            # in sensor.py, not as a separate diagnostic entity.
            if s.get("status_bit_length"):
                raw_status = decode_value(
                    raw,
                    bit_start=s.get("status_bit_start", 0),
                    bit_length=s["status_bit_length"],
                )
                sensor_status[s["id"]] = decode_value(
                    raw,
                    bit_start=s.get("status_bit_start", 0),
                    bit_length=s["status_bit_length"],
                    enum=s.get("status_options"),
                )
                sensor_status_raw[s["id"]] = raw_status
            return value
        if "options" in s:
            return _option(s, int.from_bytes(raw, "little", signed=False))
        # Signed only when the declared parameter type is: a one-byte state code
        # of 200 is 200, and a 32-bit counter never wraps negative.
        int_val = decode_int(raw, s.get("parameter_type"))
        div = s.get("div_ratio") or 1.0
        return round(int_val / div, 3)

    def _decode_binary(self, bs: dict[str, Any], raw: bytes) -> bool:
        """A binary sensor is on when its field holds anything but zero."""
        return int.from_bytes(self._slice_field(bs, raw), "little") > 0

    def _start_job(
        self, name: str, job: Callable[[], Coroutine[Any, Any, Any]]
    ) -> None:
        """Run a periodic background job, unless its previous run has not finished yet.

        The poll cycle asks for these every cycle while their data is still missing, and a run
        that meets timeouts easily outlasts a cycle. Starting another regardless would let runs
        pile up, each one queueing for the link ahead of the next poll. The job is called only
        when it is really started, so no coroutine is created just to be thrown away.
        """
        running = self._jobs.get(name)
        if running is not None and not running.done():
            _LOGGER.debug(
                "Background job %s is still running; not starting another", name
            )
            return
        self._jobs[name] = self.config_entry.async_create_background_task(
            self.hass, job(), f"optov_{name}"
        )

    def clock_datapoint(self) -> dict[str, Any] | None:
        """The controller's clock, identified by what it is rather than where it lives.

        The catalog marks it with the BCD timestamp conversion and a write function code, and
        there is exactly one such datapoint per controller. Matching on that rather than on an
        address keeps this working across the families, whose clocks sit at different
        registers.
        """
        for item in self.profile.sensors:
            conversion = (item.get("conversion") or "").strip().lower()
            if conversion in ("datetimebcd", "datetime_bcd") and item.get("fc_write"):
                return item
        return None

    def _clock_drift(self, reading: Any) -> int | None:
        """Seconds the controller is ahead of Home Assistant, from an already-polled value."""
        if not reading:
            return None
        try:
            controller = datetime.strptime(str(reading), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
        return round((controller - datetime.now()).total_seconds())

    async def async_sync_clock(self, force: bool = False) -> int | None:
        """Set the controller's clock from this machine's, and report the drift corrected.

        The controller has no time source of its own and drifts by minutes a month, which
        matters because every weekly programme is read against it: an hour out means the
        heating comes on an hour late. Nothing else here writes without being asked, so the
        correction is deliberately quiet about small errors -- under a minute is not worth a
        write -- and never repeats within the hour unless asked to.
        """
        item = self.clock_datapoint()
        if item is None:
            _LOGGER.debug("This controller has no clock datapoint in the catalog")
            return None

        block = block_length(item)
        raw = await self._read_reg(
            item["address"], block, item.get("fc_read"), fresh=True
        )
        drift = self._clock_drift(decode_datetime_bcd(raw))
        self.clock_drift = drift
        if drift is None:
            _LOGGER.warning(
                "Could not read the controller clock at 0x%04X", item["address"]
            )
            return None
        if not force:
            if abs(drift) < _CLOCK_TOLERANCE:
                return drift
            if time.monotonic() - self._clock_corrected_at < _CLOCK_RETRY_AFTER:
                return drift

        now = datetime.now()
        if now.year < 2024:
            # Home Assistant's own clock is not trustworthy yet -- a container that starts
            # before the host has a time source reports the epoch. Writing that would replace
            # a slightly wrong controller clock with a badly wrong one.
            _LOGGER.warning(
                "Not setting the controller clock: this machine reports %s, which cannot be "
                "right",
                now.strftime("%Y-%m-%d %H:%M:%S"),
            )
            return drift
        payload = encode_datetime_bcd(now)
        _LOGGER.info(
            "Controller clock is %+d s out; setting it to %s",
            drift,
            now.strftime("%Y-%m-%d %H:%M:%S"),
        )
        await self.client.write_raw(
            item["address"],
            payload,
            optolink.function_code(item.get("fc_write"), optolink.FC_VIRTUAL_WRITE),
        )
        self._clock_corrected_at = time.monotonic()
        self.clock_corrected = now.strftime("%Y-%m-%d %H:%M:%S")
        readback = await self._read_reg(
            item["address"], block, item.get("fc_read"), fresh=True
        )
        self.clock_drift = self._clock_drift(decode_datetime_bcd(readback))
        self._last_read.pop(item["id"], None)
        return drift

    def _expected_dst_rule(self) -> list[dict[str, int]] | None:
        """When the local time zone actually changes over, as month/week/weekday.

        Taken from the zone's own transitions for the current year rather than from a rule
        written down here, so it is right wherever the installation is. The week is reported
        as 5 when the changeover falls on the last such weekday of the month, which is how the
        controller expresses "last": its own setting stays at 5 across years in which the last
        Sunday is the fourth one, and no other reading of the field survives that.
        """
        zone = dt_util.get_default_time_zone()
        year = datetime.now().year
        # Walking a year in hourly steps is thousands of conversions, and the answer only
        # changes when the year or the zone does.
        if self._dst_expected_for == (year, str(zone)):
            return self._dst_expected
        changeovers: list[dict[str, int]] = []
        moment = datetime(year, 1, 1, tzinfo=UTC)
        previous = moment.astimezone(zone).utcoffset()
        for hour in range(1, 366 * 24):
            local = (moment + timedelta(hours=hour)).astimezone(zone)
            if local.utcoffset() == previous:
                continue
            previous = local.utcoffset()
            is_last = (local + timedelta(days=7)).month != local.month
            changeovers.append(
                {
                    "month": local.month,
                    "week": 5 if is_last else (local.day - 1) // 7 + 1,
                    "weekday": local.isoweekday(),
                }
            )
        self._dst_expected = changeovers if len(changeovers) == 2 else None
        self._dst_expected_for = (year, str(zone))
        return self._dst_expected

    def _check_dst_rule(self, data: dict[str, Any]) -> None:
        """Compare the controller's changeover settings with the local time zone's.

        Reported, never written. Which field is the month, the week and the weekday is read
        off the catalog's value ranges rather than stated by it, and the meaning of the week
        field is inferred; that is sound enough to tell somebody their controller disagrees
        with their time zone, and not sound enough to silently change their heating's settings
        on the strength of it. It matters little either way now -- the clock is corrected every
        cycle, so a wrong rule costs one poll interval twice a year -- but a wrong rule is
        still worth saying out loud.
        """
        rule = self.profile.clock_dst or {}
        changeovers = rule.get("changeovers")
        if not changeovers:
            self.dst_status = None
            return

        by_address: dict[str, Any] = {}
        for platform in ("numbers", "selects", "switches", "sensors"):
            for item in getattr(self.profile, platform, []):
                by_address.setdefault(f"0x{item['address']:04X}", item)

        def reading(address: str) -> int | None:
            item = by_address.get(address)
            if item is None:
                return None
            value = data.get(item["id"])
            try:
                return int(float(value))
            except (TypeError, ValueError):
                return None

        configured = [
            {role: reading(address) for role, address in changeover.items()}
            for changeover in changeovers
        ]
        if any(v is None for c in configured for v in c.values()):
            return  # not read yet this cycle; say nothing rather than something wrong

        expected = self._expected_dst_rule()
        if expected is None:
            self.dst_status = "no changeover in this time zone"
            return

        def render(rules: list[dict[str, int]]) -> str:
            return ", ".join(
                f"{r['month']}/{'last' if r['week'] == 5 else r['week']}/{r['weekday']}"
                for r in rules
            )

        zone = str(dt_util.get_default_time_zone())
        if configured == expected:
            self.dst_status = f"matches {zone} ({render(expected)})"
            if self._dst_warned is not None:
                self._dst_warned = None
                self._dst_issue("", "", zone)
            return
        self.dst_status = (
            f"controller {render(configured)} but {zone} changes at {render(expected)}"
        )
        if self.dst_status != self._dst_warned:
            self._dst_warned = self.dst_status
            _LOGGER.warning(
                "The controller's daylight-saving changeover does not match this time zone: "
                "%s. Its clock is corrected every cycle regardless, so the effect is limited "
                "to one poll interval twice a year.",
                self.dst_status,
            )
            self._dst_issue(render(configured), render(expected), zone)

    @callback
    def _dst_issue(self, configured: str, expected: str, zone: str) -> None:
        """Raise, or withdraw, the repair about the controller's changeover settings.

        A real misconfiguration that a log line does not carry, and one nobody can act on in a
        hurry, so it belongs where Home Assistant keeps such things rather than in a
        notification somebody dismisses. It goes as soon as the settings agree again.
        """
        issue_id = f"dst_{self.config_entry.entry_id}"
        if not configured:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="dst_mismatch",
            translation_placeholders={
                "configured": configured,
                "expected": expected,
                "zone": zone,
            },
        )

    def _persist_retired(self) -> None:
        """Remember retired entities across restarts.

        Without this the reconciliation in async_setup_entry would see an entity that is still
        `enabled_by_default` but disabled in the registry, re-enable it on every start, and the
        first poll would retire it again -- churning the registry on each restart and briefly
        showing entities for hardware that is not there.
        """
        self.save_learned(
            retired_items=sorted(self._retired_item_ids),
            retired_addresses=sorted(self._retired_addresses),
        )

    def _disable_unsupported_entities(self, sensor_status_raw: dict[str, int]) -> None:
        """Disable entities for hardware this controller does not have.

        Two independent signals, both the controller's own answer rather than a guess:

        * the address is refused outright with a permanent error, and
        * the address reads fine but its sensor-health nibble reports the sensor as not fitted.

        In the second case the value is readable, it is just meaningless, and the health nibble
        is what says so. A sensor reporting a *fault* is deliberately left alone -- that is
        something worth seeing.

        The catalog describes a controller family, so it always offers more datapoints than a
        given unit implements. Display-condition rules remove most of the difference, but they
        cannot cover everything -- some rules reference registers this controller does not
        have, and some absent hardware is simply not described by a rule at all.

        The controller itself settles it: the address is refused with a permanent error, which
        _read_reg() records. Those entities can never produce a value, so leaving them enabled
        only yields a permanently unavailable entity.
        """
        # Entities whose health nibble has said the sensor is absent for long enough. One that
        # reads as fitted is no longer retired, whoever switched it back on.
        returned = set()
        for item_id, code in sensor_status_raw.items():
            if code == _SENSOR_NOT_PRESENT:
                self._absent_seen[item_id] = self._absent_seen.get(item_id, 0) + 1
            else:
                self._absent_seen.pop(item_id, None)
                self._absent_by_hand.discard(item_id)
                if item_id in self._retired_item_ids:
                    returned.add(item_id)
        if returned:
            self._retired_item_ids -= returned
            self._persist_retired()
        absent_ids = {
            item_id
            for item_id, seen in self._absent_seen.items()
            if seen >= ABSENT_READINGS_BEFORE_RETIRING
            and item_id not in self._retired_item_ids
            and item_id not in self._absent_by_hand
        }
        pending = self._unsupported_addresses - self._retired_addresses
        if not pending and not absent_ids:
            return

        by_address: dict[int, list[tuple[str, str]]] = {}
        for item, domain in datapoints(self.profile):
            by_address.setdefault(item["address"], []).append((domain, item["id"]))

        registry = er.async_get(self.hass)

        def _disable(domain: str, item_id: str) -> bool:
            entity_id = registry.async_get_entity_id(
                domain, DOMAIN, f"{self.stable_id}_{item_id}"
            )
            if not entity_id:
                return False
            entry = registry.async_get(entity_id)
            if entry is None or entry.disabled:
                return False
            registry.async_update_entity(
                entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION
            )
            return True

        by_id = {item["id"]: domain for item, domain in datapoints(self.profile)}

        unimplemented = 0
        for address in pending:
            for domain, item_id in by_address.get(address, []):
                unimplemented += _disable(domain, item_id)
                # Record the item as well as the address. The guard in async_setup_entry that
                # stops a retired entity being re-enabled on the next start works on item ids;
                # with only the address it would come back on every restart and sit in the poll
                # set for good, since a datapoint that never yields a value counts as "never
                # read" and is treated as always due.
                self._retired_item_ids.add(item_id)
            self._retired_addresses.add(address)

        def _by_hand(domain: str, item_id: str) -> bool:
            entity_id = registry.async_get_entity_id(
                domain, DOMAIN, f"{self.stable_id}_{item_id}"
            )
            entry = registry.async_get(entity_id) if entity_id else None
            return bool(entry and entry.options.get(DOMAIN, {}).get(MANUAL_OPTION))

        not_fitted = 0
        for item_id in absent_ids:
            domain = by_id.get(item_id)
            if domain and _by_hand(domain, item_id):
                # Switched on by hand: it stays on and shows as unavailable while the sensor
                # is missing, which is what its owner asked to see.
                self._absent_by_hand.add(item_id)
                continue
            if domain:
                not_fitted += _disable(domain, item_id)
            self._retired_item_ids.add(item_id)

        if unimplemented or not_fitted:
            self._persist_retired()
        if unimplemented:
            _LOGGER.info(
                "Disabled %d entities for %d addresses this controller does not implement",
                unimplemented,
                len(pending),
            )
        if not_fitted:
            _LOGGER.info(
                "Disabled %d entities whose sensor the controller reports as not fitted",
                not_fitted,
            )

    async def async_read_custom_datapoint(self, address: int, length: int = 2) -> bytes:
        """Perform an ad-hoc read of any address without polling."""
        return await self.client.read_raw(address, length)

    async def async_read_settings(self) -> tuple[dict[str, Any], list[str]]:
        """Read everything writable now: value by datapoint id, and what the controller refused.

        A number comes as it is shown, a select or a switch as its raw value, a date as an ISO
        date; a date the controller holds none for is left out. Enabled or not makes no
        difference: a setting whose entity is switched off is still a setting. One the
        controller does not have costs no telegram, as in a poll.
        """
        values: dict[str, Any] = {}
        refused: list[str] = []
        # Settings that share a block (the bits of one byte) are one telegram between them.
        blocks: dict[tuple[Any, ...], bytes | None] = {}
        for platform, item in settings_items(self.profile).values():
            key = (item["address"], block_length(item), item.get("fc_read"))
            if key not in blocks:
                try:
                    blocks[key] = await self._read_reg(
                        *key, fresh=True, prefix=item.get("prefix_read")
                    )
                except optolink.OptolinkDeviceError:
                    blocks[key] = None
            raw = blocks[key]
            if raw is None:
                refused.append(item["id"])
                continue
            if platform == "numbers":
                values[item["id"]] = self._decode_number(item, raw)
            elif platform != "dates":
                values[item["id"]] = self._raw_int(item, raw, False)
            elif (day := self._decode_date(item, raw)) is not None:
                values[item["id"]] = day
        return values, refused

    async def async_write_setting(self, key: str, value: Any) -> None:
        """Set one writable datapoint to a value in the form async_read_settings() gives it."""
        platform, item = settings_items(self.profile)[key]
        if platform == "numbers":
            limits = (item.get("min"), item.get("max"))
            if any(limit is None for limit in limits) or not (
                limits[0] <= float(value) <= limits[1]
            ):
                raise ValueError(f"{value} is outside {limits[0]} to {limits[1]}")
            raw: int | bytes = unscale(
                float(value),
                item.get("conversion"),
                item.get("conversion_factor"),
                item.get("conversion_offset"),
            )
        elif platform == "dates":
            raw = encode_date(
                date.fromisoformat(str(value)), item.get("conversion"), item["bytes"]
            )
        else:
            raw = int(value)
            if platform == "selects" and raw not in item.get("options", {}):
                raise ValueError(f"{raw} is not one of this setting's values")
        await self.async_write_item(item, raw)

    def datapoint_at(self, address: int) -> dict[str, Any] | None:
        """This controller's datapoint at an address, whichever platform it became."""
        return next(
            (
                item
                for item, _ in datapoints(self.profile)
                if parse_address(item["address"]) == address
            ),
            None,
        )

    def decode_datapoint(self, item: dict[str, Any], raw: bytes) -> Any:
        """What a block means for one datapoint, decoded as a poll cycle decodes it."""
        field = raw if item.get("bit_length") else self._slice_field(item, raw)
        return decode_value(
            field,
            item.get("conversion"),
            parameter_type=item.get("parameter_type", "SInt"),
            bit_start=item.get("bit_start", 0),
            bit_length=item.get("bit_length", 0),
            enum=item.get("options"),
            factor=item.get("conversion_factor"),
            offset=item.get("conversion_offset"),
        )

    def _slice_field(self, item: dict[str, Any], raw: bytes) -> bytes:
        """Cut the field out of the block the controller returned."""
        block = block_length(item)
        pos = item.get("byte_position", 0)
        return raw[pos : pos + item["bytes"]] if block != item["bytes"] else raw

    def _setting_decoders(self) -> dict[str, Callable[[dict[str, Any], bytes], Any]]:
        """How the bytes of each writable domain become its value."""
        return {
            "number": self._decode_number,
            "select": self._decode_select,
            "switch": lambda item, raw: self._raw_int(item, raw, False),
            "date": self._decode_date,
        }

    def _raw_int(self, item: dict[str, Any], raw: bytes, signed: bool) -> int:
        """The datapoint's own integer, whether it is whole bytes or bits of a shared one."""
        bit_length = item.get("bit_length") or 0
        if bit_length:
            return extract_bitfield(raw, item.get("bit_start", 0), bit_length)
        return int.from_bytes(self._slice_field(item, raw), "little", signed=signed)

    def _decode_number(self, item: dict[str, Any], raw: bytes) -> float:
        """A setting's value, read with the same signedness async_write_item encodes it with.

        The declared parameter type decides, so a one-byte setting ranging up to 255 reads back
        as the number that was written; its conversion then gives the unit it is set in.
        """
        bit_length = item.get("bit_length") or 0
        if bit_length:
            value = extract_bitfield(raw, item.get("bit_start", 0), bit_length)
        else:
            value = decode_int(self._slice_field(item, raw), item.get("parameter_type"))
        # A float, as a number entity's state has always been ("15.0", not "15").
        return float(
            scale(
                value,
                item.get("conversion"),
                item.get("conversion_factor"),
                item.get("conversion_offset"),
            )
        )

    def _decode_date(self, item: dict[str, Any], raw: bytes) -> str | None:
        """A date setting as an ISO date, or None while the controller holds none."""
        value = decode_date(self._slice_field(item, raw), item.get("conversion"))
        return value.isoformat() if value else None

    def _decode_select(self, item: dict[str, Any], raw: bytes) -> str:
        return _option(item, self._raw_int(item, raw, False))

    async def async_write_custom_datapoint(self, address: int, data: bytes) -> bool:
        """Perform an ad-hoc write of any address."""
        async with self._write_lock:
            await self.client.write_raw(address, data)
        await self.async_request_refresh()
        return True

    async def async_run_command(self, command_id: str) -> None:
        """Send one of the controller's one-shot commands, exactly as the catalog states it.

        Only what the profile lists can be sent: the bytes are the catalog's and never the
        caller's, because on some controllers a restart and a reset to the delivered state
        are one address and differ in a single byte.
        """
        command = next(
            (c for c in self.profile.commands if c["id"] == command_id), None
        )
        if command is None:
            raise ValueError(f"{command_id!r} is not a command of this controller")
        async with self._write_lock:
            await self.client.write_raw(
                command["address"],
                bytes.fromhex(command["data"]),
                optolink.function_code(command["fc_write"]),
            )
        await self.async_request_refresh()

    async def async_write_item(self, item: dict[str, Any], value: int | bytes) -> bool:
        """Write one catalog datapoint, patching it into its block when it is not alone there.

        A datapoint is often a slice of a larger register rather than the whole thing -- a
        4-bit operating mode sharing a byte with the party and eco flags, or a two-byte value
        at an offset inside a ten-byte block. Writing the bare value to the block's address
        would put it at the wrong offset and overwrite whatever else lives there, so the block
        is read first, the field replaced, and the whole block written back.

        A rejected write is reported by the controller as an error telegram, the same mechanism
        that rejects a bad read, and surfaces as OptolinkDeviceError.

        `value` is the raw integer, or for a value that is not an integer -- a date -- the
        field's bytes exactly as they are to be stored.
        """
        async with self._write_lock:
            return await self._write_item(item, value)

    async def _write_item(self, item: dict[str, Any], value: int | bytes) -> bool:
        """async_write_item() under the write lock."""
        # A write must see the controller's current bytes, never this cycle's snapshot.
        self._cycle_blocks = {}

        address = item["address"]
        width = item["bytes"]
        block = item.get("block") or width
        bit_length = item.get("bit_length") or 0
        signed = is_signed(item.get("parameter_type"))
        # The same order the value is read in: most significant byte first for the
        # *HighByteFirst types, least significant first for everything else.
        order = byte_order(item.get("parameter_type"))
        if isinstance(value, bytes):
            if bit_length or len(value) != width:
                raise ValueError(
                    f"{len(value)} bytes do not fit the {width}-byte field at 0x{address:04X}"
                )
            field = value
        else:
            field = None

        if bit_length or block != width:
            current = await self._read_reg(
                address, block, item.get("fc_read"), fresh=True
            )
            if bit_length:
                payload = insert_bitfield(
                    current, item.get("bit_start", 0), bit_length, value
                )
            else:
                position = item.get("byte_position", 0)
                buffer = bytearray(current)
                buffer[position : position + width] = (
                    field
                    if field is not None
                    else value.to_bytes(width, order, signed=signed)
                )
                payload = bytes(buffer)
        else:
            payload = (
                field
                if field is not None
                else value.to_bytes(width, order, signed=signed)
            )

        # "undefined" is the catalog's way of saying it never recorded one, not a code.
        fc_write = item.get("fc_write")
        if not fc_write or fc_write == "undefined":
            fc_write = "Virtual_WRITE"
        _LOGGER.info(
            "Writing %s (0x%04X): value=%s block=%s -> %s via %s",
            item.get("name", item["id"]),
            address,
            value.hex(" ") if isinstance(value, bytes) else value,
            current.hex(" ") if (bit_length or block != width) else "-",
            payload.hex(" "),
            fc_write,
        )
        await self.client.write_raw(
            address,
            payload,
            optolink.function_code(fc_write, optolink.FC_VIRTUAL_WRITE),
        )
        # The controller applies a write immediately, but the entity keeps showing whatever the
        # last poll read until the scheduler gets round to this address again -- up to a couple
        # of cycles, because a datapoint polled recently is the least overdue thing there is.
        # In the meantime the frontend snaps the control back to the stale value, which looks
        # exactly like a write that never happened. Reading the
        # block straight back and publishing it closes that gap, refreshes every other control
        # sharing the register (operating mode, party and eco live in one byte), and is the only
        # way to notice a write the controller acknowledged but did not apply.
        try:
            readback = await self._read_reg(
                address, block, item.get("fc_read"), fresh=True
            )
        except Exception as err:
            _LOGGER.warning("Read-back of 0x%04X after write failed: %s", address, err)
        else:
            if readback != payload:
                _LOGGER.warning(
                    "Write to %s (0x%04X) was accepted but not applied: sent %s, controller "
                    "reports %s",
                    item.get("name", item["id"]),
                    address,
                    payload.hex(" "),
                    readback.hex(" "),
                )
            self._publish_block(
                address,
                block,
                item.get("fc_read"),
                readback,
                item if item["id"] in self.custom_writable else None,
            )
        # Leave the datapoint overdue as well, so the next regular cycle confirms the value
        # from a fresh read rather than trusting the one taken right after the write.
        self._last_read.pop(item["id"], None)
        return True

    def _publish_block(
        self,
        address: int,
        block: int,
        fc_read: str | None,
        raw: bytes,
        reading: dict[str, Any] | None = None,
    ) -> None:
        """Decode one freshly read block into every control that lives in it and notify.

        `reading` is the written datapoint when it is a reading the user made writable: not a
        control as the catalog has it, and decoded as the reading it is.
        """

        def _same_block(item: dict[str, Any]) -> bool:
            return (
                parse_address(item["address"]) == address
                and block_length(item) == block
                and item.get("fc_read") == fc_read
            )

        decoders = self._setting_decoders()
        updated = {
            item["id"]: decoders[domain](item, raw)
            for item, domain in datapoints(self.profile)
            if domain in decoders and _same_block(item)
        }
        if reading is not None:
            updated[reading["id"]] = (
                self._decode_sensor(reading, raw, {}, {})
                if "options" in reading
                else self._decode_binary(reading, raw)
            )
        if not updated:
            return
        if self._cycle_data is not None:
            self._cycle_data.update(updated)
        self.data = {**self.data, **updated}
        self.async_update_listeners()

    def resolve_schedule(self, ref: str | None) -> str | None:
        """Map a programme reference from a service call onto the profile's own key.

        Accepts the key itself in any case, the programme's catalog name, or -- for calls
        written against earlier versions -- a circuit code, which resolves to that circuit's
        first programme.
        """
        if not ref:
            return None
        wanted = str(ref).strip().lower()
        for key, cfg in self.profile.schedules.items():
            if key.lower() == wanted or str(cfg.get("name") or "").lower() == wanted:
                return key
        in_circuit = sorted(
            (parse_address(cfg["address"]), key)
            for key, cfg in self.profile.schedules.items()
            if str(cfg.get("circuit") or "").lower() == wanted
        )
        return in_circuit[0][1] if in_circuit else None

    @staticmethod
    def _schedule_step_bytes(cfg: dict[str, Any]) -> int:
        """How the programme's address advances per record, from its catalog type."""
        block_length, block_factor = cfg.get("block_length"), cfg.get("block_factor")
        record_size = (
            block_length // block_factor if block_length and block_factor else 1
        )
        return optolink.address_step_bytes(cfg.get("mapping_type"), record_size)

    async def async_refresh_schedules(self, schedule: str | None = None) -> None:
        """Fetch one programme, or all of them, from the controller.

        Each programme is read under the write lock. The read takes several telegrams and
        stores what it got at the end, so an edit landing in between would be overwritten
        with the older copy -- and the next window edit starts from that copy.
        """
        if not self.profile.schedules:
            return

        resolved = self.resolve_schedule(schedule)
        await self._read_schedules(
            [resolved] if resolved else list(self.profile.schedules)
        )

    def _missing_schedules(self) -> list[str]:
        """Programmes this controller has that have not been read yet."""
        return [
            key
            for key in self.profile.schedules
            if key not in self._unsupported_schedules and not self.schedules.get(key)
        ]

    async def _refresh_missing_schedules(self) -> None:
        await self._read_schedules(self._missing_schedules())

    async def _read_schedules(self, keys: list[str]) -> None:
        for key in keys:
            async with self._write_lock:
                await self._read_schedule(key)
        self.async_update_listeners()

    def _schedule_geometry(self, key: str) -> dict[str, Any]:
        """The arguments every programme read and write of `key` shares."""
        cfg = self.profile.schedules[key]
        return {
            "day_bytes": cfg["day_bytes"],
            "block_length": cfg.get("block_length"),
            "block_factor": cfg.get("block_factor"),
            "step_bytes": self._schedule_step_bytes(cfg),
        }

    def _store_schedule(self, key: str, programme: dict[str, Any]) -> None:
        """Keep what the controller holds. A new dict, so the entity sees a change."""
        self.schedules[key] = dict(programme)
        self.schedule_read_at[key] = dt_util.now().isoformat(timespec="seconds")

    async def _fetch_schedule(self, key: str) -> dict[str, Any]:
        """Read one whole programme from the controller and return it. Raises on failure."""
        cfg = self.profile.schedules[key]
        return await self.client.read_circuit_schedule(
            parse_address(cfg["address"]),
            fmt=cfg["format"],
            default_level=cfg.get("default_level", 0),
            fc=optolink.function_code(cfg.get("fc_read")),
            **self._schedule_geometry(key),
        )

    async def _read_schedule(self, key: str) -> None:
        """Read one programme into self.schedules. The caller holds the write lock."""
        if key in self._unsupported_schedules:
            return
        base_addr = parse_address(self.profile.schedules[key]["address"])
        try:
            self._store_schedule(key, await self._fetch_schedule(key))
            _LOGGER.debug("Refreshed programme %s (0x%04X)", key, base_addr)
        except optolink.OptolinkDeviceError as err:
            # Records are read one per telegram, so a bad range here is a single record the
            # controller refuses: the programme is not on this unit. Retrying it every poll
            # would only fill the log.
            if err.is_permanent or err.code == optolink.ERR_BAD_RANGE:
                self._unsupported_schedules.add(key)
                _LOGGER.info(
                    "Programme %s (0x%04X) is not available on this controller",
                    key,
                    base_addr,
                )
                return
            _LOGGER.warning("Could not refresh programme %s: %s", key, err)
        except Exception as err:
            _LOGGER.warning("Could not refresh programme %s: %s", key, err)

    async def _check_fault_histories(self) -> None:
        """Read each fault buffer's newest entry and the whole buffer only if it changed."""
        dp = self._error_history_dp
        if dp and self._error_history_loaded:
            try:
                if dp["fc_read"] == "Remote_Procedure_Call":
                    head = await self.client.read_rpc(dp["address"], bytes([0]))
                else:
                    head = await self.client.read_raw(
                        dp["address"], dp["entry_bytes"], optolink.FC_VIRTUAL_READ
                    )
            except Exception as err:
                _LOGGER.debug("Fault history check failed: %s", err)
            else:
                if head != self._error_head:
                    _LOGGER.debug("Newest fault entry changed; reading the history")
                    await self.async_refresh_error_history()
                else:
                    _LOGGER.debug("Fault history unchanged (%s)", head.hex(" "))
        gfa = self._gfa_dp
        if gfa and self._gfa_loaded:
            try:
                head = await self.client.read_raw(
                    gfa["addresses"][0],
                    gfa["entry_bytes"],
                    optolink.function_code(gfa["fc_read"]),
                )
            except Exception as err:
                _LOGGER.debug("Burner fault history check failed: %s", err)
            else:
                if head != self._gfa_head:
                    _LOGGER.debug(
                        "Newest burner fault entry changed; reading the history"
                    )
                    await self.async_refresh_gfa_error_history()

    async def async_refresh_gfa_error_history(self) -> None:
        """Fetch and decode the burner automat's fault records.

        The records share the boiler buffer's layout (fault code, then a BCD timestamp), but
        the texts are the automat's, keyed by its chip code, so that one byte is read first
        and the texts loaded for it once. The records are separate datapoints and are read one
        by one at the addresses the catalog gives; nothing assumes they sit back to back.
        """
        dp = self._gfa_dp
        if not dp:
            return
        try:
            if self._gfa_chip is None:
                raw = await self.client.read_raw(
                    dp["chip_address"],
                    dp["chip_bytes"],
                    optolink.function_code(dp["chip_fc_read"]),
                )
                self._gfa_chip = raw.hex().upper()
                self._fa_codes = await self.hass.async_add_executor_job(
                    catalog_db.get_fa_error_codes,
                    self._gfa_chip,
                    self.db_path,
                    self._language,
                )
                _LOGGER.info(
                    "Burner automat chip %s: %d fault texts",
                    self._gfa_chip,
                    len(self._fa_codes),
                )
            fc = optolink.function_code(dp["fc_read"])
            records = [
                await self.client.read_raw(address, dp["entry_bytes"], fc)
                for address in dp["addresses"]
            ]
            entries = decode_boiler_error_history(
                b"".join(records),
                entry_bytes=dp["entry_bytes"],
                error_codes=self._fa_codes,
            )
            self.gfa_error_history = entries
            self._gfa_head = records[0] if records else None
            self._gfa_loaded = True
            _LOGGER.debug("Refreshed burner fault history: %d entries", len(entries))
            self.async_update_listeners()
        except Exception as err:
            _LOGGER.warning("Could not refresh the burner fault history: %s", err)

    async def async_refresh_error_history(self) -> None:
        """Fetch and decode the controller's error-history buffer.

        Everything comes from the catalog entry resolved at setup (address, size, element
        count, wire function code) -- no address probing and no System-ID branching. Two
        shapes exist across the device families. `Remote_Procedure_Call` (heat pumps): the
        buffer is an RPC array and must be fetched as indexed sub-reads; read as plain memory
        the controller answers "not implemented". Otherwise (boilers) it is an ordinary block
        datapoint, read on its own record boundaries with the address rule of its catalog
        type, as for the weekly programmes.
        """
        dp = self._error_history_dp
        if not dp:
            return

        try:
            rpc = dp["fc_read"] == "Remote_Procedure_Call"
            if rpc:
                raw = await self.client.read_rpc_block(
                    dp["address"], dp["total_bytes"], dp["block_factor"]
                )
            else:
                raw = await self.client.read_block(
                    dp["address"],
                    dp["total_bytes"],
                    dp["block_factor"],
                    optolink.address_step_bytes(
                        dp.get("mapping_type"), dp["entry_bytes"]
                    ),
                )
            if not raw:
                _LOGGER.warning(
                    "Error history read at 0x%04X returned no data", dp["address"]
                )
                return

            # Both layouts put the fault code at entry byte 5 and terminate on 0x00; the WP
            # family stores a little-endian epoch at bytes 1..4 while the boiler stores BCD.
            decode = decode_wp_error_history if rpc else decode_boiler_error_history
            entries = decode(
                raw, entry_bytes=dp["entry_bytes"], error_codes=self._error_codes
            )

            self.error_history = entries
            self.last_error = entries[0] if entries else None
            self._error_head = raw[: dp["entry_bytes"]]
            self._error_history_loaded = True
            _LOGGER.debug(
                "Refreshed error history from %s (0x%04X): %d entries",
                dp["name"],
                dp["address"],
                len(entries),
            )
            self.async_update_listeners()
        except Exception as err:
            _LOGGER.warning(
                "Could not refresh error history at 0x%04X: %s", dp["address"], err
            )

    @staticmethod
    def _day_index(day: Any) -> int:
        idx = day if isinstance(day, int) else DAY_INDEX.get(str(day).lower().strip())
        if idx is None or not 0 <= idx <= 6:
            raise ValueError(f"Invalid day specifier: {day}")
        return idx

    async def async_set_day_schedule(
        self,
        schedule: str,
        day: Any,
        windows: list[dict[str, Any]],
        force: bool = False,
    ) -> bool:
        """Write one programme's day, or several days at once.

        `day` may be a single day or a list of them. The controller has no notion of grouped
        days -- it stores seven independent days, and any "Mon-Fri" grouping is a display
        convention over days whose contents happen to match -- so applying one day's windows
        to a whole week means writing each day. Days that already hold exactly these windows
        are skipped, which is what makes "apply to the whole week" cheap on a bus this slow.

        The programme is read from the controller first and compared with the copy the edit
        was made against. If someone changed it at the controller in the meantime, the
        controller's version is published and ScheduleChanged raised, unless `force` says to
        write over it. After writing, the written days are read back: the controller rounds
        times to its grid and drops windows it considers invalid, so what it now holds is the
        only trustworthy picture.
        """
        async with self._write_lock:
            return await self._set_day_schedule(schedule, day, windows, force)

    async def _set_day_schedule(
        self,
        schedule: str,
        day: Any,
        windows: list[dict[str, Any]],
        force: bool = False,
    ) -> bool:
        """async_set_day_schedule() under the write lock."""
        key = self.resolve_schedule(schedule)
        if key is None:
            raise ValueError(f"'{schedule}' is not a programme of this controller")
        requested = day if isinstance(day, (list, tuple, set)) else [day]
        day_indexes = sorted({self._day_index(d) for d in requested})
        if not day_indexes:
            raise ValueError("No day given")

        cfg = self.profile.schedules[key]
        limit = cfg.get("windows_per_day", 8)
        if len(windows) > limit:
            raise ValueError(f"{key} allows at most {limit} switching windows per day")

        base_addr = parse_address(cfg["address"])
        fmt = cfg["format"]
        default_level = cfg.get("default_level", 0)
        levels = cfg.get("levels")
        raw = encode_day_schedule(windows, fmt, default_level, levels)
        expected = decode_day_schedule(raw, fmt, default_level)

        # What the edit was made against, then what the controller holds now.
        edited_from = self.schedules.get(key) or {}
        held = await self._fetch_schedule(key)
        changed = [d for d in DAYS if edited_from and held.get(d) != edited_from.get(d)]
        if changed:
            self._store_schedule(key, held)
            self.async_update_listeners()
            if not force:
                raise ScheduleChanged(key, changed)
            _LOGGER.info(
                "Programme %s was changed on the controller (%s); writing over it",
                key,
                ", ".join(changed),
            )

        to_write = [i for i in day_indexes if held.get(DAYS[i]) != expected]
        if not to_write:
            self._store_schedule(key, held)
            self.async_update_listeners()
            _LOGGER.info(
                "Programme %s already holds these windows on every requested day", key
            )
            return True

        fc_write = optolink.function_code(
            cfg.get("fc_write"), optolink.FC_VIRTUAL_WRITE
        )
        for day_idx in to_write:
            _LOGGER.info(
                "Writing programme %s day %s (%s): %s",
                key,
                DAYS[day_idx],
                fmt,
                raw.hex(" "),
            )
            await self.client.write_day_schedule(
                base_addr, day_idx, raw, fc=fc_write, **self._schedule_geometry(key)
            )

        # What the controller now holds on the written days is the only truth. One retry
        # covers a unit that needs a moment to commit; beyond that, say so rather than leaving
        # a card that silently disagrees with the appliance.
        fc_read = optolink.function_code(cfg.get("fc_read"))
        for attempt in range(2):
            written = await self.client.read_schedule_days(
                base_addr,
                to_write,
                fmt=fmt,
                default_level=default_level,
                fc=fc_read,
                **self._schedule_geometry(key),
            )
            self._store_schedule(key, {**held, **written})
            self.async_update_listeners()
            mismatched = [d for d, w in written.items() if w != expected]
            if not mismatched:
                return True
            if attempt == 0:
                await asyncio.sleep(1.0)
        _LOGGER.warning(
            "Programme %s: the controller did not take %s. Wrote %s, it reports %s",
            key,
            ", ".join(mismatched),
            raw.hex(" "),
            self.schedules[key].get(mismatched[0]),
        )
        return True

    async def async_set_schedule_window(
        self,
        schedule: str,
        day: Any,
        window: int,
        start: str,
        end: str,
        mode: Any = None,
        force: bool = False,
    ) -> bool:
        """Update or add one switching window of one day; see async_set_day_schedule()."""
        # The lock covers reading the day as well: it is the other half of the same edit.
        async with self._write_lock:
            return await self._set_schedule_window(
                schedule, day, window, start, end, mode, force
            )

    async def _set_schedule_window(
        self,
        schedule: str,
        day: Any,
        window: int,
        start: str,
        end: str,
        mode: Any,
        force: bool = False,
    ) -> bool:
        """async_set_schedule_window() under the write lock."""
        key = self.resolve_schedule(schedule)
        if key is None:
            raise ValueError(f"'{schedule}' is not a programme of this controller")
        day_idx = self._day_index(day)
        cfg = self.profile.schedules[key]
        levels = cfg.get("levels") or [0, 1]
        default_level = cfg.get("default_level", 0)
        if mode is None or mode == "":
            # A window without a level means "switched on": the programme's usual active
            # level (2 = normal where that exists), else the first level that is not "off".
            active = [lv for lv in levels if lv != default_level]
            mode = 2 if 2 in active else (active[0] if active else default_level)
        level = parse_level(mode, levels, default_level)

        day_name = DAYS[day_idx]
        current = [dict(w) for w in self.schedules.get(key, {}).get(day_name, [])]
        new_window = {"window": window, "start": start, "end": end, "mode": level}
        if 0 <= window - 1 < len(current):
            current[window - 1] = new_window
        else:
            current.append(new_window)
        return await self._set_day_schedule(key, day_idx, current, force)


def _slug(text: str) -> str:
    """Lower-case, safe for an identifier: letters, digits and single underscores."""
    return re.sub(r"_+", "_", re.sub(r"[^a-z0-9]+", "_", text.strip().lower())).strip(
        "_"
    )


@dataclass
class OptolinkRuntime:
    """What a loaded config entry holds. Stored on `entry.runtime_data`."""

    client: OptolinkClient
    coordinator: OptolinkCoordinator
    # The options the entry was set up with, so the update listener can tell an options
    # change (reload) from the entry data this integration writes to itself while running.
    options: dict[str, Any]
    # The catalog file the entry was set up with. Reconfiguring the entry points it at another
    # one, which the update listener reloads for just as it does for an options change.
    catalog: str | None = None


OptolinkConfigEntry = ConfigEntry[OptolinkRuntime]
