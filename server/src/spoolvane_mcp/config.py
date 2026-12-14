"""Configuration, secret-file permissions, URL validation, and redaction helpers."""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse

REQUIRED_OAUTH_SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/photospicker.mediaitems.readonly",
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.force-ssl",
)

DEFAULT_GCP_REGION = "australia-southeast1"
LOCAL_RAM_RELAY_MODE = "local_ram"

_UNEXPANDED_VAR_RE = re.compile(r"^\$\{[A-Za-z0-9_]+\}$")
_CLOUD_RUN_HOST_RE = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)*\.run\.app$", re.IGNORECASE)
_GCP_PROJECT_RE = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
_GCP_REGION_RE = re.compile(r"^[a-z]+-[a-z0-9]+$")

_REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"\bya29\.[A-Za-z0-9._-]+"), "ya29.[REDACTED]"),
    (re.compile(r"\b1//[A-Za-z0-9._-]+"), "1//[REDACTED]"),
    (re.compile(r"\bGOCSPX-[A-Za-z0-9._-]+"), "GOCSPX-[REDACTED]"),
    (
        re.compile(r"((?:access_token|refresh_token|client_secret|code)=)[^&\s\"']+", re.IGNORECASE),
        r"\1[REDACTED]",
    ),
)


def clean_env_value(raw: str | None) -> str:
    """Return stripped value, treating unexpanded '${VAR}' placeholders as empty."""
    if raw is None:
        return ""
    val = raw.strip()
    if _UNEXPANDED_VAR_RE.match(val):
        return ""
    return val


def redact_sensitive_text(text: str) -> str:
    """Scrub OAuth bearer tokens, refresh tokens, and client secrets from text."""
    scrubbed = text
    for pattern, replacement in _REDACT_PATTERNS:
        scrubbed = pattern.sub(replacement, scrubbed)
    return scrubbed


def mask_client_id(client_id: str) -> str:
    """Return a non-secret display mask for an OAuth client ID."""
    cid = client_id.strip()
    if not cid:
        return ""
    if len(cid) <= 14:
        return f"{cid[:4]}..."
    return f"{cid[:8]}...{cid[-26:]}" if cid.endswith(".googleusercontent.com") else f"{cid[:8]}..."


def validate_relay_url(raw_url: str) -> str:
    """Validate Cloud Run HTTPS URL or 'local_ram' mode, blocking SSRF/HTTP targets."""
    cleaned = raw_url.strip()
    if not cleaned:
        return ""
    if cleaned == LOCAL_RAM_RELAY_MODE:
        return LOCAL_RAM_RELAY_MODE

    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https":
        raise ValueError("Relay URL must use https:// (or be set to 'local_ram').")
    if parsed.username or parsed.password:
        raise ValueError("Relay URL must not contain embedded user credentials.")
    host = (parsed.hostname or "").lower()
    if not host or not _CLOUD_RUN_HOST_RE.match(host):
        raise ValueError(
            "Relay URL host must be a valid Google Cloud Run domain (*.run.app) or 'local_ram'."
        )
    if parsed.query or parsed.fragment:
        raise ValueError("Relay URL must not include query parameters or fragments.")
    normalized_path = parsed.path.rstrip("/")
    return f"https://{host}{normalized_path}"


def validate_gcp_project(project_id: str) -> str:
    cleaned = project_id.strip()
    if not cleaned:
        return ""
    if not _GCP_PROJECT_RE.match(cleaned):
        raise ValueError(
            "Invalid GCP project ID format (expected 6-30 lowercase letters, digits, or hyphens)."
        )
    return cleaned


def validate_gcp_region(region: str) -> str:
    cleaned = region.strip()
    if not cleaned:
        return DEFAULT_GCP_REGION
    if not _GCP_REGION_RE.match(cleaned):
        raise ValueError("Invalid GCP region format (expected e.g. 'australia-southeast1').")
    return cleaned


def default_data_dir() -> Path:
    """Return isolated local plugin data directory outside any Git repository."""
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "spoolvane"
    return Path.home() / ".config" / "spoolvane"


def ensure_secure_data_dir(data_dir: Path) -> Path:
    """Create data directory with owner-only 0700 permissions."""
    resolved = data_dir.expanduser().resolve()
    resolved.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(resolved, 0o700)
    return resolved


def write_json_0600(target_path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write JSON file with strict 0600 owner-only permissions."""
    parent = ensure_secure_data_dir(target_path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_spoolvane_", dir=str(parent))
    tmp_path = Path(tmp_name)
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_path, target_path)
        if os.name == "posix":
            os.chmod(target_path, 0o600)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def is_mode_owner_only(path: Path) -> bool:
    """Check that POSIX group/other permission bits are all zero."""
    if os.name != "posix":
        return True
    mode = path.stat().st_mode & 0o777
    return (mode & 0o077) == 0


@dataclass(frozen=True)
class SpoolVaneConfig:
    data_dir: Path
    relay_url: str
    gcp_project: str
    gcp_region: str
    relay_url_error: str = ""

    @property
    def client_secret_path(self) -> Path:
        return self.data_dir / "client_secret.json"

    @property
    def oauth_tokens_path(self) -> Path:
        return self.data_dir / "oauth_tokens.json"

    @property
    def relay_config_path(self) -> Path:
        return self.data_dir / "relay_config.json"


def load_config(env: Mapping[str, str] | None = None) -> SpoolVaneConfig:
    """Load SpoolVane configuration from environment variables and relay_config.json."""
    source_env = os.environ if env is None else env
    raw_data_dir = clean_env_value(source_env.get("SPOOLVANE_DATA_DIR"))
    data_dir = Path(raw_data_dir).expanduser() if raw_data_dir else default_data_dir()

    saved_relay: dict[str, Any] = {}
    relay_cfg_file = data_dir / "relay_config.json"
    if relay_cfg_file.is_file():
        try:
            loaded = json.loads(relay_cfg_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                saved_relay = loaded
        except (OSError, json.JSONDecodeError):
            saved_relay = {}

    raw_relay_url = clean_env_value(source_env.get("SPOOLVANE_RELAY_URL")) or str(
        saved_relay.get("relay_url", "")
    ).strip()
    raw_project = clean_env_value(source_env.get("SPOOLVANE_GCP_PROJECT")) or str(
        saved_relay.get("gcp_project", "")
    ).strip()
    raw_region = (
        clean_env_value(source_env.get("SPOOLVANE_GCP_REGION"))
        or str(saved_relay.get("gcp_region", "")).strip()
        or DEFAULT_GCP_REGION
    )

    relay_url = ""
    relay_url_error = ""
    if raw_relay_url:
        try:
            relay_url = validate_relay_url(raw_relay_url)
        except ValueError as exc:
            relay_url_error = str(exc)

    try:
        gcp_project = validate_gcp_project(raw_project)
    except ValueError:
        gcp_project = ""

    try:
        gcp_region = validate_gcp_region(raw_region)
    except ValueError:
        gcp_region = DEFAULT_GCP_REGION

    return SpoolVaneConfig(
        data_dir=data_dir,
        relay_url=relay_url,
        gcp_project=gcp_project,
        gcp_region=gcp_region,
        relay_url_error=relay_url_error,
    )


def save_relay_settings(
    config: SpoolVaneConfig,
    relay_url: str,
    gcp_project: str = "",
    gcp_region: str = DEFAULT_GCP_REGION,
) -> Path:
    """Validate and save Cloud Run relay settings in SPOOLVANE_DATA_DIR/relay_config.json."""
    validated_url = validate_relay_url(relay_url)
    if not validated_url:
        raise ValueError("Relay URL cannot be empty.")
    validated_project = validate_gcp_project(gcp_project)
    validated_region = validate_gcp_region(gcp_region)

    payload = {
        "relay_url": validated_url,
        "gcp_project": validated_project,
        "gcp_region": validated_region,
    }
    write_json_0600(config.relay_config_path, payload)
    return config.relay_config_path
