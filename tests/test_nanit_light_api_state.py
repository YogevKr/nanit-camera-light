import unittest
from importlib import util
from pathlib import Path
import sys
from unittest import mock

import websocket

MODULE_PATH = Path(__file__).resolve().parents[1] / "custom_components" / "nanit_light" / "api.py"
SPEC = util.spec_from_file_location("nanit_light_api", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
nanit_api = util.module_from_spec(SPEC)
sys.modules[SPEC.name] = nanit_api
SPEC.loader.exec_module(nanit_api)


class FakeWebSocket:
    def __init__(self, frames: list[object]) -> None:
        self._frames = list(frames)
        self.sent: list[tuple[bytes, int | None]] = []
        self.closed = False
        self.timeout: int | None = None

    def settimeout(self, timeout: int) -> None:
        self.timeout = timeout

    def send(self, payload: bytes, opcode: int | None = None) -> None:
        self.sent.append((payload, opcode))

    def recv(self) -> object:
        if not self._frames:
            raise websocket.WebSocketTimeoutException("timeout")
        frame = self._frames.pop(0)
        if isinstance(frame, Exception):
            raise frame
        return frame

    def close(self) -> None:
        self.closed = True


def _build_response_frame(
    request_id: int,
    response_type: int,
    *,
    status_code: int = 200,
    is_on: bool | None = None,
    brightness_pct: int | None = None,
) -> bytes:
    response = bytearray()
    response += nanit_api._field_varint(1, request_id)
    response += nanit_api._field_varint(2, response_type)
    response += nanit_api._field_varint(3, status_code)

    if is_on is not None:
        control = nanit_api._field_varint(3, 1 if is_on else 0)
        response += nanit_api._field_bytes(13, control)

    if brightness_pct is not None:
        settings = nanit_api._field_varint(24, brightness_pct)
        response += nanit_api._field_bytes(6, settings)

    message = bytearray()
    message += nanit_api._field_varint(1, nanit_api.MESSAGE_TYPE_RESPONSE)
    message += nanit_api._field_bytes(3, bytes(response))
    return bytes(message)


class TestGetNightlightState(unittest.TestCase):
    def test_fetches_is_on_and_brightness(self) -> None:
        client = nanit_api.NanitApiClient()
        fake_ws = FakeWebSocket(
            [
                _build_response_frame(100, nanit_api.REQUEST_TYPE_GET_CONTROL, is_on=True),
                _build_response_frame(101, nanit_api.REQUEST_TYPE_GET_SETTINGS, brightness_pct=37),
            ]
        )

        with mock.patch(
            f"{nanit_api.__name__}.websocket.create_connection",
            return_value=fake_ws,
        ):
            state = client.get_nightlight_state("token", "camera", request_id=100)

        self.assertTrue(state.is_on)
        self.assertEqual(state.brightness_pct, 37)
        self.assertEqual(fake_ws.timeout, 10)
        self.assertEqual(len(fake_ws.sent), 2)
        self.assertEqual(fake_ws.sent[0][0], nanit_api.build_get_control_payload(100))
        self.assertEqual(fake_ws.sent[1][0], nanit_api.build_get_settings_payload(101))
        self.assertTrue(fake_ws.closed)

    def test_raises_when_only_partial_state_returned(self) -> None:
        client = nanit_api.NanitApiClient()
        fake_ws = FakeWebSocket(
            [
                _build_response_frame(200, nanit_api.REQUEST_TYPE_GET_CONTROL, is_on=False),
                websocket.WebSocketTimeoutException("timeout"),
            ]
        )

        with mock.patch(
            f"{nanit_api.__name__}.websocket.create_connection",
            return_value=fake_ws,
        ):
            with self.assertRaises(nanit_api.NanitError):
                client.get_nightlight_state("token", "camera", request_id=200)

    def test_raises_when_get_settings_fails(self) -> None:
        client = nanit_api.NanitApiClient()
        fake_ws = FakeWebSocket(
            [
                _build_response_frame(300, nanit_api.REQUEST_TYPE_GET_CONTROL, is_on=True),
                _build_response_frame(
                    301,
                    nanit_api.REQUEST_TYPE_GET_SETTINGS,
                    status_code=500,
                    brightness_pct=20,
                ),
            ]
        )

        with mock.patch(
            f"{nanit_api.__name__}.websocket.create_connection",
            return_value=fake_ws,
        ):
            with self.assertRaises(nanit_api.NanitError):
                client.get_nightlight_state("token", "camera", request_id=300)


if __name__ == "__main__":
    unittest.main()
