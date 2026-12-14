"""OAuth 2.0 Desktop PKCE (S256) setup, token refresh, and revocation helpers."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

from spoolvane_mcp.config import (
    REQUIRED_OAUTH_SCOPES,
    ensure_secure_data_dir,
    is_mode_owner_only,
    redact_sensitive_text,
    write_json_0600,
)

GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
GOOGLE_REVOKE_URI = "https://oauth2.googleapis.com/revoke"


def generate_pkce_pair() -> tuple[str, str]:
    """Generate RFC 7636 PKCE (code_verifier, S256 code_challenge)."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def parse_desktop_client_secret(raw: Mapping_or_Any) -> dict[str, str]:
    """Validate and extract Desktop ('installed') Google OAuth 2.0 client fields."""
    if not isinstance(raw, dict):
        raise ValueError("OAuth client secret file must contain a JSON object.")
    if "web" in raw and "installed" not in raw:
        raise ValueError(
            "Detected a 'Web application' OAuth client. Create a 'Desktop app' OAuth 2.0 Client ID "
            "in Google Cloud Console so loopback PKCE authorization is supported."
        )
    installed = raw.get("installed")
    if not isinstance(installed, dict):
        raise ValueError("OAuth client JSON must contain an 'installed' (Desktop app) object.")

    client_id = str(installed.get("client_id", "")).strip()
    if not client_id:
        raise ValueError("OAuth client JSON is missing 'installed.client_id'.")

    client_secret = str(installed.get("client_secret", "")).strip()
    auth_uri = str(installed.get("auth_uri", GOOGLE_AUTH_URI)).strip() or GOOGLE_AUTH_URI
    token_uri = str(installed.get("token_uri", GOOGLE_TOKEN_URI)).strip() or GOOGLE_TOKEN_URI

    for label, uri in (("auth_uri", auth_uri), ("token_uri", token_uri)):
        parsed = urlparse(uri)
        if parsed.scheme.lower() != "https":
            raise ValueError(f"OAuth {label} must use https://.")

    return {
        "client_id": client_id,
        "client_secret": client_secret,
        "auth_uri": auth_uri,
        "token_uri": token_uri,
    }


# Keep runtime annotation simple without extra imports
Mapping_or_Any = Any


def import_client_secret_file(source_path: Path, data_dir: Path) -> Path:
    """Validate an OAuth Desktop client JSON file and store a 0600 copy in data_dir."""
    resolved_src = source_path.expanduser().resolve()
    if not resolved_src.is_file():
        raise FileNotFoundError(f"OAuth client secret file not found: {resolved_src}")

    raw = json.loads(resolved_src.read_text(encoding="utf-8"))
    normalized = parse_desktop_client_secret(raw)
    ensure_secure_data_dir(data_dir)
    dest = data_dir / "client_secret.json"
    write_json_0600(dest, {"installed": normalized})
    return dest


def _post_form(url: str, form_data: dict[str, str], timeout: int = 30) -> dict[str, Any]:
    encoded = urlencode(form_data).encode("utf-8")
    req = Request(
        url,
        data=encoded,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            parsed = json.loads(body) if body else {}
            return parsed if isinstance(parsed, dict) else {}
    except HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            err_body = ""
        safe_msg = redact_sensitive_text(err_body or str(exc))
        raise RuntimeError(f"OAuth endpoint HTTP {exc.code}: {safe_msg}") from exc
    except URLError as exc:
        raise RuntimeError(
            f"Network error contacting OAuth endpoint: {redact_sensitive_text(str(exc))}"
        ) from exc


def run_interactive_pkce_oauth(
    data_dir: Path,
    client_secret_source: Path | None = None,
    open_browser: bool = True,
    timeout_seconds: int = 180,
) -> Path:
    """Execute interactive local loopback OAuth 2.0 + PKCE flow and save 0600 tokens."""
    ensure_secure_data_dir(data_dir)
    if client_secret_source is not None:
        import_client_secret_file(client_secret_source, data_dir)

    client_file = data_dir / "client_secret.json"
    if not client_file.is_file():
        raise FileNotFoundError(
            "client_secret.json is not installed in SPOOLVANE_DATA_DIR. Pass --client-secret PATH."
        )

    client = parse_desktop_client_secret(json.loads(client_file.read_text(encoding="utf-8")))
    verifier, challenge = generate_pkce_pair()
    expected_state = secrets.token_urlsafe(32)
    callback_result: dict[str, str] = {}

    class _CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            callback_result["state"] = params.get("state", [""])[0]
            callback_result["code"] = params.get("code", [""])[0]
            callback_result["error"] = params.get("error", [""])[0]

            ok = bool(callback_result["code"]) and callback_result["state"] == expected_state
            status_code = 200 if ok else 400
            message = (
                "SpoolVane authorization succeeded. You may close this browser tab."
                if ok
                else "SpoolVane authorization did not complete. Return to your terminal for details."
            )
            body = (
                "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
                "<title>SpoolVane OAuth</title></head>"
                f"<body style='font-family:system-ui;padding:2rem'><h2>{message}</h2></body></html>"
            ).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return  # Never log query strings containing OAuth authorization codes

    server = HTTPServer(("127.0.0.1", 0), _CallbackHandler)
    server.timeout = timeout_seconds
    port = server.server_address[1]
    redirect_uri = f"http://127.0.0.1:{port}/oauth2callback"

    auth_params = {
        "client_id": client["client_id"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(REQUIRED_OAUTH_SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "state": expected_state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    consent_url = f"{client['auth_uri']}?{urlencode(auth_params)}"

    print("\nOpen the following URL in your browser to authorize SpoolVane:\n")
    print(consent_url)
    print(f"\nWaiting up to {timeout_seconds}s for local loopback callback on 127.0.0.1:{port}...\n")

    if open_browser:
        try:
            webbrowser.open(consent_url, new=1)
        except Exception:
            pass

    try:
        server.handle_request()
    finally:
        server.server_close()

    if callback_result.get("error"):
        raise RuntimeError(f"OAuth authorization denied: {callback_result['error']}")
    if callback_result.get("state") != expected_state:
        raise RuntimeError("OAuth state mismatch or callback timed out.")
    code = callback_result.get("code", "")
    if not code:
        raise RuntimeError("No authorization code received before timeout.")

    token_form = {
        "client_id": client["client_id"],
        "code": code,
        "code_verifier": verifier,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
    }
    if client["client_secret"]:
        token_form["client_secret"] = client["client_secret"]

    token_resp = _post_form(client["token_uri"], token_form)
    access_token = str(token_resp.get("access_token", "")).strip()
    if not access_token:
        raise RuntimeError("Token exchange response did not contain an access_token.")

    now = int(time.time())
    expires_in = int(token_resp.get("expires_in", 3600))
    scope_str = str(token_resp.get("scope", "")).strip()
    granted_scopes = scope_str.split() if scope_str else list(REQUIRED_OAUTH_SCOPES)

    stored_payload = {
        "access_token": access_token,
        "refresh_token": str(token_resp.get("refresh_token", "")).strip(),
        "token_type": str(token_resp.get("token_type", "Bearer")),
        "expires_at": now + expires_in,
        "scopes": granted_scopes,
        "updated_at": now,
    }
    tokens_path = data_dir / "oauth_tokens.json"
    write_json_0600(tokens_path, stored_payload)
    return tokens_path


def revoke_and_delete_local_tokens(
    data_dir: Path,
    attempt_remote_revoke: bool = True,
) -> dict[str, Any]:
    """Optionally revoke token with Google OAuth endpoint and delete local oauth_tokens.json."""
    tokens_path = data_dir / "oauth_tokens.json"
    remote_revoked = False
    had_local_file = tokens_path.is_file()

    if had_local_file and attempt_remote_revoke:
        try:
            payload = json.loads(tokens_path.read_text(encoding="utf-8"))
            token = str(payload.get("refresh_token") or payload.get("access_token") or "").strip()
            if token:
                _post_form(GOOGLE_REVOKE_URI, {"token": token}, timeout=10)
                remote_revoked = True
        except Exception:
            remote_revoked = False

    if had_local_file:
        tokens_path.unlink(missing_ok=True)

    return {
        "deleted_local_tokens": had_local_file,
        "remote_revoked": remote_revoked,
    }


def get_valid_access_token(
    data_dir: Path,
    refresh_skew_seconds: int = 90,
) -> str:
    """Return a valid OAuth 2.0 access token, refreshing automatically via 0600 refresh_token when needed."""
    tokens_path = data_dir / "oauth_tokens.json"
    if not tokens_path.is_file():
        raise FileNotFoundError(
            "OAuth tokens are not configured yet. Run `spoolvane-cli setup-oauth --client-secret /path/to/client_secret.json`."
        )
    if not is_mode_owner_only(tokens_path):
        raise PermissionError("oauth_tokens.json must have owner-only 0600 permissions.")

    raw_tokens = json.loads(tokens_path.read_text(encoding="utf-8"))
    if not isinstance(raw_tokens, dict):
        raise ValueError("oauth_tokens.json is corrupted (expected JSON object).")

    granted = set(raw_tokens.get("scopes", []) or [])
    missing_scopes = [s for s in REQUIRED_OAUTH_SCOPES if s not in granted]
    if missing_scopes:
        raise PermissionError(
            f"Missing required OAuth scopes ({', '.join(missing_scopes)}). Re-run `spoolvane-cli setup-oauth`."
        )

    access_token = str(raw_tokens.get("access_token", "")).strip()
    refresh_token = str(raw_tokens.get("refresh_token", "")).strip()
    expires_at = int(raw_tokens.get("expires_at", 0))
    now = int(time.time())

    if access_token and expires_at > (now + max(0, refresh_skew_seconds)):
        return access_token

    if not refresh_token:
        raise RuntimeError(
            "Stored OAuth access token is expired and no refresh_token is available. Re-run `spoolvane-cli setup-oauth`."
        )

    client_file = data_dir / "client_secret.json"
    if not client_file.is_file():
        raise FileNotFoundError(
            "client_secret.json is missing from SPOOLVANE_DATA_DIR; cannot refresh access token."
        )
    if not is_mode_owner_only(client_file):
        raise PermissionError("client_secret.json must have owner-only 0600 permissions.")

    client = parse_desktop_client_secret(json.loads(client_file.read_text(encoding="utf-8")))
    refresh_form: dict[str, str] = {
        "client_id": client["client_id"],
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    }
    if client["client_secret"]:
        refresh_form["client_secret"] = client["client_secret"]

    refreshed = _post_form(client["token_uri"], refresh_form)
    new_access = str(refreshed.get("access_token", "")).strip()
    if not new_access:
        raise RuntimeError("OAuth token refresh did not return a valid access_token.")

    expires_in = int(refreshed.get("expires_in", 3600))
    updated_refresh = str(refreshed.get("refresh_token", "")).strip() or refresh_token
    scope_str = str(refreshed.get("scope", "")).strip()
    updated_scopes = scope_str.split() if scope_str else list(granted)

    updated_payload = {
        "access_token": new_access,
        "refresh_token": updated_refresh,
        "token_type": str(refreshed.get("token_type", raw_tokens.get("token_type", "Bearer"))),
        "expires_at": int(time.time()) + expires_in,
        "scopes": updated_scopes,
        "updated_at": int(time.time()),
    }
    write_json_0600(tokens_path, updated_payload)
    return new_access

