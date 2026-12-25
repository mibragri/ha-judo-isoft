"""Constants for the JUDO integration."""

DOMAIN = "judo"
DEFAULT_USERNAME = "admin"
DEFAULT_PASSWORD = "Connectivity"
DEFAULT_SCAN_INTERVAL = 300  # seconds
MIN_API_GAP = 11.0  # seconds between API calls (firmware rate-limit)
REQUEST_TIMEOUT = 15  # seconds

# Plausibility of counters that feed long-term statistics (see daily.py): the
# most a counter can gain per second. 6 m³/h is far above what a household
# softener passes; a regeneration takes longer than ten minutes.
MAX_WATER_L_PER_S = 6000 / 3600
MAX_REGENERATIONS_PER_S = 1 / 600

# Optional cloud relay (myjudo.eu). Used to surface live values that the
# local connectivity-module API does not expose (live flow, battery backup,
# regeneration count). Disabled unless the user provides credentials.
CONF_CLOUD_USER = "cloud_user"
CONF_CLOUD_PASSWORD = "cloud_password"
# Option: the real commissioning date, because the device's own date is not reliable.
CONF_COMMISSIONING_DATE = "commissioning_date"
# Entry data: the model name the config flow read, so a new device is named
# before the module answers again.
CONF_MODEL = "model"
CLOUD_BASE_URL = "https://www.myjudo.eu"
# While the cloud keeps answering with errors, log in again at most this often.
CLOUD_RELOGIN_BACKOFF_S = 1800
# States of the cloud status sensor (see cloud._parse_state).
STATUS_OPTIONS = ["normal", "regenerating", "valve_locked", "leakage_protection"]

# REST registers (hex strings without leading 0x)
REG_DEVICE_TYPE = "FF00"
REG_DEVICE_NUMBER = "0600"
REG_SW_VERSION = "0100"
REG_INSTALLATION_DATE = "0E00"
REG_OPERATING_HOURS = "2500"
REG_TARGET_HARDNESS = "5100"
REG_SALT_LEVEL = "5600"
REG_TOTAL_WATER = "2800"
REG_SOFT_WATER = "2900"

REG_REGENERATION_START = "350000"
REG_LEAKAGE_CLOSE = "3C00"  # close valve = leakage protection active (VALVE_TYPES)
REG_LEAKAGE_OPEN = "3D00"  # open valve = leakage protection inactive
REG_VACATION_MODE_ON = "4100"
REG_VACATION_MODE_OFF = "4200"
REG_SALT_WARNING_DAYS = "5700"
REG_SERVICE_CONTACT = "5800"

# Water softeners (FF00 value -> model name). Only these are read: the meaning of
# a command depends on the device type, and on other units reading one of the
# softener commands runs an action. On the ZEWA / PROM-i-SAFE and the i-fill,
# 5100 closes the valve; on the ZEWA / PROM-i-SAFE, 5700 starts the vacation mode.
# Names from OStrama/judo_rest_api, 0x49, 0x69 and 0x6E from JUDO's command lists
# (https://judo.eu, "JUDO REST API"). Add a type here only if it is a softener.
SOFTENER_TYPES = {
    0x32: "i-soft",
    0x33: "i-soft SAFE+",
    0x34: "Softwell P",
    0x35: "Softwell S",
    0x36: "Softwell K",
    0x37: "i-soft TGA",
    0x38: "QuickSoft M",
    0x39: "QuickSoft P",
    0x42: "i-soft K SAFE+",
    0x43: "i-soft K",
    0x46: "QuickSoft CD",
    0x47: "Softwell KP",
    0x48: "Softwell KS",
    0x49: "i-soft K SAFE+",
    0x4A: "OptiLine E",
    0x4B: "i-soft Pro S",
    0x4C: "i-soft Pro L",
    0x4D: "QuickSoft MP",
    0x4E: "i-soft C SAFE",
    0x4F: "i-soft C",
    0x50: "i-soft K",
    0x51: "i-soft K SAFE+",
    0x52: "Softwell KP",
    0x53: "i-soft",
    0x54: "i-soft K",
    0x55: "i-soft TGA",
    0x56: "i-soft SAFE",
    0x57: "i-soft SAFE+",
    0x58: "i-soft Pro",
    0x59: "Softwell P",
    0x5A: "Softwell K",
    0x5B: "QuickSoft M",
    0x5C: "QuickSoft P",
    0x61: "QuickSoft CD",
    0x62: "Softwell KP",
    0x63: "Softwell S",
    0x64: "Softwell KS",
    0x65: "OptiLine Z",
    0x66: "OptiLine E",
    0x67: "i-soft K SAFE+",
    0x69: "i-soft Pro XL 140",
    0x6A: "Aqua Tenera E",
    0x6B: "Aqua Tenera D",
    0x6E: "i-soft Pro XL 70",
}

# Softeners with a shut-off valve: here REG_LEAKAGE_CLOSE stops the water. On an
# i-soft or i-soft K it only sets the leakage alarm, the Softwell does not know
# it. From JUDO's command lists, except 0x4E, 0x51 and 0x56, which are named SAFE.
VALVE_TYPES = frozenset(
    {
        *(0x33, 0x42, 0x49, 0x4E, 0x51, 0x56, 0x57, 0x67),  # i-soft (K, C) SAFE(+)
        *(0x4B, 0x4C, 0x58, 0x69, 0x6E),  # i-soft Pro
    }
)
VALVE_MODELS = frozenset(SOFTENER_TYPES[code] for code in VALVE_TYPES)

# Units that are no softener, or for which that is not known. Their names are
# only used to say why the integration does not read them.
OTHER_TYPES = {
    0x3C: "i-fill",
    0x3D: "i-dos eco",
    0x41: "i-dos eco",
    0x44: "ZEWA / PROM-i-SAFE",
    0x5D: "ScanSoft M",
    0x5E: "ScanSoft P",
    0x5F: "FineSky WHS C",
    0x60: "FineSky WHS P",
    0x68: "ZEWA / PROM-i-SAFE",
}

DEVICE_TYPES = SOFTENER_TYPES | OTHER_TYPES
