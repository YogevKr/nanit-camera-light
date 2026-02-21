"""Nanit API client used by Home Assistant integration."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Iterator
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import websocket

API_BASE_URL = "https://api.nanit.com"
REMOTE_SOCKET_URL_TEMPLATE = "wss://api.nanit.com/focus/cameras/{camera_uid}/user_connect"

LOGIN_HEADERS = {
    "nanit-api-version": "2",
    "Nanit-No-Authenticator": "1",
}
TOKEN_REFRESH_HEADERS = {
    "nanit-api-version": "1",
    "Request-Timeout": "5",
    "Nanit-No-Authenticator": "1",
}

# Protobuf enums and field numbers from app decompile.
MESSAGE_TYPE_REQUEST = 1
MESSAGE_TYPE_RESPONSE = 2
MESSAGE_REQUEST_FIELD = 2
MESSAGE_RESPONSE_FIELD = 3
REQUEST_TYPE_GET_SETTINGS = 4
REQUEST_TYPE_PUT_SETTINGS = 5
REQUEST_TYPE_GET_CONTROL = 6
REQUEST_TYPE_PUT_CONTROL = 7
REQUEST_CONTROL_FIELD = 15
REQUEST_SETTINGS_FIELD = 5
REQUEST_GET_SETTINGS_FIELD = 6
REQUEST_GET_CONTROL_FIELD = 17
GET_SETTINGS_ALL_FIELD = 1
GET_SETTINGS_NIGHTLIGHT_BRIGHTNESS_FIELD = 22
GET_CONTROL_NIGHTLIGHT_FIELD = 2
GET_CONTROL_NIGHTLIGHT_TIMEOUT_FIELD = 4
RESPONSE_REQUEST_ID_FIELD = 1
RESPONSE_TYPE_FIELD = 2
RESPONSE_STATUS_CODE_FIELD = 3
RESPONSE_SETTINGS_FIELD = 6
RESPONSE_CONTROL_FIELD = 13
CONTROL_NIGHTLIGHT_FIELD = 3
CONTROL_NIGHTLIGHT_TIMEOUT_FIELD = 6
SETTINGS_NIGHTLIGHT_BRIGHTNESS_FIELD = 24


class NanitError(RuntimeError):
    """Base integration error."""


class ApiHttpError(NanitError):
    """HTTP error with parsed payload (when available)."""

    def __init__(
        self,
        status_code: int,
        method: str,
        path: str,
        detail: str,
        payload: Any | None,
    ) -> None:
        self.status_code = status_code
        self.method = method
        self.path = path
        self.detail = detail
        self.payload = payload
        super().__init__(f"HTTP {status_code} on {method} {path}: {detail}")


class NanitUnauthorized(ApiHttpError):
    """401 unauthorized."""

    def __init__(self, method: str, path: str, detail: str, payload: Any | None) -> None:
        super().__init__(401, method, path, detail, payload)


class NanitCameraResolutionError(NanitError):
    """Could not determine camera UID from account state."""


@dataclass(frozen=True)
class AuthSession:
    access_token: str
    refresh_token: str | None = None


@dataclass(frozen=True)
class CameraTarget:
    baby_uid: str
    baby_name: str
    camera_uid: str


@dataclass(frozen=True)
class NightlightState:
    is_on: bool
    brightness_pct: int


@dataclass(frozen=True)
class MfaChallenge:
    mfa_token: str
    channel: str
    phone_suffix: str | None = None


class NanitMfaRequired(NanitError):
    """Login requires MFA code."""

    def __init__(self, challenge: MfaChallenge) -> None:
        self.challenge = challenge
        suffix = f" ending with {challenge.phone_suffix}" if challenge.phone_suffix else ""
        super().__init__(f"MFA required ({challenge.channel}{suffix})")


class NanitMfaEnforced(NanitError):
    """Account requires MFA enrollment."""

    def __init__(self, enrollment_token: str) -> None:
        self.enrollment_token = enrollment_token
        super().__init__("MFA enrollment is enforced for this account")


def _encode_varint(value: int) -> bytes:
    if value < 0:
        raise ValueError("protobuf varint must be >= 0")
    out = bytearray()
    while value > 0x7F:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _field_varint(field_number: int, value: int) -> bytes:
    key = (field_number << 3) | 0
    return _encode_varint(key) + _encode_varint(value)


def _field_bytes(field_number: int, payload: bytes) -> bytes:
    key = (field_number << 3) | 2
    return _encode_varint(key) + _encode_varint(len(payload)) + payload


def _build_request(request_id: int, request_type: int, body_field_number: int, body: bytes) -> bytes:
    request = bytearray()
    request += _field_varint(1, request_id)
    request += _field_varint(2, request_type)
    request += _field_bytes(body_field_number, body)
    return bytes(request)


def _wrap_message(request_payload: bytes) -> bytes:
    message = bytearray()
    message += _field_varint(1, MESSAGE_TYPE_REQUEST)
    message += _field_bytes(MESSAGE_REQUEST_FIELD, request_payload)
    return bytes(message)


def build_turn_on_payload(request_id: int, timeout_seconds: int) -> bytes:
    control = _field_varint(CONTROL_NIGHTLIGHT_FIELD, 1) + _field_varint(
        CONTROL_NIGHTLIGHT_TIMEOUT_FIELD, timeout_seconds
    )
    request = _build_request(
        request_id=request_id,
        request_type=REQUEST_TYPE_PUT_CONTROL,
        body_field_number=REQUEST_CONTROL_FIELD,
        body=control,
    )
    return _wrap_message(request)


def build_turn_off_payload(request_id: int) -> bytes:
    control = _field_varint(CONTROL_NIGHTLIGHT_FIELD, 0)
    request = _build_request(
        request_id=request_id,
        request_type=REQUEST_TYPE_PUT_CONTROL,
        body_field_number=REQUEST_CONTROL_FIELD,
        body=control,
    )
    return _wrap_message(request)


def build_set_brightness_payload(request_id: int, brightness_pct: int) -> bytes:
    settings = _field_varint(SETTINGS_NIGHTLIGHT_BRIGHTNESS_FIELD, brightness_pct)
    request = _build_request(
        request_id=request_id,
        request_type=REQUEST_TYPE_PUT_SETTINGS,
        body_field_number=REQUEST_SETTINGS_FIELD,
        body=settings,
    )
    return _wrap_message(request)


def build_get_control_payload(request_id: int) -> bytes:
    get_control = _field_varint(GET_CONTROL_NIGHTLIGHT_FIELD, 1) + _field_varint(
        GET_CONTROL_NIGHTLIGHT_TIMEOUT_FIELD, 1
    )
    request = _build_request(
        request_id=request_id,
        request_type=REQUEST_TYPE_GET_CONTROL,
        body_field_number=REQUEST_GET_CONTROL_FIELD,
        body=get_control,
    )
    return _wrap_message(request)


def build_get_settings_payload(request_id: int) -> bytes:
    get_settings = _field_varint(GET_SETTINGS_ALL_FIELD, 1) + _field_varint(
        GET_SETTINGS_NIGHTLIGHT_BRIGHTNESS_FIELD, 1
    )
    request = _build_request(
        request_id=request_id,
        request_type=REQUEST_TYPE_GET_SETTINGS,
        body_field_number=REQUEST_GET_SETTINGS_FIELD,
        body=get_settings,
    )
    return _wrap_message(request)


def _decode_varint(payload: bytes, offset: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while offset < len(payload):
        current = payload[offset]
        value |= (current & 0x7F) << shift
        offset += 1
        if not (current & 0x80):
            return value, offset
        shift += 7
        if shift >= 64:
            raise NanitError("invalid protobuf varint")
    raise NanitError("truncated protobuf varint")


def _iter_fields(payload: bytes) -> Iterator[tuple[int, int, int | bytes]]:
    offset = 0
    while offset < len(payload):
        key, offset = _decode_varint(payload, offset)
        field_number = key >> 3
        wire_type = key & 0x07
        if wire_type == 0:
            value, offset = _decode_varint(payload, offset)
            yield field_number, wire_type, value
            continue
        if wire_type == 1:
            next_offset = offset + 8
            if next_offset > len(payload):
                raise NanitError("truncated protobuf fixed64 field")
            yield field_number, wire_type, payload[offset:next_offset]
            offset = next_offset
            continue
        if wire_type == 2:
            length, offset = _decode_varint(payload, offset)
            next_offset = offset + length
            if next_offset > len(payload):
                raise NanitError("truncated protobuf bytes field")
            yield field_number, wire_type, payload[offset:next_offset]
            offset = next_offset
            continue
        if wire_type == 5:
            next_offset = offset + 4
            if next_offset > len(payload):
                raise NanitError("truncated protobuf fixed32 field")
            yield field_number, wire_type, payload[offset:next_offset]
            offset = next_offset
            continue
        raise NanitError(f"unsupported protobuf wire type: {wire_type}")


def _parse_control_state(payload: bytes) -> bool | None:
    for field_number, wire_type, value in _iter_fields(payload):
        if (
            field_number == CONTROL_NIGHTLIGHT_FIELD
            and wire_type == 0
            and isinstance(value, int)
        ):
            return value == 1
    return None


def _parse_brightness_pct(payload: bytes) -> int | None:
    for field_number, wire_type, value in _iter_fields(payload):
        if (
            field_number == SETTINGS_NIGHTLIGHT_BRIGHTNESS_FIELD
            and wire_type == 0
            and isinstance(value, int)
        ):
            return max(0, min(100, value))
    return None


@dataclass(frozen=True)
class _ParsedWsResponse:
    request_id: int | None
    response_type: int | None
    status_code: int | None
    is_on: bool | None
    brightness_pct: int | None


def _parse_ws_response(frame: bytes) -> _ParsedWsResponse | None:
    message_type: int | None = None
    response_payload: bytes | None = None
    for field_number, wire_type, value in _iter_fields(frame):
        if field_number == 1 and wire_type == 0 and isinstance(value, int):
            message_type = value
        elif (
            field_number == MESSAGE_RESPONSE_FIELD
            and wire_type == 2
            and isinstance(value, bytes)
        ):
            response_payload = value

    if message_type != MESSAGE_TYPE_RESPONSE or response_payload is None:
        return None

    request_id: int | None = None
    response_type: int | None = None
    status_code: int | None = None
    is_on: bool | None = None
    brightness_pct: int | None = None

    for field_number, wire_type, value in _iter_fields(response_payload):
        if (
            field_number == RESPONSE_REQUEST_ID_FIELD
            and wire_type == 0
            and isinstance(value, int)
        ):
            request_id = value
        elif field_number == RESPONSE_TYPE_FIELD and wire_type == 0 and isinstance(value, int):
            response_type = value
        elif (
            field_number == RESPONSE_STATUS_CODE_FIELD
            and wire_type == 0
            and isinstance(value, int)
        ):
            status_code = value
        elif field_number == RESPONSE_CONTROL_FIELD and wire_type == 2 and isinstance(value, bytes):
            is_on = _parse_control_state(value)
        elif field_number == RESPONSE_SETTINGS_FIELD and wire_type == 2 and isinstance(value, bytes):
            brightness_pct = _parse_brightness_pct(value)

    return _ParsedWsResponse(
        request_id=request_id,
        response_type=response_type,
        status_code=status_code,
        is_on=is_on,
        brightness_pct=brightness_pct,
    )


class NanitApiClient:
    """Blocking Nanit API client (run via executor in HA)."""

    def _http_json(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        payload: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> Any:
        url = API_BASE_URL + path
        if query:
            query_str = urlencode({k: v for k, v in query.items() if v is not None})
            if query_str:
                url = f"{url}?{query_str}"

        headers = {
            "Accept": "application/json",
            "User-Agent": "homeassistant-nanit-light/0.1",
        }
        if extra_headers:
            headers.update(extra_headers)
        if token:
            headers["Authorization"] = f"token {token}"

        data: bytes | None = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")

        request = Request(url=url, method=method, headers=headers, data=data)
        try:
            with urlopen(request, timeout=20) as response:
                body = response.read()
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            parsed_payload: Any | None = None
            try:
                parsed_payload = json.loads(detail) if detail else None
            except json.JSONDecodeError:
                parsed_payload = None
            if exc.code == 401:
                raise NanitUnauthorized(method, path, detail, parsed_payload) from exc
            raise ApiHttpError(exc.code, method, path, detail, parsed_payload) from exc
        except URLError as exc:
            raise NanitError(f"network error on {method} {path}: {exc}") from exc

        if not body:
            return None
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise NanitError(f"invalid JSON from {method} {path}") from exc

    @staticmethod
    def _parse_auth_session(response: Any, source: str) -> AuthSession:
        if not isinstance(response, dict):
            raise NanitError(f"unexpected {source} response format")
        access_token = response.get("access_token")
        refresh_token = response.get("refresh_token")
        if not isinstance(access_token, str) or not access_token:
            raise NanitError(f"{source} response missing access_token")
        if isinstance(refresh_token, str) and refresh_token:
            return AuthSession(access_token=access_token, refresh_token=refresh_token)
        return AuthSession(access_token=access_token, refresh_token=None)

    @staticmethod
    def _parse_mfa_challenge(error: ApiHttpError) -> MfaChallenge | None:
        if error.status_code != 482 or not isinstance(error.payload, dict):
            return None
        mfa_token = error.payload.get("mfa_token")
        if not isinstance(mfa_token, str) or not mfa_token:
            return None
        channel = error.payload.get("channel")
        if not isinstance(channel, str) or not channel:
            channel = "sms"
        phone_suffix = error.payload.get("phone_suffix")
        if not isinstance(phone_suffix, str) or not phone_suffix:
            phone_suffix = None
        return MfaChallenge(mfa_token=mfa_token, channel=channel, phone_suffix=phone_suffix)

    @staticmethod
    def _parse_mfa_enforced_token(error: ApiHttpError) -> str | None:
        if error.status_code != 481 or not isinstance(error.payload, dict):
            return None
        token = error.payload.get("mfa_enrollment_token")
        if isinstance(token, str) and token:
            return token
        return None

    def login(
        self,
        email: str,
        password: str,
        *,
        mfa_token: str | None = None,
        mfa_code: str | None = None,
        channel: str | None = None,
    ) -> AuthSession:
        request_payload: dict[str, Any] = {
            "email": email,
            "password": password,
        }
        if mfa_token:
            request_payload["mfa_token"] = mfa_token
        if mfa_code:
            request_payload["mfa_code"] = mfa_code
        if channel:
            request_payload["channel"] = channel

        try:
            response = self._http_json(
                "POST",
                "/login",
                payload=request_payload,
                extra_headers=LOGIN_HEADERS,
            )
        except ApiHttpError as exc:
            challenge = self._parse_mfa_challenge(exc)
            if challenge:
                raise NanitMfaRequired(challenge) from exc
            enforced_token = self._parse_mfa_enforced_token(exc)
            if enforced_token:
                raise NanitMfaEnforced(enforced_token) from exc
            raise
        return self._parse_auth_session(response, "login")

    def resend_mfa_code(self, mfa_token: str) -> None:
        self._http_json("POST", "/mfa/resend", payload={"mfa_token": mfa_token})

    def refresh_session(self, refresh_token: str) -> AuthSession:
        response = self._http_json(
            "POST",
            "/tokens/refresh",
            payload={"refresh_token": refresh_token},
            extra_headers=TOKEN_REFRESH_HEADERS,
        )
        session = self._parse_auth_session(response, "token refresh")
        if session.refresh_token is None:
            return AuthSession(access_token=session.access_token, refresh_token=refresh_token)
        return session

    def list_camera_targets(self, token: str) -> list[CameraTarget]:
        response = self._http_json("GET", "/babies", token=token)
        if not isinstance(response, dict):
            raise NanitError("unexpected /babies response format")
        babies = response.get("babies")
        if not isinstance(babies, list):
            raise NanitError("unexpected /babies response: missing babies[]")

        targets: list[CameraTarget] = []
        for baby in babies:
            if not isinstance(baby, dict):
                continue
            camera = baby.get("camera")
            if not isinstance(camera, dict):
                continue
            camera_uid = camera.get("uid")
            baby_uid = baby.get("uid")
            baby_name = baby.get("name") if isinstance(baby.get("name"), str) else ""
            if isinstance(camera_uid, str) and isinstance(baby_uid, str):
                targets.append(
                    CameraTarget(
                        baby_uid=baby_uid,
                        baby_name=baby_name,
                        camera_uid=camera_uid,
                    )
                )
        return targets

    def resolve_camera_uid(
        self,
        token: str,
        *,
        camera_uid: str | None = None,
        baby_uid: str | None = None,
    ) -> str:
        if camera_uid:
            return camera_uid

        targets = self.list_camera_targets(token)
        if baby_uid:
            for target in targets:
                if target.baby_uid == baby_uid:
                    return target.camera_uid
            raise NanitCameraResolutionError(f"baby uid not found or has no camera: {baby_uid}")

        if not targets:
            raise NanitCameraResolutionError("no cameras found on account")
        if len(targets) > 1:
            lines = [
                "multiple babies found; set camera_uid in integration options:",
            ]
            for target in targets:
                name = target.baby_name or "<no-name>"
                lines.append(
                    f"baby_uid={target.baby_uid} name={name} camera_uid={target.camera_uid}"
                )
            raise NanitCameraResolutionError("\n".join(lines))
        return targets[0].camera_uid

    def _open_control_socket(
        self,
        token: str,
        camera_uid: str,
        *,
        timeout_seconds: int = 10,
    ) -> websocket.WebSocket:
        socket_url = REMOTE_SOCKET_URL_TEMPLATE.format(camera_uid=camera_uid)
        headers = [f"Authorization: token {token}"]
        try:
            return websocket.create_connection(socket_url, header=headers, timeout=timeout_seconds)
        except Exception as exc:  # noqa: BLE001
            status_code = getattr(exc, "status_code", None)
            if status_code == 401 or "401 Unauthorized" in str(exc):
                raise NanitUnauthorized("WS", socket_url, "websocket unauthorized (401)", None) from exc
            raise NanitError(f"failed to connect to websocket: {exc}") from exc

    def get_nightlight_state(
        self,
        token: str,
        camera_uid: str,
        *,
        request_id: int = 0,
        timeout_seconds: int = 10,
        max_frames: int = 24,
    ) -> NightlightState:
        base_request_id = request_id if request_id > 0 else 1
        control_request_id = base_request_id
        settings_request_id = base_request_id + 1
        ws = self._open_control_socket(token, camera_uid, timeout_seconds=timeout_seconds)
        try:
            ws.settimeout(timeout_seconds)
            ws.send(
                build_get_control_payload(request_id=control_request_id),
                opcode=websocket.ABNF.OPCODE_BINARY,
            )
            ws.send(
                build_get_settings_payload(request_id=settings_request_id),
                opcode=websocket.ABNF.OPCODE_BINARY,
            )

            is_on: bool | None = None
            brightness_pct: int | None = None
            for _ in range(max_frames):
                if is_on is not None and brightness_pct is not None:
                    break

                try:
                    frame = ws.recv()
                except websocket.WebSocketTimeoutException:
                    break
                except Exception as exc:  # noqa: BLE001
                    raise NanitError(f"failed to receive control message: {exc}") from exc

                if not isinstance(frame, (bytes, bytearray)):
                    continue

                response = _parse_ws_response(bytes(frame))
                if response is None:
                    continue

                if (
                    response.request_id == control_request_id
                    and response.response_type == REQUEST_TYPE_GET_CONTROL
                ):
                    if response.status_code not in (None, 200):
                        raise NanitError(f"GET_CONTROL failed with status {response.status_code}")
                    if response.is_on is not None:
                        is_on = response.is_on

                if (
                    response.request_id == settings_request_id
                    and response.response_type == REQUEST_TYPE_GET_SETTINGS
                ):
                    if response.status_code not in (None, 200):
                        raise NanitError(f"GET_SETTINGS failed with status {response.status_code}")
                    if response.brightness_pct is not None:
                        brightness_pct = response.brightness_pct

            if is_on is None or brightness_pct is None:
                raise NanitError("failed to fetch complete nightlight state")
            return NightlightState(is_on=is_on, brightness_pct=brightness_pct)
        finally:
            try:
                ws.close()
            except Exception:  # noqa: BLE001
                pass

    def _send_control_message(
        self,
        token: str,
        camera_uid: str,
        payload: bytes,
        *,
        timeout_seconds: int = 10,
    ) -> None:
        ws = self._open_control_socket(token, camera_uid, timeout_seconds=timeout_seconds)
        try:
            ws.send(payload, opcode=websocket.ABNF.OPCODE_BINARY)
        except Exception as exc:  # noqa: BLE001
            raise NanitError(f"failed to send control message: {exc}") from exc
        finally:
            try:
                ws.close()
            except Exception:  # noqa: BLE001
                pass

    def turn_on(
        self,
        token: str,
        camera_uid: str,
        *,
        timeout_seconds: int = 0,
        request_id: int = 0,
    ) -> None:
        payload = build_turn_on_payload(request_id=request_id, timeout_seconds=timeout_seconds)
        self._send_control_message(token, camera_uid, payload)

    def turn_off(self, token: str, camera_uid: str, *, request_id: int = 0) -> None:
        payload = build_turn_off_payload(request_id=request_id)
        self._send_control_message(token, camera_uid, payload)

    def set_brightness(
        self,
        token: str,
        camera_uid: str,
        brightness_pct: int,
        *,
        request_id: int = 0,
    ) -> None:
        if not (0 <= brightness_pct <= 100):
            raise NanitError("brightness_pct must be in range 0..100")
        payload = build_set_brightness_payload(request_id=request_id, brightness_pct=brightness_pct)
        self._send_control_message(token, camera_uid, payload)
