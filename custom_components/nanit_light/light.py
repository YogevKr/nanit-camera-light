"""Light platform for Nanit nightlight."""

from __future__ import annotations

import time
from typing import Any

from homeassistant.components.light import ATTR_BRIGHTNESS, ColorMode, LightEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import NanitRuntime, async_run_authenticated
from .const import DEFAULT_BRIGHTNESS_PCT, DOMAIN


def _pct_to_brightness(pct: int) -> int:
    return max(0, min(255, round(pct * 255 / 100)))


def _brightness_to_pct(brightness: int) -> int:
    return max(0, min(100, round(brightness * 100 / 255)))


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Nanit light entity from config entry."""
    runtime: NanitRuntime = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([NanitNightlightEntity(hass, entry, runtime)])


class NanitNightlightEntity(RestoreEntity, LightEntity):
    """Nanit nightlight entity."""

    _attr_has_entity_name = True
    _attr_name = "Nightlight"
    _attr_should_poll = True
    _attr_supported_color_modes = {ColorMode.BRIGHTNESS}
    _attr_color_mode = ColorMode.BRIGHTNESS

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, runtime: NanitRuntime) -> None:
        self.hass = hass
        self._entry = entry
        self._runtime = runtime
        self._is_on = False
        self._brightness_pct = DEFAULT_BRIGHTNESS_PCT
        self._attr_unique_id = f"{entry.entry_id}_nightlight"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Nanit Camera",
            manufacturer="Nanit",
            model="Nanit Nightlight",
        )

    @property
    def is_on(self) -> bool:
        return self._is_on

    @property
    def brightness(self) -> int:
        return _pct_to_brightness(self._brightness_pct)

    async def async_added_to_hass(self) -> None:
        """Restore optimistic state after restart."""
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is None:
            return
        self._is_on = last_state.state == STATE_ON
        last_brightness = last_state.attributes.get(ATTR_BRIGHTNESS)
        if isinstance(last_brightness, int):
            self._brightness_pct = _brightness_to_pct(last_brightness)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on nightlight."""
        if self._runtime.camera_uid is None:
            return

        request_id = int(time.time())
        target_brightness_pct: int | None = None
        if ATTR_BRIGHTNESS in kwargs:
            target_brightness_pct = _brightness_to_pct(int(kwargs[ATTR_BRIGHTNESS]))

        await async_run_authenticated(
            self.hass,
            self._entry,
            lambda token: self._runtime.client.turn_on(
                token,
                self._runtime.camera_uid,
                timeout_seconds=0,
                request_id=request_id,
            ),
        )
        self._is_on = True

        if target_brightness_pct is not None:
            try:
                await async_run_authenticated(
                    self.hass,
                    self._entry,
                    lambda token: self._runtime.client.set_brightness(
                        token,
                        self._runtime.camera_uid,
                        target_brightness_pct,
                        request_id=request_id,
                    ),
                )
                self._brightness_pct = target_brightness_pct
            except HomeAssistantError:
                self.async_write_ha_state()
                raise
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off nightlight."""
        if self._runtime.camera_uid is None:
            return

        request_id = int(time.time())
        await async_run_authenticated(
            self.hass,
            self._entry,
            lambda token: self._runtime.client.turn_off(
                token,
                self._runtime.camera_uid,
                request_id=request_id,
            ),
        )
        self._is_on = False
        self.async_write_ha_state()

    async def async_set_brightness_pct(self, pct: int) -> None:
        """Set brightness in 0..100."""
        if self._runtime.camera_uid is None:
            return

        request_id = int(time.time())
        await async_run_authenticated(
            self.hass,
            self._entry,
            lambda token: self._runtime.client.set_brightness(
                token,
                self._runtime.camera_uid,
                pct,
                request_id=request_id,
            ),
        )
        self._brightness_pct = pct
        self._is_on = True
        self.async_write_ha_state()

    async def async_set_level(self, **kwargs: Any) -> None:
        """Compat path for some older service calls."""
        if ATTR_BRIGHTNESS not in kwargs:
            return
        pct = _brightness_to_pct(int(kwargs[ATTR_BRIGHTNESS]))
        await self.async_set_brightness_pct(pct)

    async def async_update(self) -> None:
        """Refresh remote state from camera websocket."""
        if self._runtime.camera_uid is None:
            return

        request_id = int(time.time())
        state = await async_run_authenticated(
            self.hass,
            self._entry,
            lambda token: self._runtime.client.get_nightlight_state(
                token,
                self._runtime.camera_uid,
                request_id=request_id,
            ),
        )
        self._is_on = state.is_on
        self._brightness_pct = state.brightness_pct
