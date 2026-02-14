# nanit-light-cli

Control Nanit camera nightlight from CLI:
- `on`
- `off`
- `set <0-100>`

## Home Assistant Custom Integration (Recommended)

This repo now includes a real Home Assistant integration:
- Domain: `nanit_light`
- Entity: `light.nanit_nightlight`
- Features: on/off + brightness + MFA login flow + token refresh + camera auto-resolve (single camera accounts)

### Install via HACS (formal path)

1. Push this repo to GitHub.
2. In Home Assistant, open HACS -> Integrations -> 3-dot menu -> Custom repositories.
3. Add your GitHub repo URL, category: `Integration`.
4. Install `Nanit Light` from HACS.
5. Restart Home Assistant.
6. Go to Settings -> Devices & Services -> Add Integration -> `Nanit Light`.
7. Enter Nanit email/password (+ optional camera UID/baby UID).
8. If MFA is required, enter code in the MFA step.

### Manual install (without HACS)

1. Copy `custom_components/nanit_light` to:
   - `/config/custom_components/nanit_light`
2. Restart Home Assistant.
3. Add integration from Settings -> Devices & Services -> `Nanit Light`.

Implemented from reverse-engineered APK behavior:
- Login: `POST https://api.nanit.com/login`
- Camera lookup: `GET https://api.nanit.com/babies`
- Control socket: `wss://api.nanit.com/focus/cameras/<camera_uid>/user_connect`
- Auth header: `Authorization: token <access_token>`
- Binary payload: Nanit protobuf `Message -> Request -> Control/Settings`

## Install

```bash
uv sync
```

## Usage

1) Login once, cache token:

```bash
uv run nanit-light login --email "<email>" --password "<password>"
```

This prints the access token and saves tokens to:
- `~/.config/nanit-light/auth.json`

MFA accounts:

```bash
# easiest: interactive MFA prompt
uv run nanit-light login --email "<email>" --password "<password>" --prompt-mfa

# or manual MFA retry
uv run nanit-light login --email "<email>" --password "<password>"
# if response includes mfa_token, rerun:
uv run nanit-light login --email "<email>" --password "<password>" \
  --mfa-token "<mfa_token>" --mfa-code "<code>" --channel sms

# resend MFA code (same mfa_token)
uv run nanit-light mfa-resend --mfa-token "<mfa_token>"
```

2) Control light (uses cached token by default):

```bash
uv run nanit-light on --camera-uid "<camera_uid>"
uv run nanit-light off --camera-uid "<camera_uid>"
uv run nanit-light set 23 --camera-uid "<camera_uid>"
```

Get camera UID:

```bash
# if account has 1 camera -> prints only the camera_uid
uv run nanit-light camera

# if account has multiple cameras -> lists all (baby_uid/name/camera_uid)
uv run nanit-light camera

# filter to one baby
uv run nanit-light camera --baby-uid "<baby_uid>"
```

Token auth (manual):

```bash
uv run nanit-light --token "<access_token>" --camera-uid "<camera_uid>" on
uv run nanit-light --token "<access_token>" --camera-uid "<camera_uid>" off
uv run nanit-light --token "<access_token>" --camera-uid "<camera_uid>" set 23
```

Email/password inline (no prior login command):

```bash
uv run nanit-light --email "<email>" --password "<password>" --camera-uid "<camera_uid>" on
```

Auto camera resolution (single baby only):

```bash
uv run nanit-light --email "<email>" --password "<password>" on
```

Multiple babies:
- pass `--baby-uid` or `--camera-uid`.

Dry run (no websocket send):

```bash
uv run nanit-light --token "<access_token>" --camera-uid "<camera_uid>" set 50 --dry-run
```

Login JSON output:

```bash
uv run nanit-light login --email "<email>" --password "<password>" --json
```

No token cache:

```bash
uv run nanit-light --no-use-token-cache --token "<access_token>" --camera-uid "<camera_uid>" on
```

## Verify

```bash
uv run python -m unittest discover -s tests -v
```

## Notes

- Brightness range: `0..100`
- `on` supports `--timeout-seconds` (default `0`)
- `login` sends the same auth headers as the Nanit app (`nanit-api-version: 2`, `Nanit-No-Authenticator: 1`).
- For MFA-required accounts, use `--prompt-mfa` or `--mfa-token/--mfa-code`.
- If MFA enrollment is enforced, complete enrollment in the Nanit app first.
- Cached refresh token is used automatically if access token expires.

## Home Assistant

Legacy package file (CLI + shell_command approach):
- `home_assistant/nanit_light_package.yaml`

Setup:
1. Copy this repo to your HA runtime host, e.g. `/config/nanit-camera-light`.
2. Edit `home_assistant/nanit_light_package.yaml` and replace `CAMERA_UID`.
3. Copy package file to `/config/packages/nanit_light_package.yaml`.
4. Enable packages in `/config/configuration.yaml`:
   ```yaml
   homeassistant:
     packages: !include_dir_named packages
   ```
5. Run one-time login on HA host (creates persistent token cache used by HA commands):
   ```bash
   /config/nanit-camera-light/.venv/bin/python /config/nanit-camera-light/nanit_light_cli.py \
     login --email "<email>" --password "<password>" --prompt-mfa \
     --token-cache /config/nanit-light-auth.json
   ```
6. Restart Home Assistant.
