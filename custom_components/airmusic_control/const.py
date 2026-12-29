"""Constants for the AirMusic Control integration."""

DOMAIN = "airmusic_control"

CONF_MAX_VOLUME = "max_volume"
CONF_SCAN_INTERVAL = "scan_interval"
CONF_MIN_GAP = "request_gap"
CONF_LANGUAGE = "radio_language"
CONF_STATION_LOGOS = "station_logos"

DEFAULT_NAME = "AirMusic Radio"
DEFAULT_STATION_LOGOS = True
DEFAULT_MAX_VOLUME = 30
DEFAULT_SCAN_INTERVAL = 6  # seconds
DEFAULT_MIN_GAP = 0.15  # seconds between requests to the radio
# /init?language= also SETS the radio's language, so it is opt-in.
DEFAULT_LANGUAGE = "off"
LANGUAGES = {
    "off": "Off",
    "de": "Deutsch",
    "en": "English",
    "es": "Español",
    "fr": "Français",
    "it": "Italiano",
    "nl": "Nederlands",
    "pt": "Português",
}
