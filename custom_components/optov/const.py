"""Constants for OptoV integration."""

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform

DOMAIN = "optov"

CONF_HOST = "host"
CONF_PORT = "port"
CONF_ENCRYPTION_KEY = "encryption_key"
CONF_DEVICE = "device"
CONF_INSTANCE = "instance"
CONF_PROXY_NAME = "proxy_name"
CONF_CATALOG = "catalog"
CONF_SCAN_INTERVAL = "scan_interval"
CONF_LANGUAGE = "language"
CONF_ENABLE_DIAGNOSTICS = "enable_diagnostics"
CONF_ENABLE_COMMISSIONING = "enable_commissioning"
CONF_ENABLE_CODING2 = "enable_coding2"
CONF_ENABLE_EXPERT = "enable_expert"
CONF_SYNC_CLOCK = "sync_clock"
# The custom entities file of the controller, recorded so removing the entry can delete it.
CONF_CUSTOM_FILE = "custom_file"

DEFAULT_PORT = 6053
# Preset, not fixed -- adjustable in the integration options. 15 s matches the cadence the
# fast-moving process values want; everything slower is spread out by the scheduler, which
# sizes each cycle from measured bus time rather than from this number.
DEFAULT_SCAN_INTERVAL = 15
DEFAULT_LANGUAGE = "de"
# Off by default: the base entity set already covers what the controller shows on its own
# overview and operation menus. Diagnostics, commissioning and coding are for a debugging
# session -- switch one on, look at it, switch it off again.
DEFAULT_ENABLE_DIAGNOSTICS = False
DEFAULT_ENABLE_COMMISSIONING = False
DEFAULT_ENABLE_CODING2 = False
DEFAULT_ENABLE_EXPERT = False
# On by default: a controller clock that has drifted silently shifts every weekly programme.
DEFAULT_SYNC_CLOCK = True

PLATFORMS = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SWITCH,
    Platform.DATE,
    Platform.EVENT,
    Platform.CLIMATE,
    Platform.WATER_HEATER,
]


def option(entry: ConfigEntry, key: str, default: Any) -> Any:
    """A setting of an entry, from its options or from the data of an entry made before that
    setting moved there."""
    return entry.options.get(key, entry.data.get(key, default))


# Where the version of the dashboard cards being served is kept: the stamp in their URL. The
# sensors the cards read publish it, so a card still running an older copy can tell.
CARD_VERSION_KEY = f"{DOMAIN}_card_version"

# Set in an entity's registry options once its enabled state has been changed by hand. Such
# an entity is the user's to switch: nothing here enables or disables it again.
MANUAL_OPTION = "manual"
