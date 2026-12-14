"""Non-destructive readiness diagnostics for SpoolVane (doctor_check)."""

from __future__ import annotations

import json
import shutil
import sys
import time
from typing import Any

from spoolvane_mcp import __version__
from spoolvane_mcp.config import (
    LOCAL_RAM_RELAY_MODE,
    REQUIRED_OAUTH_SCOPES,
    SpoolVaneConfig,
    is_mode_owner_only,
    load_config,
    mask_client_id,
)
from spoolvane_mcp.oauth_setup import parse_desktop_client_secret


def run_doctor_check(
    config: SpoolVaneConfig | None = None,
    check_gcloud: bool = True,
) -> dict[str, Any]:
    """Inspect local runtime, secret file permissions, OAuth scopes, and relay configuration."""
    cfg = load_config() if config is None else config
    next_steps: list[str] = []

    # 1. Python runtime check (>= 3.9)
    py_ok = sys.version_info >= (3, 9)
    python_check = {
        "ok": py_ok,
        "version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
    }
    if not py_ok:
        next_steps.append("Upgrade Python to 3.9 or newer.")

    # 2. gcloud CLI availability (required for Cloud Run IAM OIDC token minting)
    gcloud_path = shutil.which("gcloud") if check_gcloud else None
    gcloud_check = {
        "checked": check_gcloud,
        "installed": bool(gcloud_path),
    }

    # 3. Isolated data directory check
    data_dir_exists = cfg.data_dir.is_dir()
    data_dir_secure = is_mode_owner_only(cfg.data_dir) if data_dir_exists else True
    data_dir_check = {
        "exists": data_dir_exists,
        "owner_only_permissions": data_dir_secure,
    }
    if data_dir_exists and not data_dir_secure:
        next_steps.append("Tighten SPOOLVANE_DATA_DIR permissions to 0700 (chmod 700).")

    # 4. OAuth 2.0 Desktop client secret check (masked, never exposes secrets)
    client_secret_ok = False
    masked_cid = ""
    client_secret_perm_ok = True
    client_secret_issue = ""
    if cfg.client_secret_path.is_file():
        client_secret_perm_ok = is_mode_owner_only(cfg.client_secret_path)
        try:
            raw_client = json.loads(cfg.client_secret_path.read_text(encoding="utf-8"))
            parsed_client = parse_desktop_client_secret(raw_client)
            masked_cid = mask_client_id(parsed_client["client_id"])
            client_secret_ok = client_secret_perm_ok
            if not client_secret_perm_ok:
                client_secret_issue = "File permissions must be owner-only (0600)."
                next_steps.append("Run chmod 600 on client_secret.json inside SPOOLVANE_DATA_DIR.")
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            client_secret_issue = str(exc)
            next_steps.append(
                "Re-import a valid Desktop OAuth 2.0 client JSON via `spoolvane-cli setup-oauth --client-secret PATH`."
            )
    else:
        client_secret_issue = "client_secret.json not configured yet."
        next_steps.append(
            "Enable Google Photos Picker API + YouTube Data API v3, download Desktop OAuth client JSON, "
            "and run `spoolvane-cli setup-oauth --client-secret /path/to/client_secret.json`."
        )

    oauth_client_check = {
        "configured": client_secret_ok,
        "masked_client_id": masked_cid,
        "owner_only_permissions": client_secret_perm_ok,
        "issue": client_secret_issue,
    }

    # 5. OAuth token & required scopes check
    tokens_ok = False
    tokens_perm_ok = True
    has_refresh_token = False
    access_token_expired = True
    missing_scopes: list[str] = list(REQUIRED_OAUTH_SCOPES)
    token_issue = ""

    if cfg.oauth_tokens_path.is_file():
        tokens_perm_ok = is_mode_owner_only(cfg.oauth_tokens_path)
        try:
            raw_tokens = json.loads(cfg.oauth_tokens_path.read_text(encoding="utf-8"))
            has_access = bool(str(raw_tokens.get("access_token", "")).strip())
            has_refresh_token = bool(str(raw_tokens.get("refresh_token", "")).strip())
            expires_at = int(raw_tokens.get("expires_at", 0))
            access_token_expired = expires_at <= int(time.time())
            granted = set(raw_tokens.get("scopes", []) or [])
            missing_scopes = [s for s in REQUIRED_OAUTH_SCOPES if s not in granted]

            if not tokens_perm_ok:
                token_issue = "oauth_tokens.json permissions must be owner-only (0600)."
                next_steps.append("Run chmod 600 on oauth_tokens.json inside SPOOLVANE_DATA_DIR.")
            elif missing_scopes:
                token_issue = f"Missing required OAuth scopes: {', '.join(missing_scopes)}"
                next_steps.append("Re-run `spoolvane-cli setup-oauth` and grant all requested scopes.")
            elif not (has_access or has_refresh_token):
                token_issue = "Token file contains neither an access_token nor a refresh_token."
                next_steps.append("Re-run `spoolvane-cli setup-oauth`.")
            elif access_token_expired and not has_refresh_token:
                token_issue = "Access token is expired and no refresh_token is present."
                next_steps.append("Re-run `spoolvane-cli setup-oauth` to obtain an offline refresh token.")
            else:
                tokens_ok = True
        except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
            token_issue = str(exc)
            next_steps.append("Re-run `spoolvane-cli setup-oauth` to regenerate oauth_tokens.json.")
    else:
        token_issue = "oauth_tokens.json not present yet."
        if client_secret_ok:
            next_steps.append("Run `spoolvane-cli setup-oauth` in your terminal to complete browser PKCE consent.")

    oauth_tokens_check = {
        "configured": tokens_ok,
        "has_refresh_token": has_refresh_token,
        "access_token_expired": access_token_expired,
        "missing_scopes": missing_scopes,
        "owner_only_permissions": tokens_perm_ok,
        "issue": token_issue,
    }

    # 6. Relay mode & Cloud Run check
    if cfg.relay_url_error:
        relay_mode = "invalid"
        relay_ok = False
        next_steps.append(f"Fix relay URL configuration: {cfg.relay_url_error}")
    elif not cfg.relay_url:
        relay_mode = "unconfigured"
        relay_ok = False
        next_steps.append(
            "Configure your Cloud Run relay via `spoolvane-cli configure-relay --relay-url https://<service>.a.run.app` "
            "(or `--relay-url local_ram` for zero-disk local RAM streaming)."
        )
    elif cfg.relay_url == LOCAL_RAM_RELAY_MODE:
        relay_mode = LOCAL_RAM_RELAY_MODE
        relay_ok = True
    else:
        relay_mode = "cloud_run"
        if check_gcloud and not gcloud_check["installed"]:
            relay_ok = False
            next_steps.append(
                "Install Google Cloud SDK (`gcloud`) so SpoolVane can mint IAM OIDC tokens for your private Cloud Run relay."
            )
        else:
            relay_ok = True

    relay_check = {
        "configured": relay_ok,
        "mode": relay_mode,
        "relay_url": cfg.relay_url,
        "gcp_project": cfg.gcp_project,
        "gcp_region": cfg.gcp_region,
        "issue": cfg.relay_url_error,
    }

    overall_ready = bool(py_ok and data_dir_secure and client_secret_ok and tokens_ok and relay_ok)

    return {
        "plugin": "spoolvane",
        "version": __version__,
        "ready": overall_ready,
        "guarantees": {
            "zero_local_disk_video_storage": True,
            "youtube_default_visibility": "private",
            "cloud_run_iam_auth_required": True,
        },
        "checks": {
            "python": python_check,
            "gcloud_cli": gcloud_check,
            "data_dir": data_dir_check,
            "oauth_client": oauth_client_check,
            "oauth_tokens": oauth_tokens_check,
            "relay": relay_check,
        },
        "next_steps": next_steps,
    }
