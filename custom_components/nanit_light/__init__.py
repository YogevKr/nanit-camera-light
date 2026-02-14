"""Nanit Light integration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady, HomeAssistantError

from .api import (
    NanitApiClient,
    NanitCameraResolutionError,
    NanitError,
    NanitMfaEnforced,
    NanitMfaRequired,
    NanitUnauthorized,
)
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_BABY_UID,
    CONF_CAMERA_UID,
    CONF_EMAIL,
    CONF_PASSWORD,
    CONF_REFRESH_TOKEN,
    DOMAIN,
    PLATFORMS,
)


@dataclass
class NanitRuntime:
    """Runtime state for one config entry."""

    client: NanitApiClient
    email: str
    password: str
    baby_uid: str | None
    camera_uid: str | None
    access_token: str | None
    refresh_token: str | None


def _merged_entry_data(entry: ConfigEntry, runtime: NanitRuntime) -> dict[str, str]:
    data = dict(entry.data)
    data[CONF_EMAIL] = runtime.email
    data[CONF_PASSWORD] = runtime.password
    data[CONF_ACCESS_TOKEN] = runtime.access_token or ""
    data[CONF_REFRESH_TOKEN] = runtime.refresh_token or ""
    if runtime.camera_uid:
        data[CONF_CAMERA_UID] = runtime.camera_uid
    if runtime.baby_uid:
        data[CONF_BABY_UID] = runtime.baby_uid
    return data


async def _async_persist_entry(hass: HomeAssistant, entry: ConfigEntry, runtime: NanitRuntime) -> None:
    hass.config_entries.async_update_entry(entry, data=_merged_entry_data(entry, runtime))


async def _async_refresh_or_login(
    hass: HomeAssistant,
    entry: ConfigEntry,
    runtime: NanitRuntime,
) -> None:
    if runtime.refresh_token:
        try:
            session = await hass.async_add_executor_job(
                runtime.client.refresh_session, runtime.refresh_token
            )
            runtime.access_token = session.access_token
            runtime.refresh_token = session.refresh_token
            await _async_persist_entry(hass, entry, runtime)
            return
        except NanitError:
            # Fall back to full login.
            pass

    try:
        session = await hass.async_add_executor_job(runtime.client.login, runtime.email, runtime.password)
    except NanitMfaRequired as exc:
        raise ConfigEntryAuthFailed(
            f"MFA required for account. Reconfigure integration and provide MFA code. {exc}"
        ) from exc
    except NanitMfaEnforced as exc:
        raise ConfigEntryAuthFailed(
            "MFA enrollment is enforced for this account. Complete enrollment in Nanit app first."
        ) from exc

    runtime.access_token = session.access_token
    runtime.refresh_token = session.refresh_token
    await _async_persist_entry(hass, entry, runtime)


async def _async_bootstrap_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    runtime: NanitRuntime,
) -> None:
    if not runtime.access_token:
        await _async_refresh_or_login(hass, entry, runtime)

    if not runtime.access_token:
        raise ConfigEntryNotReady("Could not establish Nanit access token")

    if not runtime.camera_uid:
        try:
            runtime.camera_uid = await hass.async_add_executor_job(
                lambda: runtime.client.resolve_camera_uid(
                    runtime.access_token or "",
                    camera_uid=None,
                    baby_uid=runtime.baby_uid,
                )
            )
        except NanitUnauthorized:
            await _async_refresh_or_login(hass, entry, runtime)
            runtime.camera_uid = await hass.async_add_executor_job(
                lambda: runtime.client.resolve_camera_uid(
                    runtime.access_token or "",
                    camera_uid=None,
                    baby_uid=runtime.baby_uid,
                )
            )
        except NanitCameraResolutionError as exc:
            raise ConfigEntryNotReady(str(exc)) from exc

        await _async_persist_entry(hass, entry, runtime)


async def async_run_authenticated(
    hass: HomeAssistant,
    entry: ConfigEntry,
    operation: Callable[[str], None],
) -> None:
    """Run a blocking token-based operation with one auth retry."""
    runtime: NanitRuntime = hass.data[DOMAIN][entry.entry_id]
    if not runtime.access_token:
        await _async_refresh_or_login(hass, entry, runtime)

    if not runtime.access_token:
        raise HomeAssistantError("Nanit auth unavailable")

    try:
        await hass.async_add_executor_job(operation, runtime.access_token)
        return
    except NanitUnauthorized:
        await _async_refresh_or_login(hass, entry, runtime)
        if not runtime.access_token:
            raise HomeAssistantError("Nanit auth refresh failed")
        await hass.async_add_executor_job(operation, runtime.access_token)
    except NanitError as exc:
        raise HomeAssistantError(str(exc)) from exc


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Nanit Light from a config entry."""
    runtime = NanitRuntime(
        client=NanitApiClient(),
        email=str(entry.data.get(CONF_EMAIL, "")),
        password=str(entry.data.get(CONF_PASSWORD, "")),
        baby_uid=str(entry.data.get(CONF_BABY_UID, "")) or None,
        camera_uid=str(entry.data.get(CONF_CAMERA_UID, "")) or None,
        access_token=str(entry.data.get(CONF_ACCESS_TOKEN, "")) or None,
        refresh_token=str(entry.data.get(CONF_REFRESH_TOKEN, "")) or None,
    )
    if not runtime.email or not runtime.password:
        raise ConfigEntryAuthFailed("Missing Nanit credentials")

    await _async_bootstrap_entry(hass, entry, runtime)
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = runtime
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    return unload_ok
