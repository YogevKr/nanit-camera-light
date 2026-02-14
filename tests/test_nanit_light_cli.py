import json
import unittest
from unittest import mock

from nanit_light_cli import (
    LOGIN_HEADERS,
    ApiHttpError,
    build_set_brightness_payload,
    build_turn_off_payload,
    build_turn_on_payload,
    login,
    parse_mfa_challenge,
    parse_mfa_enforced_token,
)


class TestPayloadEncoding(unittest.TestCase):
    def test_turn_on_payload(self) -> None:
        payload = build_turn_on_payload(request_id=123, timeout_seconds=30)
        self.assertEqual(payload.hex(), "0801120a087b10077a041801301e")

    def test_turn_off_payload(self) -> None:
        payload = build_turn_off_payload(request_id=123)
        self.assertEqual(payload.hex(), "08011208087b10077a021800")

    def test_set_brightness_payload(self) -> None:
        payload = build_set_brightness_payload(request_id=123, brightness=23)
        self.assertEqual(payload.hex(), "08011209087b10052a03c00117")


class TestMfaHelpers(unittest.TestCase):
    def test_parse_mfa_challenge(self) -> None:
        err = ApiHttpError(
            482,
            "POST",
            "/login",
            '{"mfa_token":"tok","phone_suffix":"1234","channel":"sms"}',
            {"mfa_token": "tok", "phone_suffix": "1234", "channel": "sms"},
        )
        challenge = parse_mfa_challenge(err)
        self.assertIsNotNone(challenge)
        assert challenge is not None
        self.assertEqual(challenge.mfa_token, "tok")
        self.assertEqual(challenge.phone_suffix, "1234")
        self.assertEqual(challenge.channel, "sms")

    def test_parse_mfa_enforced_token(self) -> None:
        err = ApiHttpError(
            481,
            "POST",
            "/login",
            '{"mfa_enrollment_token":"enroll_tok"}',
            {"mfa_enrollment_token": "enroll_tok"},
        )
        self.assertEqual(parse_mfa_enforced_token(err), "enroll_tok")


class TestLoginRequest(unittest.TestCase):
    def test_login_sends_required_headers_and_mfa_payload(self) -> None:
        captured: dict[str, object] = {}

        class FakeResponse:
            def __init__(self, body: bytes) -> None:
                self._body = body

            def __enter__(self) -> "FakeResponse":
                return self

            def __exit__(self, exc_type, exc, tb) -> bool:  # type: ignore[no-untyped-def]
                return False

            def read(self) -> bytes:
                return self._body

        def fake_urlopen(request, timeout=20):  # type: ignore[no-untyped-def]
            captured["headers"] = dict(request.header_items())
            captured["data"] = request.data
            return FakeResponse(b'{"access_token":"a","refresh_token":"r"}')

        with mock.patch("nanit_light_cli.urlopen", side_effect=fake_urlopen):
            session = login(
                "user@example.com",
                "pw",
                mfa_token="tok",
                mfa_code="123456",
                channel="sms",
            )

        self.assertEqual(session.access_token, "a")
        headers = {str(k).lower(): str(v) for k, v in dict(captured["headers"]).items()}
        for key, value in LOGIN_HEADERS.items():
            self.assertEqual(headers[key.lower()], value)

        payload = json.loads(bytes(captured["data"]).decode("utf-8"))
        self.assertEqual(payload["email"], "user@example.com")
        self.assertEqual(payload["password"], "pw")
        self.assertEqual(payload["mfa_token"], "tok")
        self.assertEqual(payload["mfa_code"], "123456")
        self.assertEqual(payload["channel"], "sms")


if __name__ == "__main__":
    unittest.main()
