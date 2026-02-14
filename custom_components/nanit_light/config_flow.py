"""Config flow for Nanit Light integration."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResult

from .api import NanitApiClient, NanitCameraResolutionError, NanitError, NanitMfaEnforced, NanitMfaRequired
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_BABY_UID,
    CONF_CAMERA_UID,
    CONF_EMAIL,
    CONF_PASSWORD,
    CONF_REFRESH_TOKEN,
    DEFAULT_NAME,
    DOMAIN,
)


class NanitLightConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle Nanit Light config flow."""

    VERSION = 1

    _pending_user_input: dict[str, Any] | None
    _mfa_token: str | None
    _default_channel: str
    _reauth_entry: config_entries.ConfigEntry | None

    def __init__(self) -> None:
        self._pending_user_input = None
        self._mfa_token = None
        self._default_channel = "sms"
        self._reauth_entry = None

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Handle initial user step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            email = str(user_input[CONF_EMAIL]).strip().lower()
            await self.async_set_unique_id(email)
            self._abort_if_unique_id_configured()

            result = await self._async_attempt_login(user_input)
            if result["type"] == "create":
                return self.async_create_entry(title=DEFAULT_NAME, data=result["data"])
            if result["type"] == "mfa":
                return await self.async_step_mfa()
            errors["base"] = result["error"]

        schema = vol.Schema(
            {
                vol.Required(CONF_EMAIL): str,
                vol.Required(CONF_PASSWORD): str,
                vol.Optional(CONF_CAMERA_UID): str,
                vol.Optional(CONF_BABY_UID): str,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_mfa(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Handle MFA code submission."""
        if not self._pending_user_input or not self._mfa_token:
            return self.async_abort(reason="unknown")

        errors: dict[str, str] = {}
        if user_input is not None:
            payload = dict(self._pending_user_input)
            payload["mfa_token"] = self._mfa_token
            payload["mfa_code"] = str(user_input["mfa_code"])
            payload["channel"] = str(user_input["channel"])

            result = await self._async_attempt_login(payload)
            if result["type"] == "create":
                if self._reauth_entry:
                    self.hass.config_entries.async_update_entry(self._reauth_entry, data=result["data"])
                    await self.hass.config_entries.async_reload(self._reauth_entry.entry_id)
                    return self.async_abort(reason="reauth_successful")
                return self.async_create_entry(title=DEFAULT_NAME, data=result["data"])
            errors["base"] = result["error"]

        schema = vol.Schema(
            {
                vol.Required("mfa_code"): str,
                vol.Required("channel", default=self._default_channel): vol.In(["sms", "email"]),
            }
        )
        return self.async_show_form(step_id="mfa", data_schema=schema, errors=errors)

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> FlowResult:
        """Start reauth flow."""
        self._reauth_entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        if self._reauth_entry is None:
            return self.async_abort(reason="unknown")
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Handle password reauth step."""
        if self._reauth_entry is None:
            return self.async_abort(reason="unknown")

        errors: dict[str, str] = {}
        if user_input is not None:
            payload = {
                CONF_EMAIL: self._reauth_entry.data.get(CONF_EMAIL, ""),
                CONF_PASSWORD: user_input[CONF_PASSWORD],
                CONF_CAMERA_UID: self._reauth_entry.data.get(CONF_CAMERA_UID, ""),
                CONF_BABY_UID: self._reauth_entry.data.get(CONF_BABY_UID, ""),
            }
            result = await self._async_attempt_login(payload)
            if result["type"] == "create":
                self.hass.config_entries.async_update_entry(self._reauth_entry, data=result["data"])
                await self.hass.config_entries.async_reload(self._reauth_entry.entry_id)
                return self.async_abort(reason="reauth_successful")
            if result["type"] == "mfa":
                return await self.async_step_mfa()
            errors["base"] = result["error"]

        schema = vol.Schema({vol.Required(CONF_PASSWORD): str})
        return self.async_show_form(step_id="reauth_confirm", data_schema=schema, errors=errors)

    async def _async_attempt_login(self, user_input: dict[str, Any]) -> dict[str, Any]:
        client = NanitApiClient()
        email = str(user_input[CONF_EMAIL]).strip()
        password = str(user_input[CONF_PASSWORD])
        camera_uid = str(user_input.get(CONF_CAMERA_UID, "")).strip() or None
        baby_uid = str(user_input.get(CONF_BABY_UID, "")).strip() or None
        mfa_token = str(user_input.get("mfa_token", "")).strip() or None
        mfa_code = str(user_input.get("mfa_code", "")).strip() or None
        channel = str(user_input.get("channel", "")).strip() or None

        try:
            session = await self.hass.async_add_executor_job(
                lambda: client.login(
                    email,
                    password,
                    mfa_token=mfa_token,
                    mfa_code=mfa_code,
                    channel=channel,
                )
            )
            resolved_camera_uid = await self.hass.async_add_executor_job(
                lambda: client.resolve_camera_uid(
                    session.access_token,
                    camera_uid=camera_uid,
                    baby_uid=baby_uid,
                )
            )
        except NanitMfaRequired as exc:
            self._pending_user_input = user_input
            self._mfa_token = exc.challenge.mfa_token
            self._default_channel = exc.challenge.channel
            return {"type": "mfa"}
        except NanitMfaEnforced:
            return {"type": "error", "error": "mfa_enforced"}
        except NanitCameraResolutionError:
            return {"type": "error", "error": "camera_required"}
        except NanitError:
            return {"type": "error", "error": "cannot_connect"}

        data = {
            CONF_EMAIL: email,
            CONF_PASSWORD: password,
            CONF_CAMERA_UID: resolved_camera_uid,
            CONF_BABY_UID: baby_uid or "",
            CONF_ACCESS_TOKEN: session.access_token,
            CONF_REFRESH_TOKEN: session.refresh_token or "",
        }
        return {"type": "create", "data": data}
