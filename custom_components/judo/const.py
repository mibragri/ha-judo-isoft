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
# States of the cloud status sensor (see cloud._status).
STATUS_OPTIONS = ["normal", "regenerating", "vacation", "valve_locked", "leakage_alarm"]

# Commands of the module's REST API (hex, without leading 0x). Which of them a unit
# understands depends on its type, see models.py.
REG_DEVICE_TYPE = "FF00"
REG_DEVICE_NUMBER = "0600"
REG_SOFTWARE_VERSION = "0100"
REG_INSTALLATION_DATE = "0E00"
REG_OPERATING_TIME = "2500"
REG_TARGET_HARDNESS = "5100"
REG_HARDNESS_UNIT = "2300"
REG_SALT = "5600"
REG_SALT_WARNING_DAYS = "5700"
REG_SERVICE_CONTACT = "5800"
REG_TOTAL_WATER = "2800"
REG_SOFT_WATER = "2900"

CMD_REGENERATION_START = "350000"
CMD_VALVE_CLOSE = "3C00"
# This also ends the vacation mode, for which there is no command of its own:
# JUDO's app sends the same one for both.
CMD_VALVE_OPEN = "3D00"
CMD_VACATION_START = "4100"  # in the variant (U1, U2, U3) set on the unit
