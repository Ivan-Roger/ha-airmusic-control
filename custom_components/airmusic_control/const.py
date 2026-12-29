"""Constants for the AirMusic Control integration."""

DOMAIN = "airmusic_control"

CONF_MAX_VOLUME = "max_volume"
CONF_SCAN_INTERVAL = "scan_interval"
CONF_MIN_GAP = "request_gap"

DEFAULT_NAME = "AirMusic Radio"
DEFAULT_MAX_VOLUME = 30
DEFAULT_SCAN_INTERVAL = 6  # seconds
DEFAULT_MIN_GAP = 0.15  # seconds between requests to the radio
