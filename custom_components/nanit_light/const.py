"""Constants for the Nanit Light integration."""

from homeassistant.const import Platform

DOMAIN = "nanit_light"
PLATFORMS: list[Platform] = [Platform.LIGHT]

CONF_EMAIL = "email"
CONF_PASSWORD = "password"
CONF_CAMERA_UID = "camera_uid"
CONF_BABY_UID = "baby_uid"
CONF_ACCESS_TOKEN = "access_token"
CONF_REFRESH_TOKEN = "refresh_token"

DEFAULT_NAME = "Nanit Nightlight"
DEFAULT_BRIGHTNESS_PCT = 23
