#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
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

# Nanit protobuf enum values (from apk decompile)
MESSAGE_TYPE_REQUEST = 1
REQUEST_TYPE_PUT_SETTINGS = 5
REQUEST_TYPE_PUT_CONTROL = 7


class CliError(RuntimeError):
    pass


class ApiHttpError(CliError):
    def __init__(self, status_code: int, method: str, path: str, detail: str, payload: Any | None) -> None:
        self.status_code = status_code
        self.method = method
        self.path = path
        self.detail = detail
        self.payload = payload
        super().__init__(f"HTTP {status_code} on {method} {path}: {detail}")


class UnauthorizedError(ApiHttpError):
    def __init__(self, method: str, path: str, detail: str, payload: Any | None) -> None:
        super().__init__(401, method, path, detail, payload)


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
class MfaChallenge:
    mfa_token: str
    channel: str
    phone_suffix: str | None = None


def default_token_cache_path() -> Path:
    return Path.home() / ".config" / "nanit-light" / "auth.json"


def encode_varint(value: int) -> bytes:
    if value < 0:
        raise ValueError("protobuf varint must be >= 0")
    out = bytearray()
    while value > 0x7F:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def field_varint(field_number: int, value: int) -> bytes:
    key = (field_number << 3) | 0
    return encode_varint(key) + encode_varint(value)


def field_bytes(field_number: int, payload: bytes) -> bytes:
    key = (field_number << 3) | 2
    return encode_varint(key) + encode_varint(len(payload)) + payload


def build_request(request_id: int, request_type: int, body_field_number: int, body: bytes) -> bytes:
    req = bytearray()
    req += field_varint(1, request_id)  # Request.id
    req += field_varint(2, request_type)  # Request.type (MessageType)
    req += field_bytes(body_field_number, body)
    return bytes(req)


def wrap_message(request_payload: bytes) -> bytes:
    message = bytearray()
    message += field_varint(1, MESSAGE_TYPE_REQUEST)  # Message.type = REQUEST
    message += field_bytes(2, request_payload)  # Message.request
    return bytes(message)


def build_turn_on_payload(request_id: int, timeout_seconds: int) -> bytes:
    # Control.nightLight = LIGHT_ON (field 3), Control.nightLightTimeout (field 6)
    control = field_varint(3, 1) + field_varint(6, timeout_seconds)
    request = build_request(
        request_id=request_id,
        request_type=REQUEST_TYPE_PUT_CONTROL,
        body_field_number=15,  # Request.control
        body=control,
    )
    return wrap_message(request)


def build_turn_off_payload(request_id: int) -> bytes:
    # Control.nightLight = LIGHT_OFF (field 3)
    control = field_varint(3, 0)
    request = build_request(
        request_id=request_id,
        request_type=REQUEST_TYPE_PUT_CONTROL,
        body_field_number=15,  # Request.control
        body=control,
    )
    return wrap_message(request)


def build_set_brightness_payload(request_id: int, brightness: int) -> bytes:
    # Settings.nightLightBr (field 24)
    settings = field_varint(24, brightness)
    request = build_request(
        request_id=request_id,
        request_type=REQUEST_TYPE_PUT_SETTINGS,
        body_field_number=5,  # Request.settings
        body=settings,
    )
    return wrap_message(request)


def http_json(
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
        "User-Agent": "nanit-light-cli/0.2",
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
            raise UnauthorizedError(method, path, detail, parsed_payload) from exc
        raise ApiHttpError(exc.code, method, path, detail, parsed_payload) from exc
    except URLError as exc:
        raise CliError(f"network error on {method} {path}: {exc}") from exc

    if not body:
        return None
    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise CliError(f"invalid JSON from {method} {path}") from exc


def parse_auth_session(response: Any, source: str) -> AuthSession:
    if not isinstance(response, dict):
        raise CliError(f"unexpected {source} response format")
    access_token = response.get("access_token")
    refresh_token = response.get("refresh_token")
    if not isinstance(access_token, str) or not access_token:
        raise CliError(f"{source} response missing access_token")
    if isinstance(refresh_token, str) and refresh_token:
        return AuthSession(access_token=access_token, refresh_token=refresh_token)
    return AuthSession(access_token=access_token, refresh_token=None)


def parse_mfa_challenge(error: ApiHttpError) -> MfaChallenge | None:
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


def parse_mfa_enforced_token(error: ApiHttpError) -> str | None:
    if error.status_code != 481 or not isinstance(error.payload, dict):
        return None
    token = error.payload.get("mfa_enrollment_token")
    if isinstance(token, str) and token:
        return token
    return None


def login(
    email: str,
    password: str,
    *,
    mfa_token: str | None = None,
    mfa_code: str | None = None,
    channel: str | None = None,
) -> AuthSession:
    payload: dict[str, Any] = {
        "email": email,
        "password": password,
    }
    if mfa_token:
        payload["mfa_token"] = mfa_token
    if mfa_code:
        payload["mfa_code"] = mfa_code
    if channel:
        payload["channel"] = channel
    response = http_json(
        "POST",
        "/login",
        payload=payload,
        extra_headers=LOGIN_HEADERS,
    )
    return parse_auth_session(response, "login")


def refresh_session(refresh_token: str) -> AuthSession:
    response = http_json(
        "POST",
        "/tokens/refresh",
        payload={"refresh_token": refresh_token},
        extra_headers=TOKEN_REFRESH_HEADERS,
    )
    session = parse_auth_session(response, "token refresh")
    if session.refresh_token is None:
        session = AuthSession(access_token=session.access_token, refresh_token=refresh_token)
    return session


def save_auth_cache(path: Path, session: AuthSession) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "access_token": session.access_token,
        "refresh_token": session.refresh_token,
    }
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload), encoding="utf-8")
    tmp_path.replace(path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def load_auth_cache(path: Path) -> AuthSession | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    access_token = data.get("access_token")
    refresh_token = data.get("refresh_token")
    if not isinstance(access_token, str) or not access_token:
        return None
    if isinstance(refresh_token, str) and refresh_token:
        return AuthSession(access_token=access_token, refresh_token=refresh_token)
    return AuthSession(access_token=access_token, refresh_token=None)


def resend_mfa_code(mfa_token: str) -> None:
    http_json("POST", "/mfa/resend", payload={"mfa_token": mfa_token})


def list_camera_targets(token: str) -> list[CameraTarget]:
    response = http_json("GET", "/babies", token=token)
    if not isinstance(response, dict):
        raise CliError("unexpected /babies response format")
    babies = response.get("babies")
    if not isinstance(babies, list):
        raise CliError("unexpected /babies response: missing babies[]")

    targets: list[CameraTarget] = []
    for baby in babies:
        if not isinstance(baby, dict):
            continue
        camera = baby.get("camera")
        if not isinstance(camera, dict):
            continue
        camera_uid = camera.get("uid")
        baby_uid = baby.get("uid")
        baby_name = baby.get("name") or ""
        if isinstance(camera_uid, str) and isinstance(baby_uid, str):
            targets.append(
                CameraTarget(
                    baby_uid=baby_uid,
                    baby_name=baby_name if isinstance(baby_name, str) else "",
                    camera_uid=camera_uid,
                )
            )
    return targets


def format_target(target: CameraTarget) -> str:
    label = target.baby_name or "<no-name>"
    return f"baby_uid={target.baby_uid} name={label} camera_uid={target.camera_uid}"


def resolve_camera_uid(token: str, camera_uid: str | None, baby_uid: str | None) -> str:
    if camera_uid:
        return camera_uid

    targets = list_camera_targets(token)
    if baby_uid:
        for target in targets:
            if target.baby_uid == baby_uid:
                return target.camera_uid
        raise CliError(f"baby uid not found or has no camera: {baby_uid}")

    if not targets:
        raise CliError("no cameras found on account")
    if len(targets) > 1:
        lines = ["multiple babies found; pass --baby-uid or --camera-uid, or run `nanit-light camera`:"]
        for target in targets:
            lines.append(f"  {format_target(target)}")
        raise CliError("\n".join(lines))
    return targets[0].camera_uid


def send_control_message(token: str, camera_uid: str, payload: bytes, timeout_seconds: int) -> None:
    socket_url = REMOTE_SOCKET_URL_TEMPLATE.format(camera_uid=camera_uid)
    headers = [f"Authorization: token {token}"]
    try:
        ws = websocket.create_connection(socket_url, header=headers, timeout=timeout_seconds)
    except Exception as exc:  # noqa: BLE001
        status_code = getattr(exc, "status_code", None)
        if status_code == 401 or "401 Unauthorized" in str(exc):
            raise UnauthorizedError("WS", socket_url, "websocket unauthorized (401)", None) from exc
        raise CliError(f"failed to connect to websocket: {exc}") from exc

    try:
        ws.send(payload, opcode=websocket.ABNF.OPCODE_BINARY)
    except Exception as exc:  # noqa: BLE001
        raise CliError(f"failed to send control message: {exc}") from exc
    finally:
        try:
            ws.close()
        except Exception:  # noqa: BLE001
            pass


def parse_args() -> argparse.Namespace:
    def add_global_options(target: argparse.ArgumentParser, *, suppress_defaults: bool = False) -> None:
        default_optional = argparse.SUPPRESS if suppress_defaults else None
        default_token_cache = argparse.SUPPRESS if suppress_defaults else str(default_token_cache_path())
        default_bool = argparse.SUPPRESS if suppress_defaults else True

        target.add_argument(
            "--token",
            default=default_optional,
            help="Nanit access token (Authorization: token <token>)",
        )
        target.add_argument("--email", default=default_optional, help="Nanit account email")
        target.add_argument("--password", default=default_optional, help="Nanit account password")
        target.add_argument(
            "--token-cache",
            default=default_token_cache,
            help=f"Token cache file (default: {default_token_cache_path()})",
        )
        target.add_argument(
            "--use-token-cache",
            action=argparse.BooleanOptionalAction,
            default=default_bool,
            help="Use token cache for control commands (default: true).",
        )
        target.add_argument(
            "--save-token",
            action=argparse.BooleanOptionalAction,
            default=default_bool,
            help="Save fresh tokens to token cache (default: true).",
        )
        target.add_argument(
            "--camera-uid",
            default=default_optional,
            help="Camera UID. If omitted, resolved from /babies",
        )
        target.add_argument("--baby-uid", default=default_optional, help="Baby UID to disambiguate camera")
        target.add_argument(
            "--request-id",
            type=int,
            default=default_optional,
            help="Override protobuf request id. Default: current unix timestamp seconds.",
        )
        target.add_argument(
            "--socket-timeout",
            type=int,
            default=(argparse.SUPPRESS if suppress_defaults else 10),
            help="Websocket timeout in seconds (default: 10).",
        )

    parser = argparse.ArgumentParser(
        prog="nanit-light",
        description="Control Nanit camera nightlight (on/off/brightness).",
    )
    add_global_options(parser)

    subparsers = parser.add_subparsers(dest="command", required=True)

    login_parser = subparsers.add_parser("login", help="Login and print access token")
    add_global_options(login_parser, suppress_defaults=True)
    login_parser.add_argument(
        "--json",
        action="store_true",
        help="Print JSON with access_token and refresh_token.",
    )
    login_parser.add_argument("--mfa-token", help="MFA challenge token from login error response.")
    login_parser.add_argument("--mfa-code", help="MFA code sent to sms/email.")
    login_parser.add_argument(
        "--channel",
        choices=["sms", "email"],
        help="MFA channel for --mfa-code (sms or email).",
    )
    login_parser.add_argument(
        "--prompt-mfa",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="If login returns MFA_REQUIRED, prompt for code and retry.",
    )

    mfa_resend_parser = subparsers.add_parser("mfa-resend", help="Resend MFA code using an MFA token")
    add_global_options(mfa_resend_parser, suppress_defaults=True)
    mfa_resend_parser.add_argument("--mfa-token", required=True, help="MFA token from a previous login error.")

    camera_parser = subparsers.add_parser(
        "camera",
        help="Resolve camera UID (single camera auto-selected; multiple cameras listed)",
    )
    add_global_options(camera_parser, suppress_defaults=True)
    camera_parser.add_argument(
        "--json",
        action="store_true",
        help="Print JSON output.",
    )

    on_parser = subparsers.add_parser("on", help="Turn light on")
    add_global_options(on_parser, suppress_defaults=True)
    on_parser.add_argument(
        "--timeout-seconds",
        type=int,
        default=0,
        help="Nightlight timeout in seconds (default: 0).",
    )
    on_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print payload hex and exit without sending.",
    )

    off_parser = subparsers.add_parser("off", help="Turn light off")
    add_global_options(off_parser, suppress_defaults=True)
    off_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print payload hex and exit without sending.",
    )

    set_parser = subparsers.add_parser("set", help="Set brightness percentage")
    add_global_options(set_parser, suppress_defaults=True)
    set_parser.add_argument("brightness", type=int, help="Brightness percentage (0-100)")
    set_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print payload hex and exit without sending.",
    )

    return parser.parse_args()


def validate_args(args: argparse.Namespace) -> None:
    if args.socket_timeout <= 0:
        raise CliError("--socket-timeout must be > 0")
    if args.request_id is not None and args.request_id < 0:
        raise CliError("--request-id must be >= 0")
    if args.email and not args.password:
        raise CliError("--password is required with --email")
    if args.command == "login" and (not args.email or not args.password):
        raise CliError("login command requires --email and --password")
    if args.command == "login" and args.mfa_code and not args.mfa_token:
        raise CliError("--mfa-token is required with --mfa-code")
    if args.command == "on" and args.timeout_seconds < 0:
        raise CliError("--timeout-seconds must be >= 0")
    if args.command == "set" and not (0 <= args.brightness <= 100):
        raise CliError("brightness must be in range 0..100")


def get_auth_session(args: argparse.Namespace, token_cache_path: Path) -> AuthSession:
    if args.token:
        return AuthSession(access_token=args.token, refresh_token=None)

    if args.email and args.password:
        try:
            session = login(args.email, args.password)
        except ApiHttpError as exc:
            challenge = parse_mfa_challenge(exc)
            if challenge:
                raise CliError(
                    "MFA required for this account. "
                    "Run `nanit-light login --email ... --password ... --prompt-mfa` first "
                    "to create/update cached tokens."
                ) from exc
            enrollment_token = parse_mfa_enforced_token(exc)
            if enrollment_token:
                raise CliError(
                    "MFA enrollment enforced on this account. "
                    "Complete MFA enrollment in the Nanit app, then run login again."
                ) from exc
            raise
        if args.save_token:
            save_auth_cache(token_cache_path, session)
        return session

    if args.use_token_cache:
        cached = load_auth_cache(token_cache_path)
        if cached:
            return cached

    raise CliError(
        "auth required: --token, or --email/--password, or cached token. "
        "run `nanit-light login --email ... --password ...` first."
    )


def try_refresh(session: AuthSession, token_cache_path: Path, save_token: bool) -> AuthSession:
    if not session.refresh_token:
        raise CliError(
            "unauthorized and no refresh_token available; provide a valid --token or run login"
        )
    refreshed = refresh_session(session.refresh_token)
    if save_token:
        save_auth_cache(token_cache_path, refreshed)
    return refreshed


def login_with_optional_mfa(args: argparse.Namespace) -> AuthSession:
    try:
        return login(
            args.email,
            args.password,
            mfa_token=args.mfa_token,
            mfa_code=args.mfa_code,
            channel=args.channel,
        )
    except ApiHttpError as exc:
        challenge = parse_mfa_challenge(exc)
        if challenge:
            suffix = f" ending with {challenge.phone_suffix}" if challenge.phone_suffix else ""
            if args.prompt_mfa:
                code = input(f"MFA required ({challenge.channel}{suffix}). Enter code: ").strip()
                if not code:
                    raise CliError("empty MFA code entered") from exc
                return login(
                    args.email,
                    args.password,
                    mfa_token=challenge.mfa_token,
                    mfa_code=code,
                    channel=challenge.channel,
                )
            raise CliError(
                "MFA required for this account.\n"
                f"channel={challenge.channel}{suffix}\n"
                f"mfa_token={challenge.mfa_token}\n"
                "Retry with:\n"
                "  nanit-light login --email ... --password ... "
                "--mfa-token <mfa_token> --mfa-code <code> --channel <sms|email>\n"
                "Or use --prompt-mfa to enter the code interactively."
            ) from exc

        enrollment_token = parse_mfa_enforced_token(exc)
        if enrollment_token:
            raise CliError(
                "MFA enrollment enforced on this account (error 481). "
                f"mfa_enrollment_token={enrollment_token}. "
                "Complete MFA enrollment in the Nanit app first."
            ) from exc
        raise


def main() -> int:
    try:
        args = parse_args()
        validate_args(args)
        token_cache_path = Path(args.token_cache).expanduser()

        if args.command == "login":
            session = login_with_optional_mfa(args)
            if args.save_token:
                save_auth_cache(token_cache_path, session)
            if args.json:
                print(
                    json.dumps(
                        {
                            "access_token": session.access_token,
                            "refresh_token": session.refresh_token,
                            "token_cache": str(token_cache_path) if args.save_token else None,
                        }
                    )
                )
            else:
                print(session.access_token)
            return 0

        if args.command == "mfa-resend":
            resend_mfa_code(args.mfa_token)
            print("MFA code resent")
            return 0

        session = get_auth_session(args, token_cache_path)

        if args.command == "camera":
            did_refresh_for_camera_lookup = False
            while True:
                try:
                    targets = list_camera_targets(session.access_token)
                    break
                except UnauthorizedError:
                    if did_refresh_for_camera_lookup:
                        raise
                    session = try_refresh(session, token_cache_path, args.save_token)
                    did_refresh_for_camera_lookup = True

            if not targets:
                raise CliError("no cameras found on account")

            if args.camera_uid:
                matched = next((t for t in targets if t.camera_uid == args.camera_uid), None)
                if not matched:
                    raise CliError(f"camera uid not found on account: {args.camera_uid}")
                targets = [matched]
            elif args.baby_uid:
                matched = next((t for t in targets if t.baby_uid == args.baby_uid), None)
                if not matched:
                    raise CliError(f"baby uid not found or has no camera: {args.baby_uid}")
                targets = [matched]

            if len(targets) == 1:
                target = targets[0]
                if args.json:
                    print(
                        json.dumps(
                            {
                                "camera_uid": target.camera_uid,
                                "baby_uid": target.baby_uid,
                                "baby_name": target.baby_name,
                            }
                        )
                    )
                else:
                    print(target.camera_uid)
                return 0

            if args.json:
                print(
                    json.dumps(
                        {
                            "cameras": [
                                {
                                    "camera_uid": t.camera_uid,
                                    "baby_uid": t.baby_uid,
                                    "baby_name": t.baby_name,
                                }
                                for t in targets
                            ]
                        }
                    )
                )
            else:
                print("multiple cameras found:")
                for target in targets:
                    print(f"  {format_target(target)}")
            return 0

        did_refresh_for_camera_lookup = False
        while True:
            try:
                camera_uid = resolve_camera_uid(session.access_token, args.camera_uid, args.baby_uid)
                break
            except UnauthorizedError:
                if did_refresh_for_camera_lookup:
                    raise
                session = try_refresh(session, token_cache_path, args.save_token)
                did_refresh_for_camera_lookup = True

        request_id = args.request_id if args.request_id is not None else int(time.time())

        if args.command == "on":
            payload = build_turn_on_payload(request_id, args.timeout_seconds)
            action = f"on timeout={args.timeout_seconds}s"
        elif args.command == "off":
            payload = build_turn_off_payload(request_id)
            action = "off"
        else:
            payload = build_set_brightness_payload(request_id, args.brightness)
            action = f"set brightness={args.brightness}%"

        if args.dry_run:
            print(f"camera_uid={camera_uid}")
            print(f"request_id={request_id}")
            print(f"action={action}")
            print(payload.hex())
            return 0

        did_refresh_for_socket = False
        while True:
            try:
                send_control_message(session.access_token, camera_uid, payload, args.socket_timeout)
                break
            except UnauthorizedError:
                if did_refresh_for_socket:
                    raise
                session = try_refresh(session, token_cache_path, args.save_token)
                did_refresh_for_socket = True

        print(f"sent: {action} (camera_uid={camera_uid}, request_id={request_id})")
        return 0
    except CliError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
