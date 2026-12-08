"""All access to the controller catalog.

Read-only SQLite queries against the catalog a config entry was set up with: controller
identification, datapoint definitions, translations, display conditions and the profile the
platforms are built from. Nothing here writes to the catalog, and nothing else in the
integration opens it.
"""

import logging
import operator
import os
import re
import sqlite3
from collections import Counter
from collections.abc import Callable
from contextlib import closing, suppress
from dataclasses import dataclass, field, replace
from typing import Any

try:
    # Real package context (Home Assistant importing custom_components.optov.catalog_db).
    from .conversions import schedule_type
    from .decode import (
        decodes_to_integer,
        decodes_to_number,
        is_date,
        is_encodable,
        is_supported,
        raw_bounds,
        scale,
    )
except ImportError:
    # Standalone context: a script adds the integration directory to sys.path and imports
    # this module directly, with no parent package.
    from conversions import schedule_type
    from decode import (
        decodes_to_integer,
        decodes_to_number,
        is_date,
        is_encodable,
        is_supported,
        raw_bounds,
        scale,
    )

_LOGGER = logging.getLogger(__name__)

# The name a catalog gets when it arrives without one. Any name is allowed: the config entry
# records which file it was set up with, so several catalogs can live side by side.
CATALOG_FILENAME = "catalog.db"

# The catalog structure this code is written against, as one number.
#
# Users build their own catalogs and update the integration separately, so the two drift apart
# in both directions: an old catalog under a new integration, and a new catalog under an old
# one. Both are checked, because both produce nonsense otherwise -- a missing column raises
# somewhere deep in a query, and a changed meaning does not raise at all.
#
# The compiler writes its own number into `catalog_meta`; this is the structure this code is
# written for. Raise it together with the compiler's whenever the catalog gains something this
# code reads, so that a catalog built before that is reported as behind and the user knows a
# rebuild is due.
#
#   1  level-name key stems on datapoint_defs, catalog_meta itself
#   2  fa_error_codes: the fault texts of the burner automats
#   3  display_condition_groups and display_conditions.group_id: rules as group trees, all six
#      comparison operators
#   4  corrected enum keys (older catalogs show the wrong text on a few datapoints), defaults,
#      value types, role names, quick-check and gateway flags, merged-read rule per controller
#   5  command_data: the controller's one-shot commands (reset, restart) and what each sends
CATALOG_SCHEMA_VERSION = 5

# The oldest structure this code still reads. A catalog between the two works, minus what was
# added since, and raises a repair saying so; one below this fails setup, because a query would
# be wrong or would not run. Raise it only when an older catalog would actually be wrong: a
# table or column that is now required, a changed meaning, a different key format.
CATALOG_SCHEMA_MIN = 1


def _ext_label(hw_index: int | None, sw_index: int | None) -> str:
    """The identification extension the way the catalog spells it, or "-" when it is unread."""
    if hw_index is None or sw_index is None:
        return "-"
    return f"{hw_index:02X}{sw_index:02X}"


class UnknownControllerError(ValueError):
    """The controller said who it is and the catalog has no entry that fits.

    Carries the identification extensions the catalog does hold for that System ID, so the
    message can show what the controller would have had to report instead.
    """

    def __init__(
        self,
        sys_id: int,
        hw_index: int | None,
        sw_index: int | None,
        variants: list[str],
    ) -> None:
        self.sys_id = sys_id
        self.hw_index = hw_index
        self.sw_index = sw_index
        self.variants = variants
        super().__init__(
            f"Controller System ID 0x{sys_id:04X} with identification extension "
            f"{_ext_label(hw_index, sw_index)} is not in the catalog"
        )


class CatalogSchemaError(ValueError):
    """A real catalog, but not one this code can read.

    Carries which way round it is, so the message can name the side that needs updating
    instead of saying only that the two disagree.
    """

    def __init__(self, found: int | None) -> None:
        self.found = found
        self.needed = CATALOG_SCHEMA_VERSION
        self.outdated = found is None or found < CATALOG_SCHEMA_MIN
        super().__init__(
            f"catalog schema version {found if found is not None else 'absent'}, "
            f"this integration needs {CATALOG_SCHEMA_MIN} to {CATALOG_SCHEMA_VERSION}"
        )


def schema_readable(version: int | None) -> bool:
    """Whether this code reads a catalog of that structure version at all."""
    return (
        version is not None and CATALOG_SCHEMA_MIN <= version <= CATALOG_SCHEMA_VERSION
    )


def schema_behind(version: int | None) -> bool:
    """Whether a readable catalog was built before the structure this code is written for."""
    return schema_readable(version) and version < CATALOG_SCHEMA_VERSION


# Tab-tree root branch -> entity_category (for organization only).
TIER_CLASSIFICATION: dict[str, str | None] = {
    "Overview": None,
    "PlantOverview": None,
    "Operation": None,
    "Trending": "diagnostic",
    "Statistic": "diagnostic",
    "DiagnosisDiagnosis1": "diagnostic",
    "DiagnosisDiagnosis2": "diagnostic",
    "Lasterror": "diagnostic",
    "Installation": "config",
    # The heat-pump programming pages: installer settings of the unit, the plant, the heating
    # circuits and cooling, each on its own page.
    "ProgrammingWP": "config",
    "ProgrammingPlant": "config",
    "ProgrammingHC": "config",
    "ProgrammingCooling": "config",
    # Versions, serial numbers and the like.
    "DiagnosisDeviceData": "diagnostic",
    "Coding2": "config",
    "CodeAccessLevelTD": "config",
    "Expertlayer": "config",
    "DefaultSettings": "config",
}

# Menu pages of the older families, which name them in their own words where the newer ones
# use the names in TIER_CLASSIFICATION. A page is known by its name without the number that
# orders it in the menu ("50_Codierungen", "05_Alle"): the coding lists, the two diagnosis
# pages, the information page and the operating page.
PAGE_ALIASES = {
    "Alle": "Coding2",
    "Codierungen": "Coding2",
    "Diagnose1": "DiagnosisDiagnosis1",
    "Diagnose_1": "DiagnosisDiagnosis1",
    "Diagnose2": "DiagnosisDiagnosis2",
    "Diagnose_2": "DiagnosisDiagnosis2",
    "Information": "DiagnosisDeviceData",
    "Bedienung": "Operation",
}

# Pages whose datapoints are not offered as entities, by the same kind of name: the tests that
# run a relay or an actuator directly, the function checks, the resets, the burner automat's
# records (read as a fault history) and what the catalog itself marks as not to be shown.
PAGES_LEFT_OUT = {
    "Relaischeck",
    "Relaistest",
    "Aktorentest",
    "Functionscontroll",
    "Funktionskontrolle",
    "Reset",
    "ErrorHistoryGFA",
    "VSKO",
    "InvisibleDataPoints",
}


def _page(name: str | None) -> str:
    """A menu page's name without the number that orders it."""
    return re.sub(r"^\d+_", "", name or "")


# The largest payload one telegram carries; the same figure as optolink.MAX_TELEGRAM_PAYLOAD,
# repeated because the catalog is read without the link.
TELEGRAM_PAYLOAD = 56


# For the two kinds of reading Home Assistant has no device class for, so they are not all
# drawn with the same default eye. Running hours get the duration device class instead.
ICON_TWO_STATE = "mdi:toggle-switch-outline"
ICON_COUNTER = "mdi:counter"

KIND_READONLY = 1
KIND_ACTION = 2
KIND_WRITABLE = 3

_TEMPERATURE = {
    "unit": "°C",
    "device_class": "temperature",
    "state_class": "measurement",
}
_HOURS = {"unit": "h", "device_class": "duration", "state_class": "total_increasing"}
_PRESSURE = {"unit": "bar", "device_class": "pressure"}
_FLOW = {"unit": "m³/h", "device_class": "volume_flow_rate"}

# What Home Assistant needs to know about a unit, by the catalog's key for it (`ecnUnit.<key>`,
# or the bare key on the few datapoints that carry one). The key is the same in every catalog;
# the word a language has for it -- "Stunden", "Hours" -- is not, and is only shown for a unit
# that is not listed here.
UNITS: dict[str, dict[str, str]] = {
    "Grad C": _TEMPERATURE,
    "K": {"unit": "K"},
    "Prozent": {"unit": "%"},
    "Stunden": _HOURS,
    "h": _HOURS,
    "Minuten": {"unit": "min", "device_class": "duration"},
    "Sekunden": {"unit": "s", "device_class": "duration"},
    "Bar": _PRESSURE,
    "Bar (absolut)": _PRESSURE,
    "mBar": {"unit": "mbar", "device_class": "pressure"},
    "kWh": {"unit": "kWh", "device_class": "energy", "state_class": "total_increasing"},
    "Wh": {"unit": "Wh", "device_class": "energy", "state_class": "total_increasing"},
    "MJ": {"unit": "MJ", "device_class": "energy", "state_class": "total_increasing"},
    "kW": {"unit": "kW", "device_class": "power", "state_class": "measurement"},
    "W": {"unit": "W", "device_class": "power", "state_class": "measurement"},
    "V": {"unit": "V", "device_class": "voltage", "state_class": "measurement"},
    "mV": {"unit": "mV", "device_class": "voltage", "state_class": "measurement"},
    "A": {"unit": "A", "device_class": "current", "state_class": "measurement"},
    "Hz": {"unit": "Hz", "device_class": "frequency", "state_class": "measurement"},
    "kg": {"unit": "kg", "device_class": "weight"},
    "m3": {"unit": "m³", "device_class": "volume"},
    "m3 pro h": _FLOW,
    "cbm pro h": _FLOW,
}

_DIV_RATIOS = {"div2": 2.0, "div10": 10.0, "div100": 100.0, "div1000": 1000.0}


# Translation lookups go through `translations_p` directly rather than the `translations` view.
#
# The view exists for compatibility and is a UNION ALL of one branch per language over the whole
# pivoted table; the culture arrives as a bound parameter, so SQLite cannot prune the other
# seventeen branches and every join pays for all of them. Measured on this catalog: joining the
# 1,308 datapoints of one controller costs 130 ms through the view and 10 ms against the table,
# and the label map inside get_condition_aliases -- the same join over every datapoint -- was
# 1.5 s of a 7 s setup.
#
# The language is a column name, which cannot be bound, so it is validated against the table's
# own columns and quoted. Anything unknown falls back to English. The columns are read from the
# catalog being queried each time rather than remembered: entries can use different catalogs and
# switch between them at runtime, and the few reads per setup cost nothing measurable.


def _culture_column(conn: sqlite3.Connection, culture: str | None) -> str:
    """A quoted `translations_p` column for a language, validated against the table itself."""
    columns = set(_languages(conn))
    wanted = (culture or "en").strip().lower()
    if wanted not in columns:
        # English, then German, then whatever the catalog was built with: a catalog built for
        # a single other language has neither.
        wanted = next(
            (c for c in ("en", "de") if c in columns), min(columns, default="en")
        )
    return f'"{wanted}"'


def _text_join(
    conn: sqlite3.Connection, culture: str | None, alias: str, key_expr: str
) -> str:
    """SQL joining one translated string, as `<alias>.value`. See _culture_column."""
    column = _culture_column(conn, culture)
    return (
        f"LEFT JOIN translations_p {alias}_p ON {alias}_p.text_key = {key_expr} "
        f"LEFT JOIN strings {alias} ON {alias}.id = {alias}_p.{column}"
    )


def _languages(conn: sqlite3.Connection) -> list[str]:
    """The catalog's languages: the columns of its translation table."""
    return [
        r[1]
        for r in conn.execute("PRAGMA table_info(translations_p)")
        if r[1] != "text_key"
    ]


def _text(conn: sqlite3.Connection, culture: str | None, key: str | None) -> str | None:
    """One translated string for a text key, English if the language has none."""
    if not key:
        return None
    for lang in dict.fromkeys([culture, "en", "de"]):
        column = _culture_column(conn, lang)
        row = conn.execute(
            f"SELECT s.s AS value FROM translations_p p JOIN strings s ON s.id = p.{column} "
            "WHERE p.text_key = ?",
            (key,),
        ).fetchone()
        if row and row["value"]:
            return row["value"]
    return None


def _friendly_device_name(
    name_key: str | None, translated: str | None, model: str
) -> str:
    """The product name to show for a controller, from its catalog description.

    The catalog describes each controller with a sentence rather than a name -- "Allgemeine
    Produktbeschreibung: Vitocal-G mit Vitotronic 200 (Typ WO1A) (ab 08/2010)" -- so the
    label in front of the colon is dropped, and so is a trailing validity date, which says
    when the variant started shipping and is noise in a device name. What is left is the
    product: "Vitocal-G mit Vitotronic 200 (Typ WO1A)". Other trailing parentheticals name
    real equipment differences between variants and are kept.

    Falls back to the model code when there is no description, or when the description is
    still an unresolved text key.
    """
    text = (translated or name_key or "").strip()
    if not text or text.startswith("@@"):
        return model
    _, separator, remainder = text.partition(":")
    if separator:
        text = remainder
    text = re.sub(r"\s*\((?:ab|from)\s+\d{2}/\d{4}\)\s*$", "", text)
    text = " ".join(text.split())
    return text or model


def list_catalogs(config_dir: str) -> list[dict[str, Any]]:
    """Every catalog in the directory, with enough about each to tell them apart.

    A catalog built for one controller and a catalog built for all of them look identical from
    the outside, so the count and the languages come from inside the file. Unreadable files are
    left out rather than offered. Blocking I/O; call it from an executor.
    """
    found: list[dict[str, Any]] = []
    try:
        names = sorted(n for n in os.listdir(config_dir) if n.endswith(".db"))
    except OSError:
        return found
    for name in names:
        path = os.path.join(config_dir, name)
        try:
            with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
                devices = conn.execute("SELECT count(*) FROM devices").fetchone()[0]
                languages = _languages(conn)
                version = _schema_version(conn)
        except sqlite3.DatabaseError:
            continue
        # An unusable one is still listed, so that it is visible and can be replaced. How a
        # catalog is described to a person is translated text and is composed by the setup
        # flow from these facts.
        found.append(
            {
                "name": name,
                "path": path,
                "devices": devices,
                "languages": languages,
                "schema_version": version,
                "usable": schema_readable(version),
                "behind": schema_behind(version),
            }
        )
    return found


def ensure_catalog(config_dir: str, filename: str | None = None) -> str:
    """The catalog this controller should use, as a path.

    The catalog is not part of the integration: it is built by the user from their own copy of
    the controller software and uploaded when the integration is added (see the README). It
    lives in `<config>/optov/`, outside the integration's own directory, because an update
    replaces that directory wholesale.

    `filename` is what the config entry recorded, so two controllers can use two different
    catalogs -- someone who built one per controller rather than one for all of them. Without
    it, a single catalog in the directory is used, and anything else is an error the caller
    turns into a question. Blocking I/O; call it from an executor.
    """
    if filename:
        path = os.path.join(config_dir, filename)
        if not os.path.exists(path):
            raise FileNotFoundError(f"catalog {filename} is no longer in {config_dir}")
        return path
    catalogs = list_catalogs(config_dir)
    if not catalogs:
        raise FileNotFoundError(f"no catalog in {config_dir}")
    if len(catalogs) > 1:
        raise ValueError(f"{len(catalogs)} catalogs in {config_dir}; none chosen")
    return catalogs[0]["path"]


def install_catalog(source: str, config_dir: str, filename: str | None = None) -> str:
    """Put a catalog the user supplied in place, after checking that it is one.

    `source` is the uploaded file and `filename` the name it arrived with, so several
    catalogs can sit side by side under names their owner recognises. Current builds are plain
    SQLite files; a compressed one from an older build is unpacked here, once, rather than at
    every start.

    It is verified before it replaces anything: the result has to be a SQLite database with
    the tables this integration reads and at least one controller in it. A file that fails is
    rejected here, where the message can say so. Blocking I/O; call it from an executor.
    """
    import shutil
    import tempfile

    os.makedirs(config_dir, exist_ok=True)
    name = _catalog_name(filename or CATALOG_FILENAME)
    target = os.path.join(config_dir, name)
    with tempfile.TemporaryDirectory(dir=config_dir) as staging:
        candidate = os.path.join(staging, name)
        with open(source, "rb") as fh:
            compressed = fh.read(6).startswith(b"\xfd7zXZ")
        if compressed:
            _unpack_to(source, candidate)
        else:
            shutil.copyfile(source, candidate)
        check_catalog(candidate)
        _settle_journal(candidate)
        os.replace(candidate, target)
    _LOGGER.info(
        "Catalog installed: %s (%.1f MB)", target, os.path.getsize(target) / 1024 / 1024
    )
    return target


def remove_catalog(config_dir: str, name: str) -> None:
    """Delete a catalog file, and whatever SQLite may have left beside it. Blocking I/O.

    Only a plain `.db` file name directly inside the catalog directory is accepted, so a name
    arriving from a form cannot point anywhere else. Whether an entry still uses the catalog is
    the caller's to check first.
    """
    if not name or name != os.path.basename(name) or not name.endswith(".db"):
        raise ValueError(f"not a catalog file name: {name!r}")
    path = os.path.join(config_dir, name)
    os.remove(path)
    for suffix in ("-wal", "-shm", "-journal"):
        with suppress(FileNotFoundError):
            os.remove(path + suffix)
    absolute = os.path.abspath(path)
    for key in [k for k in _ALIAS_CACHE if k[0] == absolute]:
        del _ALIAS_CACHE[key]
    _LOGGER.info("Catalog deleted: %s", path)


def _catalog_name(filename: str) -> str:
    """A plain `.db` filename, with any directory part and any `.xz` suffix taken off."""
    name = os.path.basename(filename).strip() or CATALOG_FILENAME
    if name.endswith(".xz"):
        name = name[:-3]
    if not name.endswith(".db"):
        name += ".db"
    return name


def check_catalog(path: str) -> int:
    """Raise unless this is a controller catalog this code can read; else its structure version.

    Blocking I/O; use an executor. Installing checks too, but a catalog can also be copied in
    by hand and an integration update can move the goalposts under one that was fine yesterday,
    so it is checked again every time an entry starts.

    ValueError for something that is not a catalog at all, CatalogSchemaError for one that is
    but was built to a different structure. The caller tells them apart to say something
    useful: the first is the wrong file, the second is the wrong version of the right file.
    """
    required = {
        "devices",
        "datapoint_defs",
        "device_datapoints",
        "translations_p",
        "strings",
    }
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
            present = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            missing = required - present
            if missing:
                raise ValueError(
                    f"not a controller catalog; missing {', '.join(sorted(missing))}"
                )
            if not conn.execute("SELECT 1 FROM devices LIMIT 1").fetchone():
                raise ValueError("the catalog describes no controllers")
            version = _schema_version(conn)
            if not schema_readable(version):
                raise CatalogSchemaError(version)
    except sqlite3.DatabaseError as err:
        raise ValueError(f"not a readable database: {err}") from err
    return version


def _schema_version(conn: sqlite3.Connection) -> int | None:
    """The structure version a catalog claims, or None if it claims none.

    A catalog from before versioning existed has no `catalog_meta` at all; so does one whose
    build was interrupted, since the version is the last thing written. Both are "not this
    version" and neither should be read.
    """
    try:
        row = conn.execute(
            "SELECT value FROM catalog_meta WHERE key = 'schema_version'"
        ).fetchone()
    except sqlite3.DatabaseError:
        return None
    try:
        return int(row[0]) if row else None
    except (TypeError, ValueError):
        return None


def catalog_info(path: str) -> dict[str, Any]:
    """What a catalog says about itself, for showing to a person. Blocking I/O.

    Every `catalog_meta` key, the structure version among them, plus the file name, how many
    controllers it describes and the languages it carries.
    """
    with closing(get_db_connection(path)) as conn:
        meta = dict(conn.execute("SELECT key, value FROM catalog_meta").fetchall())
        controllers = conn.execute("SELECT count(*) FROM devices").fetchone()[0]
        languages = sorted(_languages(conn))
    return {
        "file": os.path.basename(path),
        "meta": meta,
        "controllers": controllers,
        "languages": languages,
    }


def _settle_journal(path: str) -> None:
    """Take a catalog out of write-ahead logging, once, while it is still being installed.

    A catalog is only ever read, but a reader of a write-ahead-logged database still creates a
    `-wal` and a `-shm` beside it. In the configuration directory those are litter, and on a
    read-only mount they would stop the catalog being opened at all. Current builds ship
    without it; an older one is converted here rather than at every start.
    """
    # Autocommit: the pragma is refused inside a transaction, which is what the connection
    # would otherwise open on the first statement.
    try:
        with closing(sqlite3.connect(path, isolation_level=None)) as conn:
            if conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
                conn.execute("PRAGMA journal_mode=DELETE")
    except (
        sqlite3.DatabaseError
    ) as err:  # Nothing fatal: the catalog itself is already sound.
        _LOGGER.debug("Could not switch %s out of write-ahead logging: %s", path, err)


def _unpack_to(archive: str, path: str) -> None:
    import lzma
    import shutil

    with lzma.open(archive, "rb") as src, open(path, "wb") as dst:
        shutil.copyfileobj(src, dst, 1024 * 1024)


def get_db_connection(db_path: str) -> sqlite3.Connection:
    """A read-only connection to one catalog, by path.

    There is no default. No catalog is part of the integration, and which one to open is a
    property of the config entry, so every caller carries the path down from there.
    """
    if not db_path:
        raise ValueError("no catalog path given; it belongs to the config entry")
    conn = sqlite3.connect(f"file:{os.path.abspath(db_path)}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    """Whether the catalog has this table -- older structure versions lack some."""
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ?",
            (name,),
        ).fetchone()
        is not None
    )


def get_available_languages(db_path: str) -> list[str]:
    """The language codes the catalog carries text in."""
    try:
        with closing(get_db_connection(db_path)) as conn:
            return sorted(_languages(conn)) or ["de", "en"]
    except Exception as err:
        _LOGGER.debug("Could not read available languages from db: %s", err)
        return ["de", "en"]


def _select_variant(
    candidates: list[Any],
    hw_index: int | None,
    sw_index: int | None,
    f0: int | None,
    device_low_byte: int,
) -> Any | None:
    """Pick one controller from those sharing a System ID.

    A System ID on its own is not an identity: across the Optolink catalog 253 controllers
    share about 90 System IDs, and one of those covers fifteen variants whose datapoint counts
    run from 561 to 1062. Two further stages break the tie, in this order:

    1. **F0**, but only when `Device` is 0xC0..0xCB *and* SoftwareIndex >= 200. Exact `f0`
       match first, then an `f0..f0_till` range. Within that range it is the only thing that
       separates several controllers declaring the same extension.
    2. **The software index**, against the second byte of IdentificationExtension
       (`<HardwareIndex:X2><SoftwareIndex:X2>`): exact match first, then the range to
       `ident_ext_till`. The hardware byte is not compared. Every family driven here declares
       one hardware index for all its variants, so the byte separates nothing, and a controller
       reporting one the catalog never saw (0x00 where the catalog says 0x01) is still one of
       them; the datapoint set follows the software index, which is what the model suffixes
       name ("Softwarestand 4").
    3. Failing those, the candidate that declares no extension at all, which acts as the
       catch-all.
    """
    if len(candidates) == 1:
        return candidates[0]

    def _bytes(ext: str | None) -> tuple | None:
        if not ext or len(ext) != 4:
            return None
        try:
            return int(ext[:2], 16), int(ext[2:], 16)
        except ValueError:
            return None

    # Stage 1 -- F0, under its narrow guard.
    if f0 is not None and 0xC0 <= device_low_byte <= 0xCB and (sw_index or 0) >= 200:
        for c in candidates:
            if c["f0"] is not None and c["f0"] >= 0 and f0 == c["f0"]:
                return c
        for c in candidates:
            lo, hi = c["f0"], c["f0_till"]
            if lo is not None and hi is not None and lo >= 0 and lo <= f0 <= hi:
                return c

    # Stage 2 -- the software index, exact then range.
    if sw_index is not None:
        for c in candidates:
            ext = _bytes(c["ident_ext"])
            if ext and ext[1] == sw_index:
                return c
        for c in candidates:
            lo, hi = _bytes(c["ident_ext"]), _bytes(c["ident_ext_till"])
            if lo and hi and lo[1] <= sw_index <= hi[1]:
                return c

    # Stage 3 -- the extension-less catch-all.
    for c in candidates:
        if not c["ident_ext"]:
            return c
    return None


def _variant_label(candidate: Any) -> str:
    """Name one variant the way the catalog declares it: model and extension range."""
    ext, till = candidate["ident_ext"] or "-", candidate["ident_ext_till"] or ""
    span = f"{ext}..{till}" if till and till != ext else ext
    return f"{candidate['model']} ({span})"


def get_device_by_system_id(
    sys_id: int,
    db_path: str,
    hw_index: int | None = None,
    sw_index: int | None = None,
    f0: int | None = None,
) -> dict[str, Any] | None:
    """Look up the controller's catalog row (id and model) by DeviceIdent.

    `hw_index`/`sw_index` are DeviceIdent bytes 0x00FA/0x00FB and `f0` is register 0x00F0.
    Without them a System ID that maps to several controllers resolves to whichever variant
    the catch-all rule picks -- see _select_variant().
    """
    hex_id = f"{sys_id:04X}"
    dec_id = str(sys_id)
    with closing(get_db_connection(db_path)) as conn:
        candidates = conn.execute(
            "SELECT id, model, ident_ext, ident_ext_till, f0, f0_till "
            "FROM devices WHERE system_id = ? OR system_id = ? ORDER BY id",
            (hex_id, dec_id),
        ).fetchall()
        if not candidates:
            raise UnknownControllerError(sys_id, hw_index, sw_index, [])

        row = _select_variant(candidates, hw_index, sw_index, f0, sys_id & 0xFF)
        if row is None:
            raise UnknownControllerError(
                sys_id,
                hw_index,
                sw_index,
                [_variant_label(c) for c in candidates],
            )
        if len(candidates) > 1:
            _LOGGER.info(
                "System ID 0x%04X matches %d controllers; selected %s "
                "(identification extension %s, F0 %s)",
                sys_id,
                len(candidates),
                row["model"],
                _ext_label(hw_index, sw_index),
                f0,
            )

        return {"id": row["id"], "model": row["model"]}


# What reading a rule input takes: where it is, how it is cut out of its block, how it is read.
_PROBE_COLUMNS = (
    "dp.id, dp.address, dp.byte_length, dp.block_length, dp.byte_position, dp.bit_start, "
    "dp.bit_length, dp.parameter_type, dp.name, dp.fc_read, dp.prefix_read"
)


# Sensor-health nibbles are read with their value on every poll, so they are neither probed
# as rule inputs nor stood in for by another datapoint.
_NOT_SENSOR_HEALTH = (
    "{0} NOT LIKE '%SensorStatus%' AND {0} NOT LIKE '%SensorDruckStatus%'"
)


def get_probe_targets(
    device_id: int, db_path: str, culture: str
) -> list[dict[str, Any]]:
    """Return distinct equipment configuration registers for self-configuration probe.

    `culture` is the language the rules are evaluated in: the redirects of
    get_condition_aliases() are matched on labels, so both have to read the same ones.
    """
    with closing(get_db_connection(db_path)) as conn:
        rows = conn.execute(
            f"""SELECT DISTINCT {_PROBE_COLUMNS}
               FROM display_conditions dc
               JOIN datapoints dp
                 ON dc.condition_event_type_id = dp.id AND dp.device_id = dc.device_id
               WHERE dc.device_id = ? AND {_NOT_SENSOR_HEALTH.format("dp.name")}""",
            (device_id,),
        ).fetchall()
        targets = {r["id"]: dict(r) for r in rows}

        # Rules whose input belongs to a sibling family are redirected onto this controller's
        # equivalent (see get_condition_aliases). Those equivalents have to be probed too,
        # otherwise the redirect resolves to a datapoint nobody ever read.
        aliases = get_condition_aliases(device_id, db_path, culture)
        for local_id in set(aliases.values()):
            if local_id in targets:
                continue
            row = conn.execute(
                f"""SELECT {_PROBE_COLUMNS}
                   FROM datapoints dp WHERE dp.device_id = ? AND dp.id = ?""",
                (device_id, local_id),
            ).fetchone()
            if row:
                targets[local_id] = dict(row)
        return list(targets.values())


def get_error_history_datapoint(device_id: int, db_path: str) -> dict[str, Any] | None:
    """Locate this device's error-history buffer, entirely from the catalog.

    Every supported family declares exactly one such array datapoint, named `<prefix>Error`
    with a non-zero `block_factor` (the element count). Its `fc_read` decides the wire
    operation and `byte_length / block_factor` gives the size of one entry:

        heat pumps        -> WPRError   @0xA801, 240B / 30 =  8B, Remote_Procedure_Call
        CU401B   (WO1C)    -> WPR3Error  @0xA801, 270B / 30 =  9B, Remote_Procedure_Call
        VScotHO1 (boiler)  -> Error      @0x7507,  90B / 10 =  9B, Virtual_READ

    Matches on the `Error` suffix rather than a hardcoded address, and excludes `*ErrorIndex`
    (a separate, smaller companion buffer).
    """
    with closing(get_db_connection(db_path)) as conn:
        row = conn.execute(
            """SELECT *
               FROM datapoints
               WHERE device_id = ?
                 AND block_factor > 0
                 AND name LIKE '%Error'
                 AND name NOT LIKE '%ErrorIndex'
               ORDER BY byte_length DESC LIMIT 1""",
            (device_id,),
        ).fetchone()
        if not row:
            return None

        block_factor = int(row["block_factor"] or 0)
        byte_length = int(row["byte_length"] or 0)
        if block_factor < 1 or byte_length < 1 or byte_length % block_factor:
            _LOGGER.debug(
                "Error-history datapoint %s has unusable geometry (%s bytes / %s entries)",
                row["name"],
                byte_length,
                block_factor,
            )
            return None

        return {
            "address": _address_int(row["address"]),
            "name": row["name"],
            "total_bytes": byte_length,
            "block_factor": block_factor,
            "entry_bytes": byte_length // block_factor,
            "fc_read": row["fc_read"] or "Virtual_READ",
            "prefix_read": row["prefix_read"],
            # Older catalogs lack the column; type 0 is the byte-counting rule.
            "mapping_type": dict(row).get("mapping_type") or 0,
        }


def get_error_codes(
    device_id: int, db_path: str, culture: str = "de"
) -> dict[str, str]:
    """Return {CODE_HEX: localized text} for this device family.

    Fault texts are device-specific: the same code means different things across families
    (on a heat pump `FF` is "Neustart der Regelung"; the generic/boiler table calls it
    "Interner Fehler oder Reset-Taster blockiert"). Always look these up per device.
    """
    with closing(get_db_connection(db_path)) as conn:
        rows = conn.execute(
            """SELECT ec.code AS code, COALESCE(t.value, ec.text_key) AS value
               FROM error_codes ec
               LEFT JOIN translations t
                      ON t.text_key = ec.text_key AND t.culture = ?
               WHERE ec.device_id = ?""",
            (culture.lower(), device_id),
        ).fetchall()
        return {r["code"].upper(): r["value"] for r in rows}


def _address_int(raw: Any) -> int:
    text = str(raw)
    return int(text, 16) if text.lower().startswith("0x") else int(text)


def get_gfa_error_history(device_id: int, db_path: str) -> dict[str, Any] | None:
    """The burner automat's own fault records, and the datapoint that says which automat it is.

    Boilers with a burner automat (Feuerungsautomat) keep its faults apart from the
    controller's: twenty records of nine bytes, one datapoint each (`FehlerHisFA01` to `20`),
    in the same layout as the controller's boiler buffer, plus a one-byte `GFA_Kennung` with
    the automat's chip code. The texts belong to the chip, not to the controller family, so
    the code is read first and the texts looked up under it (see get_fa_error_codes). Both
    parts are required; a controller without them has no burner history.
    """
    with closing(get_db_connection(db_path)) as conn:
        records = conn.execute(
            """SELECT address, byte_length, fc_read FROM datapoints
               WHERE device_id = ? AND name LIKE '%FehlerHisFA__'
               ORDER BY address""",
            (device_id,),
        ).fetchall()
        chip = conn.execute(
            """SELECT address, byte_length, fc_read FROM datapoints
               WHERE device_id = ? AND name LIKE '%GFA_Kennung' LIMIT 1""",
            (device_id,),
        ).fetchone()
    if not records or not chip:
        return None
    entry_bytes = int(records[0]["byte_length"] or 0)
    if entry_bytes < 1 or any(
        int(r["byte_length"] or 0) != entry_bytes for r in records
    ):
        _LOGGER.debug(
            "Burner fault records of device %s differ in size; skipped", device_id
        )
        return None
    return {
        "name": "FehlerHisFA",
        "addresses": [_address_int(r["address"]) for r in records],
        "entry_bytes": entry_bytes,
        "fc_read": records[0]["fc_read"] or "Virtual_READ",
        "chip_address": _address_int(chip["address"]),
        "chip_bytes": int(chip["byte_length"] or 1),
        "chip_fc_read": chip["fc_read"] or "Virtual_READ",
    }


def get_fa_error_codes(chip: str, db_path: str, culture: str = "de") -> dict[str, str]:
    """{CODE_HEX: text} of the burner automat with this chip code.

    Empty for a catalog built before the table existed: the history is then shown with bare
    codes, which is still better than nothing, and a rebuilt catalog fills the texts in.
    """
    with closing(get_db_connection(db_path)) as conn:
        try:
            rows = conn.execute(
                """SELECT f.code AS code, COALESCE(t.value, f.text_key) AS value
                   FROM fa_error_codes f
                   LEFT JOIN translations t
                          ON t.text_key = f.text_key AND t.culture = ?
                   WHERE f.chip = ?""",
                (culture.lower(), chip.upper()),
            ).fetchall()
        except sqlite3.OperationalError:
            return {}
        return {r["code"].upper(): r["value"] for r in rows}


def _hidden_by_rule_trees(
    groups: list[Any], conditions: list[Any], holds: Callable[[Any], bool]
) -> tuple[set[int], set[int]]:
    """What a set of rule trees hides: (event type ids, group ids).

    A rule is a tree of groups. One holds when all (type 1) or any (type 2) of its conditions and
    child groups hold -- decided by the first member that disagrees with the group's own kind --
    and a root group that holds hides its target. An empty all-group holds, an empty any-group
    does not. `holds` answers for one condition row.
    """
    conditions_of: dict[int, list[Any]] = {}
    for c in conditions:
        conditions_of.setdefault(c["group_id"], []).append(c)
    children_of: dict[int, list[int]] = {}
    for g in groups:
        if g["parent_id"] is not None:
            children_of.setdefault(g["parent_id"], []).append(g["id"])
    kind = {g["id"]: g["type"] for g in groups}

    def group_holds(group_id: int) -> bool:
        every = kind[group_id] == 1
        for c in conditions_of.get(group_id, []):
            if holds(c) != every:
                return not every
        for child in children_of.get(group_id, []):
            if group_holds(child) != every:
                return not every
        return every

    hidden_event_types: set[int] = set()
    hidden_groups: set[int] = set()
    for g in groups:
        if g["parent_id"] is None and group_holds(g["id"]):
            if g["target_event_type_id"] is not None:
                hidden_event_types.add(g["target_event_type_id"])
            if g["target_group_id"] is not None:
                hidden_groups.add(g["target_group_id"])
    return hidden_event_types, hidden_groups


_CONDITION_OPERATORS = ("eq", "ne", "gt", "lt", "ge", "le")


def _condition_holds(probed_value: float | None, op: str, compare: int) -> bool:
    if probed_value is None or op not in _CONDITION_OPERATORS:
        return False
    return getattr(operator, op)(probed_value, compare)


# Per catalog file, controller and language: the file's modification time and the aliases it
# yielded. Keyed by the file because two catalogs can resolve the same controller differently,
# and stamped with its modification time so a catalog replaced in place is not answered from
# the one it replaced; the new result overwrites the old entry rather than adding another.
_ALIAS_CACHE: dict[tuple[str, int, str], tuple[int, dict[int, int]]] = {}


def get_condition_aliases(device_id: int, db_path: str, culture: str) -> dict[int, int]:
    """Map display-condition inputs that this controller does not have onto ones it does.

    A rule names the datapoint whose value it tests. For a fifth of this controller's rules
    that datapoint belongs to a *sibling* family: the rule hiding "screed drying, heating
    circuit 2" tests an equipment register that only the newer controller generation exposes,
    even though the rule is attached to an older one that holds the same flag at a different
    address. The lookup then finds nothing, the rule never fires, and entities for hardware
    that is not installed stay visible.

    The catalog's own labels bridge this: both entries are called "HK2 vorhanden". Matching on
    the translated label -- and only when it is unambiguous within this device -- resolves the
    cases that matter without inventing name patterns of our own. Anything still unmatched is
    left alone; its rule simply cannot be evaluated.
    """
    path = os.path.abspath(db_path)
    version = os.stat(path).st_mtime_ns
    cache_key = (path, device_id, culture)
    cached = _ALIAS_CACHE.get(cache_key)
    if cached is not None and cached[0] == version:
        return cached[1]

    with closing(get_db_connection(db_path)) as conn:
        foreign = [
            r[0]
            for r in conn.execute(
                """SELECT DISTINCT condition_event_type_id FROM display_conditions
                   WHERE device_id = ? AND condition_event_type_id NOT IN
                     (SELECT datapoint_id FROM device_datapoints WHERE device_id = ?)""",
                (device_id, device_id),
            )
        ]
        if not foreign:
            _ALIAS_CACHE[cache_key] = (version, {})
            return {}

        own: dict[str, list[int]] = {}
        for r in conn.execute(
            f"""SELECT dd.id, COALESCE(t.s, dd.name) AS label
               FROM device_datapoints v
               JOIN datapoint_defs dd ON dd.id = v.datapoint_id
               {_text_join(conn, culture, "t", "dd.name_key")}
               WHERE v.device_id = ?""",
            (device_id,),
        ):
            own.setdefault(r["label"], []).append(r["id"])

        aliases: dict[int, int] = {}
        for fid in foreign:
            row = conn.execute(
                f"""SELECT COALESCE(t.s, dd.name) AS label FROM datapoint_defs dd
                   {_text_join(conn, culture, "t", "dd.name_key")}
                   WHERE dd.id = ? AND {_NOT_SENSOR_HEALTH.format("dd.name")}""",
                (fid,),
            ).fetchone()
            if not row:
                continue
            candidates = own.get(row["label"], [])
            if len(candidates) == 1:
                aliases[fid] = candidates[0]

        if aliases:
            _LOGGER.debug(
                "Resolved %d of %d foreign condition inputs by label",
                len(aliases),
                len(foreign),
            )
        _ALIAS_CACHE[cache_key] = (version, aliases)
        return aliases


def evaluate_rules(
    device_id: int,
    probed_values: dict[int, int],
    db_path: str,
    culture: str,
) -> tuple[set[int], set[int]]:
    """Evaluate display condition rules and return (hidden_event_type_ids, hidden_group_ids)."""
    aliases = get_condition_aliases(device_id, db_path, culture)
    with closing(get_db_connection(db_path)) as conn:
        tree = _has_table(conn, "display_condition_groups")
        rows = conn.execute(
            f"""SELECT id, target_event_type_id, target_group_id, condition_event_type_id,
                       op, compare_value, rule_type,
                       {"group_id" if tree else "NULL AS group_id"}
                FROM display_conditions
                WHERE device_id = ?""",
            (device_id,),
        ).fetchall()
        groups = (
            conn.execute(
                """SELECT id, parent_id, type, target_event_type_id, target_group_id
                   FROM display_condition_groups WHERE device_id = ?""",
                (device_id,),
            ).fetchall()
            if tree
            else []
        )

    # A condition on a scaled datapoint states its value in the scaled unit ("above -1 C" on a
    # temperature in tenths), while the probe keeps what the controller sent. Enumerations
    # compare their raw key and are left alone.
    read_ids = {
        aliases.get(r["condition_event_type_id"], r["condition_event_type_id"])
        for r in rows
    }
    placeholders = ",".join("?" * len(read_ids)) or "NULL"
    with closing(get_db_connection(db_path)) as conn:
        scaling = {
            r["id"]: (r["conversion"], r["conversion_factor"], r["conversion_offset"])
            for r in conn.execute(
                f"""SELECT id, conversion, conversion_factor, conversion_offset
                    FROM datapoints WHERE device_id = ? AND id IN ({placeholders})""",
                (device_id, *read_ids),
            )
        }
        enumerated = {
            r[0]
            for r in conn.execute(
                f"SELECT DISTINCT event_type_id FROM enums "
                f"WHERE event_type_id IN ({placeholders})",
                tuple(read_ids),
            )
        }

    def value_of(condition_id: int) -> float | None:
        read_id = aliases.get(condition_id, condition_id)
        raw = probed_values.get(read_id)
        if raw is None or read_id in enumerated:
            return raw
        conversion, factor, offset = scaling.get(read_id, (None, None, None))
        if not is_encodable(conversion):
            return raw
        return scale(raw, conversion, factor, offset)

    def holds(c: Any) -> bool:
        return _condition_holds(
            value_of(c["condition_event_type_id"]), c["op"], c["compare_value"]
        )

    hidden_event_type_ids: set[int] = set()
    hidden_group_ids: set[int] = set()

    def hide(target_et: int | None, target_g: int | None) -> None:
        if target_et is not None:
            hidden_event_type_ids.add(target_et)
        if target_g is not None:
            hidden_group_ids.add(target_g)

    if groups:
        return _hidden_by_rule_trees(groups, rows, holds)

    # A catalog from before the trees: every condition row counts as a rule of its own.
    rules: dict[tuple[int, int | None, int | None, int], list[Any]] = {}
    for r in rows:
        key = (r["id"], r["target_event_type_id"], r["target_group_id"], r["rule_type"])
        rules.setdefault(key, []).append(r)
    for (_rule_id, target_et, target_g, rule_type), conds in rules.items():
        results = [holds(c) for c in conds]
        if all(results) if rule_type == 1 else any(results):
            hide(target_et, target_g)

    return hidden_event_type_ids, hidden_group_ids


def _slug(name: str) -> str:
    s = re.sub(r"[^0-9a-zA-Z]+", "_", name).strip("_").lower()
    return s or "unnamed"


# Layout markers inside the catalog's texts, which mean nothing in Home Assistant.
_TEXT_MARKERS = re.compile(r"##ecn(?:newline|tab)##")


def _description(dp: dict[str, Any]) -> str | None:
    """The catalog's explanation of what a datapoint does, tidied for display.

    Worth carrying even though nothing in the integration reads it: a coding parameter's
    name says what it is called, not what changing it will do, and the answer is already in
    the catalog. Without this the only way to find out is to open the file by hand.
    """
    text = dp.get("description")
    if not text:
        return None
    text = " ".join(_TEXT_MARKERS.sub(" ", str(text)).split())
    return text or None


def _number_limits(dp: dict[str, Any]) -> dict[str, Any]:
    """What a writable number may be set to, and in what steps, in the unit it is shown in.

    The catalog's own limits where it states them. Where it does
    not -- and it does not for well over a third of this family's settings -- the datapoint
    itself answers: its parameter type's width and sign give the raw range, and the conversion
    turns that range and one raw step into the shown unit. Inventing a range instead refuses
    values the controller accepts, and whole steps hide the tenths a scaled datapoint is set in.
    """
    conv = dp.get("conversion")
    factor, offset = dp.get("conversion_factor"), dp.get("conversion_offset")
    limits: dict[str, Any] = {}
    if dp.get("min_value") is not None:
        limits["min"] = dp["min_value"]
    if dp.get("max_value") is not None:
        limits["max"] = dp["max_value"]
    if dp.get("stepping") is not None and dp["stepping"] > 0:
        limits["step"] = dp["stepping"]
    ends = sorted(
        scale(x, conv, factor, offset) for x in raw_bounds(dp.get("parameter_type"))
    )
    limits.setdefault("min", ends[0])
    limits.setdefault("max", ends[1])
    raw_step = abs(scale(1, conv, factor, offset) - scale(0, conv, factor, offset)) or 1
    stated = limits.get("step", raw_step)
    # The vendor's own tool never applies this step: it offers a free field checked against the
    # limits only, and a value kept in tenths takes decimals (a slope has step 1 and default 0.6).
    # So the number takes one raw step; a setpoint keeps the stated one for thermostat controls.
    limits["step"] = min(stated, raw_step) if raw_step < 1 else stated
    if limits["step"] != stated:
        limits["setpoint_step"] = stated
    return limits


def _as_sensor(entry: dict[str, Any], sensor_category: str | None) -> dict[str, Any]:
    """A sensor may not be `config`; Home Assistant allows that only on writable entities."""
    if sensor_category:
        entry["entity_category"] = sensor_category
    else:
        entry.pop("entity_category", None)
    return entry


def _div_ratio(conv: str | None) -> float:
    if not conv:
        return 1.0
    return _DIV_RATIOS.get(conv.strip().lower(), 1.0)


def _unit_meta(key: str | None, text: str | None) -> dict[str, Any]:
    """The unit of a datapoint for Home Assistant: `key` is the catalog's, `text` its word for
    it in the catalog language.

    `unit_text` is that word where the unit shown is another: what long-term statistics
    recorded under it are relabelled from (statistic_units.py).
    """
    shown = (text or key or "").strip()
    known = UNITS.get((key or "").strip().removeprefix("ecnUnit."))
    if known is None:
        return {"unit": shown} if shown else {}
    return {**known, "unit_text": shown} if shown != known["unit"] else dict(known)


def _clock_settings(
    datapoints: list[dict[str, Any]],
    group_ids_by_et: dict[int, list[int]],
    group_addrs_by_id: dict[int, str],
) -> tuple[set[int], dict[str, Any]]:
    """The datapoints that only exist to configure the clock, so they can be filed as settings.

    A controller keeps its daylight-saving rules -- which month, week and weekday the change
    falls on, twice a year, plus whether to observe it at all -- next to the clock in its
    operating menu. They are set once at commissioning and never touched again, so showing
    them among the everyday controls buries the things that are used daily.

    Finding them needs no names and no addresses. The clock is the one writable datapoint
    carrying a full BCD timestamp (holiday dates carry a BCD *date*, which is a different
    conversion). Its node in the operating menu is where its settings are filed, and
    anything in that node that appears nowhere else in the menu tree exists only for the clock.
    A control that happens to sit there but is also reachable elsewhere -- the V200GW1 files
    "operate all circuits from one" beside its clock -- is referenced twice and stays put.

    Silent where the catalog is: 82 of the 112 controllers with a clock give it no operating
    node at all, and those return nothing.
    """
    clock = next(
        (
            dp
            for dp in datapoints
            if (dp.get("conversion") or "").strip().lower() == "datetimebcd"
            and dp.get("entity_kind") == KIND_WRITABLE
            and (dp.get("fc_write") or "undefined") != "undefined"
        ),
        None,
    )
    if clock is None:
        return set(), {}
    nodes = [
        gid
        for gid in group_ids_by_et.get(clock["id"], [])
        if "~operation~" in group_addrs_by_id.get(gid, "").lower()
    ]
    if len(nodes) != 1:
        return set(), {}
    node = nodes[0]
    members = [
        dp
        for dp in datapoints
        if dp["id"] != clock["id"]
        and group_ids_by_et.get(dp["id"]) == [node]
        and dp.get("entity_kind") == KIND_WRITABLE
    ]
    return {dp["id"] for dp in members}, _dst_rule_map(members)


def _dst_rule_map(members: list[dict[str, Any]]) -> dict[str, Any]:
    """Work out which of the clock's settings is the month, the week and the weekday.

    The catalog does not label the roles, but it does give each field a range, and the three
    ranges are distinct: 1-12 can only be a month, 1-7 only a weekday, and the remaining 1-14
    field is the week. Every controller in the catalog that carries these settings has them in
    exactly that shape -- a two-value switch for whether to observe the change at all, then two
    such triples -- and the two triples are the two changeovers in calendar order, which is the
    order their addresses run in.

    Returns {} rather than a guess if the set does not have that shape.
    """
    toggle = [
        dp
        for dp in members
        if dp.get("min_value") is None and dp.get("max_value") is None
    ]
    fields = [dp for dp in members if dp not in toggle]
    ranges = {(1, 12): "month", (1, 7): "weekday", (1, 14): "week"}
    roles: list[tuple[str, str]] = []
    for dp in sorted(fields, key=lambda d: d["address"]):
        role = ranges.get(
            (int(dp.get("min_value") or 0), int(dp.get("max_value") or 0))
        )
        if role is None:
            return {}
        roles.append((role, dp["address"]))
    if len(roles) != 6 or len(toggle) > 1:
        return {}
    first, second = dict(roles[:3]), dict(roles[3:])
    if sorted(first) != ["month", "week", "weekday"]:
        return {}
    if sorted(second) != ["month", "week", "weekday"]:
        return {}
    rule: dict[str, Any] = {"changeovers": [first, second]}
    if toggle:
        rule["enabled"] = toggle[0]["address"]
    return rule


def _level_keys(datapoint: dict[str, Any], level: int) -> list[str]:
    """The keys a programme's level name may be filed under, most specific first."""
    return [
        f"{stem}.{level}"
        for stem in (
            datapoint.get("level_text_stem_dp"),
            datapoint.get("level_text_stem"),
        )
        if stem
    ]


def _schedule_level_texts(
    conn: sqlite3.Connection, culture: str | None, datapoints: list[dict[str, Any]]
) -> dict[str, str]:
    """Every level name any of these datapoints might use, in one lookup.

    A programme allows at most a handful of levels and a controller has at most a handful of
    programmes, so the candidate keys are few and asking for exactly those beats scanning the
    translation table.
    """
    wanted: set[str] = set()
    for dp in datapoints:
        stype = schedule_type(dp.get("mapping_type"))
        if stype is None:
            continue
        for level in stype["levels"]:
            wanted.update(_level_keys(dp, level))
    if not wanted:
        return {}
    placeholders = ",".join("?" * len(wanted))
    keys = sorted(wanted)
    return {
        r["text_key"]: r["value"]
        for r in conn.execute(
            f"SELECT p.text_key, s.s AS value FROM translations_p p "
            f"JOIN strings s ON s.id = p.{_culture_column(conn, culture)} "
            f"WHERE p.text_key IN ({placeholders})",
            keys,
        ).fetchall()
        if r["value"]
    }


# The profile's entity lists, in the order they are built and polled, and the Home Assistant
# domain each one becomes.
ENTITY_DOMAINS = {
    "sensors": "sensor",
    "binary_sensors": "binary_sensor",
    "numbers": "number",
    "selects": "select",
    "switches": "switch",
    "dates": "date",
}
_ENTITY_PLATFORMS = tuple(ENTITY_DOMAINS)


@dataclass
class _ProfileInputs:
    """Everything the placement of a datapoint needs to know besides the datapoint itself.

    Loaded once per profile from the catalog and the rule evaluation, then read by every stage.
    """

    model: str
    device_name: str
    circuits: dict[str, str]
    hidden_circuits: set[str]
    group_ids_by_et: dict[int, list[int]]
    group_addrs_by_id: dict[int, str]
    groups_by_id: dict[int, dict[str, Any]]
    datapoints: list[dict[str, Any]]
    enums_by_et: dict[int, dict[str, str]]
    hidden_event_type_ids: set[int]
    hidden_group_ids: set[int]
    active_tiers: set[str]
    reachable_fc: set[str] | None
    # Derived once the datapoints are known.
    by_address: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    clock_settings: set[int] = field(default_factory=set)
    clock_dst: dict[str, Any] = field(default_factory=dict)


def _load_profile_inputs(
    conn: sqlite3.Connection,
    device_id: int,
    culture: str,
    hidden_event_type_ids: set[int],
    hidden_group_ids: set[int],
    active_tiers: set[str],
    reachable_fc: set[str] | None,
) -> _ProfileInputs:
    """Read what the catalog says about one controller, in the culture asked for."""
    # Get device info
    dev_row = conn.execute(
        "SELECT model, name_key FROM devices WHERE id = ?", (device_id,)
    ).fetchone()
    model = dev_row["model"] if dev_row else "Optolink"
    device_name = _friendly_device_name(
        dev_row["name_key"] if dev_row else None,
        _text(conn, culture, dev_row["name_key"]) if dev_row else None,
        model,
    )

    # Get circuits
    circuits: dict[str, str] = {}
    c_rows = conn.execute(
        f"""SELECT c.circuit, COALESCE(t.s, c.name_key) as circuit_name
           FROM circuits c
           {_text_join(conn, culture, "t", "c.name_key")}
           WHERE c.device_id = ?""",
        (device_id,),
    ).fetchall()
    for r in c_rows:
        circuits[r["circuit"]] = r["circuit_name"]

    # Detect disabled circuits from hidden circuit groups in the circuit tree
    # (ecnsysEventTypeGroupHC)
    circuit_groups = conn.execute(
        """SELECT g.id, g.address
           FROM groups g
           WHERE g.device_id = ? AND g.parent_id = (
               SELECT id FROM groups WHERE device_id = ? AND address LIKE 'ecnsysEventTypeGroupHC%'
           )""",
        (device_id, device_id),
    ).fetchall()
    hidden_circuits: set[str] = set()
    for cg in circuit_groups:
        c_code = cg["address"].split("~")[-1]
        if cg["id"] in hidden_group_ids:
            hidden_circuits.add(c_code)

    # Get datapoint to group links scoped to this device
    dg_rows = conn.execute(
        """SELECT dg.event_type_id, dg.group_id
           FROM datapoint_groups dg
           JOIN groups g ON dg.group_id = g.id AND g.device_id = ?""",
        (device_id,),
    ).fetchall()
    group_ids_by_et: dict[int, list[int]] = {}
    for r in dg_rows:
        group_ids_by_et.setdefault(r["event_type_id"], []).append(r["group_id"])

    # Query all datapoints with translated strings
    dp_rows = conn.execute(
        f"""SELECT dp.*,
                  COALESCE(tn.s, dp.name) as pretty_name,
                  td.s as description,
                  tu.s as translated_unit
           FROM datapoints dp
           {_text_join(conn, culture, "tn", "dp.name_key")}
           {_text_join(conn, culture, "td", "dp.description_key")}
           {_text_join(conn, culture, "tu", "dp.unit")}
           WHERE dp.device_id = ?""",
        (device_id,),
    ).fetchall()

    # Query enums with translations
    enum_rows = conn.execute(
        f"""SELECT e.event_type_id, e.val_key, COALESCE(t.s, e.text_key) as enum_text
           FROM enums e
           JOIN datapoints dp ON e.event_type_id = dp.id AND dp.device_id = ?
           {_text_join(conn, culture, "t", "e.text_key")}
           ORDER BY e.event_type_id, e.val_key""",
        (device_id,),
    ).fetchall()
    enums_by_et: dict[int, dict[str, str]] = {}
    for r in enum_rows:
        enums_by_et.setdefault(r["event_type_id"], {})[str(r["val_key"])] = r[
            "enum_text"
        ]

    # Get groups
    g_rows = conn.execute(
        f"""SELECT g.id, g.address, g.order_index, COALESCE(t.s, g.name_key) as name
           FROM groups g
           {_text_join(conn, culture, "t", "g.name_key")}
           WHERE g.device_id = ?
           ORDER BY g.order_index""",
        (device_id,),
    ).fetchall()

    inputs = _ProfileInputs(
        model=model,
        device_name=device_name,
        circuits=circuits,
        hidden_circuits=hidden_circuits,
        group_ids_by_et=group_ids_by_et,
        group_addrs_by_id={r["id"]: (r["address"] or "") for r in g_rows},
        groups_by_id={r["id"]: dict(r) for r in g_rows},
        datapoints=[dict(r) for r in dp_rows],
        enums_by_et=enums_by_et,
        hidden_event_type_ids=hidden_event_type_ids,
        hidden_group_ids=hidden_group_ids,
        active_tiers=active_tiers,
        reachable_fc=reachable_fc,
    )
    # Group siblings by address for status-nibble pairing
    for dp in inputs.datapoints:
        inputs.by_address.setdefault(dp["address"], []).append(dp)
    inputs.clock_settings, inputs.clock_dst = _clock_settings(
        inputs.datapoints, inputs.group_ids_by_et, inputs.group_addrs_by_id
    )
    return inputs


def _circuit_of(dp: dict[str, Any], inputs: _ProfileInputs) -> str | None:
    """The circuit a datapoint belongs to: its own, or the one its menu branch says."""
    c = dp.get("circuit")
    if c:
        return c
    g_ids = inputs.group_ids_by_et.get(dp["id"], [])
    g_addrs = [inputs.group_addrs_by_id.get(gid, "") for gid in g_ids]
    if any("solaranlage" in a.lower() or a.lower().endswith("~solar") for a in g_addrs):
        return "Solar"
    if any("warmwasser" in a.lower() or a.lower().endswith("~ww") for a in g_addrs):
        return "WW"
    for n in ("1", "2", "3"):
        if any(
            f"~hk{n}" in a.lower()
            or f"~heizkreis{n}" in a.lower()
            or a.lower().endswith(f"~hc{n}")
            for a in g_addrs
        ):
            return f"HC{n}"
    return None


def _reachable(fc: str, inputs: _ProfileInputs, known_only: bool = False) -> bool:
    """Whether this link has a telegram for a catalog FCRead/FCWrite value.

    Without a set from the link everything the catalog names passes, except, for writes, a
    field that names no code at all.
    """
    if inputs.reachable_fc is None:
        return not (known_only and fc in ("", "undefined"))
    return fc in inputs.reachable_fc


def _status_nibble_of(
    dp: dict[str, Any], siblings: list[dict[str, Any]], inputs: _ProfileInputs
) -> dict[str, Any] | None:
    """The sensor-health nibble of a full-width value, or None.

    The catalog files it as an enumerated four-bit field in the byte right after the
    value: a room temperature in bytes 0-1, its sensor status in byte 2. Nothing else
    sharing the address qualifies. A block can hold a whole heating circuit, and a flag
    elsewhere in it (frost risk, a mode nibble, a fault bit) is no statement about this
    value; read as one, its 1 would mark the value unavailable.
    """
    if dp.get("bit_length"):
        return None
    return next((s for s in siblings if _is_status_nibble(s, [dp], inputs)), None)


def _is_status_nibble(
    bits: dict[str, Any], siblings: list[dict[str, Any]], inputs: _ProfileInputs
) -> bool:
    """Whether a bit-field is the health nibble of one of the full-width siblings."""
    if bits.get("bit_length") != 4 or bits["id"] not in inputs.enums_by_et:
        return False
    at = bits.get("byte_position") or 0
    return any(
        not s.get("bit_length")
        and (s.get("byte_position") or 0) + (s.get("byte_length") or 0) == at
        for s in siblings
    )


def _place_datapoint(
    dp: dict[str, Any], inputs: _ProfileInputs, profile: dict[str, Any]
) -> None:
    """Decide what one datapoint becomes -- which platform, enabled or not -- or nothing."""
    tier = dp.get("tier")
    if tier not in TIER_CLASSIFICATION:
        # Not on one of the known pages. Where it is a test or a reset, on the page itself or
        # on one beneath it, it is no value at all. Where the page is a known one under an
        # older name it is filed there -- a setting only on the operating page and the coding
        # lists: one that sits on a diagnosis page is not what that page's readings are, and
        # must not come on with them.
        pages = {_page(tier)} | {
            _page(segment)
            for gid in inputs.group_ids_by_et.get(dp["id"], [])
            for segment in inputs.group_addrs_by_id.get(gid, "").split("~")
        }
        if pages & PAGES_LEFT_OUT:
            return
        alias = PAGE_ALIASES.get(_page(tier))
        if alias and (
            TIER_CLASSIFICATION[alias] != "diagnostic"
            or dp.get("entity_kind") == KIND_READONLY
        ):
            tier = alias
    # Anything else that is not on a known page -- no menu lists it, or one with a name of its
    # own does -- is still offered, disabled and filed under a device of its own, so it can be
    # switched on without cluttering the controller.
    unlisted = tier not in TIER_CLASSIFICATION
    if unlisted and str(dp.get("address") or "0").lower() in ("0", "0x0000"):
        return  # a placeholder, not a place in the controller
    if dp.get("entity_kind") == KIND_ACTION:
        return
    fc_read = dp.get("fc_read") or "Virtual_READ"
    if not _reachable(fc_read, inputs):
        return
    # A remote procedure is a reading only when the catalog gives the parameter it is called
    # with (the LON participant list, one index per entry). Without one it is a procedure --
    # clear the fault history, step the boiler sequence -- and polling it would call it.
    if fc_read == "Remote_Procedure_Call" and not dp.get("prefix_read"):
        return
    # An array (several records) is not one value, and neither is anything longer than a
    # telegram carries: read as one they either fail on every cycle or yield the first record
    # cut out of a read the controller may not serve.
    if (dp.get("block_factor") or 0) > 1:
        return
    if max(dp.get("block_length") or 0, dp.get("byte_length") or 0) > TELEGRAM_PAYLOAD:
        return
    # A conversion nothing here can decode would fail on every read. Bit-fields are exempt:
    # they are taken as the bits themselves.
    if not dp.get("bit_length") and not is_supported(dp.get("conversion")):
        return

    # Skip raw multi-byte array dumps (e.g. 168-byte EEPROM schedule arrays handled by the
    # schedule poller)
    if (
        dp.get("byte_length", 1) > 8
        and (dp.get("parameter_type") or "").strip().lower() == "array"
    ):
        return

    c = _circuit_of(dp, inputs)
    if c and c in inputs.hidden_circuits:
        return

    et_id = dp["id"]
    if et_id in inputs.hidden_event_type_ids:
        return

    g_ids = inputs.group_ids_by_et.get(et_id, [])
    if g_ids and all(gid in inputs.hidden_group_ids for gid in g_ids):
        return

    bit_length = dp.get("bit_length", 0)
    siblings = inputs.by_address.get(dp["address"], [])
    if dp.get("entity_kind") == KIND_READONLY and _is_status_nibble(
        dp, siblings, inputs
    ):
        # A value's sensor-health nibble rides along with the value and is surfaced through
        # its availability instead (see status_sibling below). Every other read-only
        # bit-field is a reading in its own right, also when it shares a block with
        # full-width values: relay states, device status flags, a heating circuit's frost
        # flag beside its set temperatures.
        return
    # Writable bit-fields are real controls and must be exposed -- operating mode, party
    # and eco all live in bits of a shared register. Writing them needs the whole block
    # read and patched, which async_write_item() handles.

    # Uncategorized settings sit under "Configuration" on their device, readings under "Sensors".
    entity_category = "config" if unlisted else TIER_CLASSIFICATION[tier]
    if et_id in inputs.clock_settings:
        entity_category = "config"
    enum_values = inputs.enums_by_et.get(et_id, {})
    unit = _unit_meta(dp.get("unit"), dp.get("translated_unit"))

    # What gets switched on out of the box: the controller's own overview page, minus the
    # parameters on it.
    #
    # The catalog preserves the controller's menu tree, so the overview branch is literally
    # the page the unit shows on its display -- Allgemein, WP, one section per heating
    # circuit, Warmwasser, Solaranlage. Using that branch rather than the flat `tier` matters
    # because the tier also sweeps in setpoints (room target, heating-curve slope) that are
    # configuration, not readings. Restricting to read-only entries leaves temperatures and
    # relay states, which is what the display actually shows.
    #
    # Sections for hardware that is not installed have already been dropped above, so on a
    # single-circuit system the heating-circuit 2/3 sections never reach this point.
    branches = {
        seg.lower()
        for gid in g_ids
        for seg in inputs.group_addrs_by_id.get(gid, "").split("~")[1:2]
    }
    # Readings come from the overview page; the everyday controls (hot-water and room
    # setpoints, heating curve, operating mode, holiday) live in the operation menu, which
    # is the controller's own "Bedienung" branch. Both are what the unit puts in front of
    # its user, so both are on by default -- everything deeper stays available but off.
    #
    # The trend tier belongs with them. It is the controller's own graphing set, the
    # fast-moving process values it expects to be watched over time -- return and hot-gas
    # temperatures, suction and condenser pressures -- and the poll scheduler already gives
    # it the shortest interval of any tier.
    #
    # Which page lists a datapoint is its tier, the root of the menu tree it is filed under.
    # The branch names say the same on the families whose tree repeats the root in every
    # node, and there they also catch a control filed under both pages, whose tier is the
    # overview's. A tree with names of its own ("10_Bedienung", "40_Diagnose_1") has only
    # the tier to go by.
    in_overview = tier in ("Overview", "PlantOverview") or bool(
        branches & {"overview", "plantoverview"}
    )
    in_operation = tier == "Operation" or "operation" in branches
    in_trend = (tier or "") == "Trending"
    is_measurement = dp.get("entity_kind") == KIND_READONLY

    # HA doesn't allow sensors to have entity_category=config, only writable
    # entities (numbers, selects) may be 'config'. For sensors, downgrade to 'diagnostic'.
    sensor_category = "diagnostic" if entity_category == "config" else entity_category
    if unlisted:
        sensor_category = None
    # The base set: what the controller itself puts in front of its user.
    base = ((in_overview or in_trend) and is_measurement) or in_operation

    entry: dict[str, Any] = {
        "id": _slug(dp["name"]),
        "name": dp.get("pretty_name") or dp["name"],
        # Consumed by _disambiguate_names() and removed there.
        "_group_labels": _group_labels(g_ids, tier, inputs),
        "address": dp["address"],
        "bytes": dp.get("byte_length", 1),
        "block": dp.get("block_length", 1),
        "byte_position": dp.get("byte_position", 0),
        "bit_start": dp.get("bit_start", 0),
        # Real geometry, not a placeholder. A writable bit-field is a control in its own
        # right and both reading and writing it depend on knowing where it sits.
        "bit_length": bit_length,
        "conversion": dp.get("conversion") or "NoConversion",
        "parameter_type": dp.get("parameter_type"),
        # The wire operation is per-datapoint and is NOT always Virtual_READ -- the
        # VScotHO1 boiler family uses GFA_READ for 94 of its datapoints.
        "fc_read": dp.get("fc_read"),
        "fc_write": dp.get("fc_write"),
        # The parameter a remote-procedure reading is called with (hex); None otherwise.
        "prefix_read": dp.get("prefix_read")
        if fc_read == "Remote_Procedure_Call"
        else None,
        # Only MultOffset consumes these (IntData * factor + offset); decode.py raises
        # rather than substituting 1.0/0.0 when a MultOffset datapoint lacks them.
        "conversion_factor": dp.get("conversion_factor"),
        "conversion_offset": dp.get("conversion_offset"),
        # The catalog's own urgency ranking (lower = more urgent). Drives poll cadence
        # -- see OptolinkCoordinator._target_interval().
        "priority": dp.get("priority"),
        "tier": tier,
        # The controller's own words for this datapoint, shown as a state attribute.
        "description": _description(dp),
        # Enabled: the base set, plus whichever optional tiers the options have switched on,
        # so diagnostics or coding channels can be brought in for a debugging session and
        # dropped again afterwards.
        "enabled_by_default": base or tier in inputs.active_tiers,
        # Kept apart from enabled_by_default because the poll scheduler treats it differently:
        # base values are read every cycle, anything an optional tier added rotates through
        # the leftover bus budget.
        "base": base,
    }
    if entity_category:
        entry["entity_category"] = entity_category
    if c:
        entry["circuit"] = c
    if unlisted:
        # Offered, never switched on by itself, and never part of the fast set.
        entry["unlisted"] = True
        entry["enabled_by_default"] = False
        entry["base"] = False

    status_sibling = _status_nibble_of(dp, siblings, inputs)
    if status_sibling is not None:
        entry["status_bit_start"] = status_sibling.get("bit_start", 0)
        entry["status_bit_length"] = status_sibling.get("bit_length", 0)
        entry["status_options"] = inputs.enums_by_et.get(status_sibling["id"], {})

    conv_lower = (dp.get("conversion") or "").strip().lower()
    param_type = (dp.get("parameter_type") or "").strip().lower()
    # A plain value wider than four bytes is an identifier (a LON Neuron ID, a serial number, a
    # MAC address), not a number: no integer type is that wide.
    too_wide = (dp.get("byte_length") or 0) > 4 and conv_lower in ("", "noconversion")
    is_datetime_or_str = param_type in ("array", "string") or too_wide

    # Writable only through a write code this link has, and never as a procedure call. A
    # missing code ("undefined") is not replaced by a guess.
    fc_write = dp.get("fc_write") or "undefined"
    writable = (
        dp.get("entity_kind") == KIND_WRITABLE
        and fc_write != "Remote_Procedure_Call"
        and _reachable(fc_write, inputs, known_only=True)
    )
    if writable:
        # A writable datapoint one bit wide has exactly two states, so it is a switch --
        # whether or not the catalog bothered to name them. Party mode, eco mode and the
        # one-off hot water run are all this. A select would take two taps where Home
        # Assistant already draws a toggle, and a number would read 0 and 1.
        if bit_length == 1:
            profile["switches"].append(_with_default(entry, dp))
        elif enum_values:
            entry["options"] = enum_values
            profile["selects"].append(_with_default(entry, dp))
        elif is_date(dp.get("conversion")) and not bit_length:
            # A holiday's first and last day, a service date: a calendar date both ways. As
            # a reading it could only be looked at; as a date it is set from a date picker.
            profile["dates"].append(entry)
        elif is_datetime_or_str or not is_encodable(dp.get("conversion")):
            # A value that cannot be turned back into its raw integer is shown, not set.
            profile["sensors"].append(_as_sensor(entry, sensor_category))
        else:
            entry.update(unit)
            entry.update(_number_limits(dp))
            profile["numbers"].append(_with_default(entry, dp))
        return

    if enum_values:
        entry["options"] = enum_values
        # Two named states -- a relay's Aus/Ein, a flag's Nein/Ja -- is an on/off reading.
        # Without an icon it wears the same eye as every other enumeration, and the relay
        # state is exactly what gets confused with that relay's counters in a picker.
        if len(enum_values) == 2:
            entry["icon"] = ICON_TWO_STATE
        profile["sensors"].append(_as_sensor(entry, sensor_category))
    elif param_type == "bit":
        profile["binary_sensors"].append(_as_sensor(entry, sensor_category))
    else:
        entry["div_ratio"] = _div_ratio(dp.get("conversion"))
        entry.update(unit)
        # A reading that decodes to a number is a measurement to Home Assistant
        # whether or not the catalog gives it a unit. Without a state class a
        # unitless one -- a switching-cycle counter, a performance factor -- is
        # treated as text: drawn as a timeline, never graphed, no statistics.
        # Nothing in the catalog tells a counter from a gauge, so both get
        # `measurement`, which graphs either correctly. Whole numbers are shown
        # without the ".0" the scaling path leaves on them.
        conversion = dp.get("conversion")
        if not is_datetime_or_str and decodes_to_number(conversion):
            entry.setdefault("state_class", "measurement")
            if decodes_to_integer(conversion):
                entry["display_precision"] = 0
                # A unitless whole number on the controller's statistics page is a count:
                # how often a relay switched, how often the compressor started. Running
                # hours on the same page carry a unit and get the duration device class.
                if tier == "Statistic" and not entry.get("unit"):
                    entry["icon"] = ICON_COUNTER
        profile["sensors"].append(_as_sensor(entry, sensor_category))


def _with_default(entry: dict[str, Any], dp: dict[str, Any]) -> dict[str, Any]:
    """The setting with the default the catalog states for it, where it states one.

    One value per definition for the whole controller family, in the unit the setting is shown
    in; an enumeration's is the raw value. It is information only: a product's delivered state
    differs from it for some settings, and what a controller restores on a reset is its own.
    """
    try:
        number = float(dp.get("default_value"))
    except (TypeError, ValueError):
        return entry
    entry["catalog_default"] = int(number) if number.is_integer() else number
    return entry


def _group_labels(
    g_ids: list[int], tier: str | None, inputs: _ProfileInputs
) -> list[str]:
    """The names of the menu nodes a datapoint is filed under, its own tier's nodes first.

    Catalog text in the catalog's language, like every other name -- nothing here is
    written by hand.
    """
    root = (tier or "").lower()
    # The ecnsys nodes are the catalog's own bookkeeping -- which circuit a datapoint belongs
    # to -- named after the controller model, not pages anyone sees.
    nodes = [
        inputs.groups_by_id[g]
        for g in g_ids
        if g in inputs.groups_by_id
        and not (inputs.groups_by_id[g].get("address") or "").startswith("ecnsys")
    ]
    nodes.sort(
        key=lambda g: (
            (g.get("address") or "").split("~")[1:2] != [root] if root else True,
            g.get("order_index") or 0,
        )
    )
    labels: list[str] = []
    for g in nodes:
        name = (g.get("name") or "").strip()
        if name and name not in labels:
            labels.append(name)
    return labels


def _drop_unlisted_repeats(profile: dict[str, Any]) -> None:
    """Leave out datapoints the menus do not list that read what another entity already reads.

    The catalog carries some values twice or three times under different names -- migration
    variants of one setting at one address -- and a menu-less copy of a value the controller
    entity already shows would only be a second switch for the same thing.

    Also left out: one whose bytes lie inside another entity's -- the older two-byte
    definition of a counter the controller entity reads with four.
    """

    def span(e: dict[str, Any]) -> tuple[str, int, int, int, int]:
        """(address and prefix, first byte, end byte, first bit, bit count) of what it reads."""
        start = e.get("byte_position") or 0
        return (
            f"{str(e['address']).lower()}/{e.get('prefix_read')}",
            start,
            start + (e.get("bytes") or 1),
            e.get("bit_start") or 0,
            e.get("bit_length") or 0,
        )

    def inside(inner: tuple, outer: tuple) -> bool:
        if inner[0] != outer[0] or not (outer[1] <= inner[1] and inner[2] <= outer[2]):
            return False
        if not outer[4]:
            return True  # the outer one reads its bytes whole
        return (
            inner[4] > 0
            and outer[3] <= inner[3]
            and inner[3] + inner[4] <= outer[3] + outer[4]
        )

    shown = [span(e) for e in _entries(profile) if not e.get("unlisted")]
    for plat in _ENTITY_PLATFORMS:
        kept = []
        for e in profile.get(plat, []):
            if e.get("unlisted"):
                mine = span(e)
                if any(inside(mine, other) for other in shown):
                    continue
                shown.append(mine)
            kept.append(e)
        profile[plat] = kept


def _entries(profile: dict[str, Any]) -> list[dict[str, Any]]:
    """Every entity entry of a profile under construction, in platform order."""
    return [e for plat in _ENTITY_PLATFORMS for e in profile.get(plat, [])]


def _disambiguate_names(profile: dict[str, Any]) -> None:
    """Give datapoints that share a name a way to be told apart.

    The catalog often names a relay's state, its switching counter and its running hours all
    the same -- "Sekundärpumpe 1" three times -- because in the catalog's menus they sit on
    different pages and the page says which is which. In Home Assistant they meet in one
    entity picker. So each one that collides gets the menu node that sets it apart: the node
    it is filed under that none of its namesakes share, which for the counters is the
    statistics page they came from. Where exactly one of them is a base-set reading -- what
    the controller puts in front of its user -- that one keeps the plain name. Anything the
    menu cannot separate falls back to its address, which is unique.

    Datapoints the menus do not list take no part in that: they must not rename a controller
    entity that had its name long before they were offered. They carry their address instead.
    """
    everything = _entries(profile)
    entries = [e for e in everything if not e.get("unlisted")]
    by_name: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        by_name.setdefault(entry["name"], []).append(entry)
    for name, same in by_name.items():
        if len(same) < 2:
            continue
        base = [e for e in same if e.get("base")]
        keep = base[0] if len(base) == 1 else None
        for entry in same:
            if entry is keep:
                continue
            others = {
                label
                for other in same
                if other is not entry
                for label in other.get("_group_labels", [])
            }
            label = next(
                (
                    lab
                    for lab in entry.get("_group_labels", [])
                    if lab not in others and lab != name
                ),
                None,
            )
            if label:
                entry["name"] = f"{name} · {label}"
    counts = Counter(entry["name"] for entry in entries)
    for entry in entries:
        if counts[entry["name"]] > 1:
            entry["name"] = f"{entry['name']} · {entry['address']}"
    # Uncategorized ones always carry their address: it is how such a value is usually known,
    # and the only thing to search a few hundred disabled entities by.
    unlisted = [e for e in everything if e.get("unlisted")]
    for e in unlisted:
        e["name"] = f"{e['name']} · {e['address']}"
    taken = {e["name"] for e in entries}
    seen = Counter(e["name"] for e in unlisted)
    for e in unlisted:
        if e["name"] in taken or seen[e["name"]] > 1:
            e["name"] = f"{e['name']}/{e.get('byte_position') or 0}"
    for entry in entries:
        entry.pop("_group_labels", None)


def _dedupe_ids(profile: dict[str, Any]) -> None:
    """Two datapoints with one name: both ids get their address appended."""
    all_entries = _entries(profile)
    counts = Counter(entry["id"] for entry in all_entries)
    for entry in all_entries:
        if counts[entry["id"]] > 1:
            entry["id"] = f"{entry['id']}_{entry['address'].lower().replace('0x', '')}"


def _active_circuits(profile: dict[str, Any], inputs: _ProfileInputs) -> dict[str, str]:
    """Only the circuits that have entities and are not hidden."""
    active = {e["circuit"] for e in _entries(profile) if e.get("circuit")}
    return {
        k: v
        for k, v in inputs.circuits.items()
        if k in active and k not in inputs.hidden_circuits
    }


def _schedules(
    conn: sqlite3.Connection,
    culture: str,
    inputs: _ProfileInputs,
    circuits: dict[str, str],
) -> dict[str, Any]:
    """The weekly programmes the controller puts on its own menus.

    The catalog marks them with a MappingType, which also fixes the wire layout, the levels and
    where the level names live -- see conversions.SCHEDULE_TYPES. One programme is one channel:
    a controller can hold several per circuit (hot water and circulation both belong to the
    hot-water circuit), so they are keyed by the datapoint rather than by the circuit.

    A level's name is catalog text like any other. Each programme datapoint carries the key stem
    to look it up under -- one for the wording shared by its type and one for wording filed
    under the datapoint itself, which a few programmes have -- and the level number completes
    the key. Building those keys here instead would put the catalog's own naming into this
    code, where a rebuilt catalog could not correct it.
    """
    level_texts = _schedule_level_texts(conn, culture, inputs.datapoints)
    schedules: dict[str, Any] = {}
    for dp in inputs.datapoints:
        stype = schedule_type(dp.get("mapping_type"))
        if stype is None:
            continue
        et_id = dp["id"]
        if et_id in inputs.hidden_event_type_ids:
            continue
        # Only programmes the controller puts on its own menus. The catalog also carries
        # alternative layouts of the same programme (a quarter-hour bitmap next to the
        # window list) that no menu references; the controller does not answer for those.
        g_ids = inputs.group_ids_by_et.get(et_id, [])
        if not g_ids or all(gid in inputs.hidden_group_ids for gid in g_ids):
            continue
        circuit = dp.get("circuit")
        if circuit and circuit in inputs.hidden_circuits:
            continue
        if not _reachable(dp.get("fc_read") or "Virtual_READ", inputs):
            continue
        block_length = dp.get("block_length") or 0
        block_factor = dp.get("block_factor") or 0
        if block_length % 7:
            _LOGGER.debug(
                "Programme %s has %d bytes, not a whole week; skipped",
                dp["name"],
                block_length,
            )
            continue
        # The bare datapoint name ("NKU_Tagesprogramm_HK1"), which is both the key and what
        # the per-programme label texts are filed under.
        dp_name = str(dp["name"]).rsplit(".", 1)[-1]
        address = dp["address"]
        # One entry per level the programme allows: its number, the catalog's name for it on
        # this programme, and a colour. The colour is published because it is catalog data; a
        # frontend is free to ignore it, and the bundled card does, so that it can follow the
        # Home Assistant theme instead.
        modes = []
        for level, color in zip(stype["levels"], stype["colors"], strict=True):
            label = next(
                (level_texts[k] for k in _level_keys(dp, level) if level_texts.get(k)),
                str(level),
            )
            modes.append({"value": level, "label": label, "color": color})
        schedules[_slug(dp_name)] = {
            "name": dp.get("pretty_name") or dp_name,
            "circuit": circuit,
            "circuit_name": circuits.get(circuit, circuit) if circuit else None,
            "address": address,
            "format": stype["format"],
            "day_bytes": block_length // 7,
            "windows_per_day": stype["windows"],
            "minutes_per_step": stype["step"],
            "default_level": stype["default"],
            "levels": list(stype["levels"]),
            "modes": modes,
            "block_length": block_length,
            "block_factor": block_factor,
            # Says how the address advances from one record to the next; see
            # optolink.address_step_bytes().
            "mapping_type": dp.get("mapping_type"),
            "fc_read": dp.get("fc_read"),
            "fc_write": dp.get("fc_write"),
        }
    return schedules


def generate_profile(
    device_id: int,
    db_path: str,
    culture: str,
    probed_values: dict[int, int],
    enabled_tiers: set[str] | None = None,
    reachable_fc: set[str] | None = None,
) -> dict[str, Any]:
    """The entity set for one installation: what the catalog says, minus what the rules hide.

    `reachable_fc` are the catalog FCRead/FCWrite values this link has a telegram for (see
    optolink.reachable_function_codes). A datapoint that cannot be read is left out entirely,
    and one that cannot be written becomes a reading rather than a control that always fails.
    """
    hidden_event_type_ids, hidden_group_ids = evaluate_rules(
        device_id, probed_values, db_path, culture
    )
    with closing(get_db_connection(db_path)) as conn:
        inputs = _load_profile_inputs(
            conn,
            device_id,
            culture,
            hidden_event_type_ids,
            hidden_group_ids,
            # Tiers switched on in the options, on top of the always-on base set. Defaults to
            # nothing extra rather than to a list of everyday tiers: the base set is chosen from the
            # controller's own menu tree, not from tiers, so falling back to a tier list here
            # would silently re-enable a couple of hundred entities the user did not ask for.
            enabled_tiers if enabled_tiers is not None else set(),
            reachable_fc,
        )
        profile: dict[str, Any] = {
            **{platform: [] for platform in _ENTITY_PLATFORMS},
            "device_name": inputs.device_name,
            "model": inputs.model,
            "circuits": inputs.circuits,
            "clock_dst": inputs.clock_dst,
        }
        _place_all(inputs, profile)
        profile["commands"] = _commands(inputs)
        profile["not_shown"] = _settings_not_shown(inputs, profile)
        profile["circuits"] = _active_circuits(profile, inputs)
        profile["schedules"] = _schedules(conn, culture, inputs, profile["circuits"])
        profile["holidays"] = _holidays(profile)
        return profile


def _place_all(inputs: _ProfileInputs, profile: dict[str, Any]) -> None:
    for dp in inputs.datapoints:
        _place_datapoint(dp, inputs, profile)
    _drop_unlisted_repeats(profile)
    _dedupe_ids(profile)
    _disambiguate_names(profile)


def _commands(inputs: _ProfileInputs) -> list[dict[str, Any]]:
    """The controller's one-shot commands: resets to the delivered state, a restart, counters
    set back.

    A command is a datapoint the catalog gives fixed bytes to send. It is no value and becomes
    no entity; it is offered where it can be asked about first. The display rules and the
    link's telegrams apply as they do to a setting.
    """
    commands = []
    for dp in inputs.datapoints:
        data = dp.get("command_data")
        if data is None or not _reachable(
            dp.get("fc_write") or "undefined", inputs, known_only=True
        ):
            continue
        et_id = dp["id"]
        g_ids = inputs.group_ids_by_et.get(et_id, [])
        circuit = _circuit_of(dp, inputs)
        if (
            et_id in inputs.hidden_event_type_ids
            or (circuit and circuit in inputs.hidden_circuits)
            or (g_ids and all(gid in inputs.hidden_group_ids for gid in g_ids))
        ):
            continue
        commands.append(
            {
                "id": _slug(dp["name"]),
                "name": dp.get("pretty_name") or dp["name"],
                "address": dp["address"],
                "fc_write": dp["fc_write"],
                "data": data,
            }
        )
    return sorted(commands, key=lambda c: (c["name"], c["id"]))


def _settings_not_shown(
    inputs: _ProfileInputs, profile: dict[str, Any]
) -> dict[str, list[dict[str, Any]]]:
    """The settings the display rules hide, placed as they would be without the rules.

    They become no entities. A save of the controller's settings holds them all the same: a
    rule hides by what is fitted and switched on now, the controller keeps the value either
    way, and a setting that is hidden today is shown again once the one it hangs on changes
    -- after a reset, or on a replaced board.
    """
    unhidden = replace(
        inputs,
        hidden_circuits=set(),
        hidden_event_type_ids=set(),
        hidden_group_ids=set(),
    )
    everything: dict[str, Any] = {platform: [] for platform in _ENTITY_PLATFORMS}
    _place_all(unhidden, everything)
    shown = {e["id"] for e in _entries(profile)}
    return {
        platform: [e for e in everything[platform] if e["id"] not in shown]
        for platform in ("numbers", "selects", "switches", "dates")
    }


def _holidays(profile: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Each circuit's holiday as its first and last day, where the catalog shows one.

    Every date a controller lets you set is a holiday's departure or return day, and a circuit
    that has a holiday has exactly those two -- the departure first in memory, the return
    after it, across every controller in the catalog. So two dates in one circuit are its
    holiday, in address order. Any other count (one alone, or several with no circuit to tell
    them apart) is left unpaired: the dates stay settable, but nothing claims to know which
    is which.
    """
    by_circuit: dict[str, list[dict[str, Any]]] = {}
    for item in profile.get("dates", []):
        if item.get("circuit"):
            by_circuit.setdefault(item["circuit"], []).append(item)
    holidays = {}
    for circuit, items in by_circuit.items():
        if len(items) != 2:
            continue
        first, last = sorted(
            items,
            key=lambda i: (int(str(i["address"]), 0), i.get("byte_position", 0)),
        )
        holidays[circuit] = {"start": first["id"], "end": last["id"]}
    return holidays
