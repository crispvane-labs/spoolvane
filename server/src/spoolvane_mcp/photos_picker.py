"""Google Photos Picker API v1 zero-disk session and picked-video inspector."""

from __future__ import annotations

import json
import re
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

from spoolvane_mcp.config import SpoolVaneConfig, load_config, redact_sensitive_text
from spoolvane_mcp.oauth_setup import get_valid_access_token

PHOTOS_PICKER_API_BASE = "https://photospicker.googleapis.com/v1"
MAX_PICKER_ITEMS_LIMIT = 2000

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]{4,256}$")
_GOOGLEUSERCONTENT_HOST_RE = re.compile(r"^([a-z0-9-]+\.)*googleusercontent\.com$", re.IGNORECASE)
_GOOGLE_PICKER_HOST_RE = re.compile(r"^([a-z0-9-]+\.)*google\.com$", re.IGNORECASE)
_DURATION_SECONDS_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)s$")


def validate_session_id(session_id: str) -> str:
    """Validate Picker session ID to prevent path traversal or query injection."""
    cleaned = session_id.strip()
    if not cleaned or not _SESSION_ID_RE.match(cleaned):
        raise ValueError(
            "Invalid session_id format (expected 4-256 alphanumeric, dot, underscore, or hyphen characters)."
        )
    if ".." in cleaned:
        raise ValueError("Invalid session_id: '..' path segments are not allowed.")
    return cleaned


def validate_photos_media_base_url(base_url: str) -> str:
    """Enforce strict SSRF host allowlist (*.googleusercontent.com over HTTPS) on Picker baseUrl."""
    cleaned = base_url.strip()
    if not cleaned:
        raise ValueError("Media item baseUrl is empty.")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https":
        raise ValueError("Media item baseUrl must use https://.")
    if parsed.username or parsed.password:
        raise ValueError("Media item baseUrl must not include embedded credentials.")
    host = (parsed.hostname or "").lower()
    if not host or not _GOOGLEUSERCONTENT_HOST_RE.match(host):
        raise ValueError("Media item baseUrl host is not an allowlisted *.googleusercontent.com domain.")
    if parsed.query or parsed.fragment:
        raise ValueError("Media item baseUrl must not contain query parameters or fragments.")
    return cleaned


def build_video_download_url(base_url: str) -> str:
    """Validate Picker baseUrl and append '=dv' video stream download parameter."""
    validated = validate_photos_media_base_url(base_url)
    return f"{validated}=dv"


def _validate_picker_uri(picker_uri: str) -> str:
    cleaned = picker_uri.strip()
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if parsed.scheme.lower() != "https" or not host or not _GOOGLE_PICKER_HOST_RE.match(host):
        raise ValueError("Unexpected pickerUri returned by Google Photos Picker API.")
    return cleaned


def _parse_proto_duration_seconds(raw: Any) -> float | None:
    if raw is None:
        return None
    text = str(raw).strip()
    match = _DURATION_SECONDS_RE.match(text)
    if not match:
        return None
    return float(match.group(1))


def _normalize_session_payload(payload: dict[str, Any]) -> dict[str, Any]:
    session_id = validate_session_id(str(payload.get("id", "")))
    raw_uri = str(payload.get("pickerUri", "")).strip()
    picker_uri = _validate_picker_uri(raw_uri) if raw_uri else ""
    autoclose_uri = f"{picker_uri.rstrip('/')}/autoclose" if picker_uri else ""
    polling = payload.get("pollingConfig") if isinstance(payload.get("pollingConfig"), dict) else {}

    return {
        "session_id": session_id,
        "picker_uri": picker_uri,
        "picker_uri_autoclose": autoclose_uri,
        "media_items_set": bool(payload.get("mediaItemsSet", False)),
        "poll_interval_seconds": _parse_proto_duration_seconds(polling.get("pollInterval")) or 5.0,
        "timeout_seconds": _parse_proto_duration_seconds(polling.get("timeoutIn")),
        "expire_time": str(payload.get("expireTime", "")),
    }


def _normalize_video_item(
    item: dict[str, Any],
    include_stream_urls: bool = False,
) -> dict[str, Any]:
    media_file = item.get("mediaFile") if isinstance(item.get("mediaFile"), dict) else {}
    meta = (
        media_file.get("mediaFileMetadata")
        if isinstance(media_file.get("mediaFileMetadata"), dict)
        else {}
    )
    video_meta = meta.get("videoMetadata") if isinstance(meta.get("videoMetadata"), dict) else {}

    raw_base_url = str(media_file.get("baseUrl", "")).strip()
    processing_status = str(video_meta.get("processingStatus", "UNSPECIFIED")).strip().upper()
    download_url = ""
    base_url_valid = False
    url_issue = ""
    if raw_base_url:
        try:
            download_url = build_video_download_url(raw_base_url)
            base_url_valid = True
        except ValueError as exc:
            url_issue = str(exc)
    else:
        url_issue = "Missing mediaFile.baseUrl."

    ready_for_stream = (processing_status == "READY") and base_url_valid

    record: dict[str, Any] = {
        "media_item_id": str(item.get("id", "")).strip(),
        "type": str(item.get("type", "")).strip().upper(),
        "filename": str(media_file.get("filename", "")).strip(),
        "mime_type": str(media_file.get("mimeType", "")).strip(),
        "create_time": str(item.get("createTime", "")).strip(),
        "width": meta.get("width"),
        "height": meta.get("height"),
        "fps": video_meta.get("fps"),
        "processing_status": processing_status,
        "ready_for_stream": ready_for_stream,
    }
    if url_issue and not base_url_valid:
        record["stream_issue"] = url_issue
    if include_stream_urls and download_url:
        record["download_url"] = download_url
    return record


class PhotosPickerClient:
    """Zero-disk REST client for Google Photos Picker API v1."""

    def __init__(
        self,
        config: SpoolVaneConfig | None = None,
        token_provider: Callable[[], str] | None = None,
        api_base: str = PHOTOS_PICKER_API_BASE,
        transport: Callable[[Request, int], bytes] | None = None,
    ) -> None:
        self.config = load_config() if config is None else config
        self._token_provider = token_provider
        self.api_base = api_base.rstrip("/")
        self._transport = transport

    def _get_token(self) -> str:
        if self._token_provider is not None:
            return self._token_provider()
        return get_valid_access_token(self.config.data_dir)

    def _request_json(
        self,
        method: str,
        path: str,
        query: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
        timeout: int = 30,
    ) -> dict[str, Any]:
        token = self._get_token()
        url = f"{self.api_base}/{path.lstrip('/')}"
        if query:
            url = f"{url}?{urlencode(query)}"

        encoded_body: bytes | None = None
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }
        if body is not None:
            encoded_body = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"

        req = Request(url, data=encoded_body, headers=headers, method=method)
        try:
            if self._transport is not None:
                raw = self._transport(req, timeout).decode("utf-8")
            else:
                with urlopen(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8")
            if not raw.strip():
                return {}
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                err_body = ""
            safe_msg = redact_sensitive_text(err_body or str(exc))
            raise RuntimeError(f"Google Photos Picker API HTTP {exc.code}: {safe_msg}") from exc
        except URLError as exc:
            raise RuntimeError(
                f"Network error contacting Google Photos Picker API: {redact_sensitive_text(str(exc))}"
            ) from exc

    def create_session(self, max_item_count: int | None = None) -> dict[str, Any]:
        """Create a new Google Photos Picker session and return pickerUri + polling guidance."""
        body: dict[str, Any] = {}
        if max_item_count is not None:
            if isinstance(max_item_count, bool) or not isinstance(max_item_count, int):
                raise ValueError("'max_item_count' must be an integer.")
            if max_item_count < 1 or max_item_count > MAX_PICKER_ITEMS_LIMIT:
                raise ValueError(
                    f"'max_item_count' must be between 1 and {MAX_PICKER_ITEMS_LIMIT}."
                )
            body["pickingConfig"] = {"maxItemCount": str(max_item_count)}

        resp = self._request_json("POST", "sessions", body=body)
        normalized = _normalize_session_payload(resp)
        normalized["instructions"] = (
            "Open picker_uri (or picker_uri_autoclose) in your browser, select the Google Photos videos "
            "you want to transfer to YouTube Studio, click Done, and then call list_picked_videos with session_id."
        )
        return normalized

    def get_session(self, session_id: str) -> dict[str, Any]:
        """Fetch session status (checking whether mediaItemsSet is true)."""
        valid_id = validate_session_id(session_id)
        resp = self._request_json("GET", f"sessions/{valid_id}")
        return _normalize_session_payload(resp)

    def list_picked_videos(
        self,
        session_id: str,
        max_items: int = 100,
        include_stream_urls: bool = False,
    ) -> dict[str, Any]:
        """List user-picked videos for a completed Picker session without downloading files."""
        valid_id = validate_session_id(session_id)
        if isinstance(max_items, bool) or not isinstance(max_items, int) or max_items < 1 or max_items > 500:
            raise ValueError("'max_items' must be an integer between 1 and 500.")

        session_info = self.get_session(valid_id)
        if not session_info["media_items_set"]:
            return {
                "session_id": valid_id,
                "media_items_set": False,
                "picker_uri": session_info["picker_uri"],
                "poll_interval_seconds": session_info["poll_interval_seconds"],
                "video_count": 0,
                "ready_video_count": 0,
                "skipped_non_video_count": 0,
                "videos": [],
                "status_message": (
                    "User selection is not finalized yet (media_items_set=false). "
                    "Select your videos in picker_uri and click Done, then retry."
                ),
            }

        videos: list[dict[str, Any]] = []
        skipped_non_videos = 0
        page_token = ""

        while len(videos) < max_items:
            remaining = max_items - len(videos)
            page_size = min(100, remaining)
            query: dict[str, str] = {
                "sessionId": valid_id,
                "pageSize": str(page_size),
            }
            if page_token:
                query["pageToken"] = page_token

            resp = self._request_json("GET", "mediaItems", query=query)
            raw_items = resp.get("mediaItems")
            if isinstance(raw_items, list):
                for raw_item in raw_items:
                    if not isinstance(raw_item, dict):
                        continue
                    item_type = str(raw_item.get("type", "")).strip().upper()
                    if item_type != "VIDEO":
                        skipped_non_videos += 1
                        continue
                    videos.append(
                        _normalize_video_item(raw_item, include_stream_urls=include_stream_urls)
                    )
                    if len(videos) >= max_items:
                        break

            page_token = str(resp.get("nextPageToken", "")).strip()
            if not page_token:
                break

        ready_count = sum(1 for v in videos if v.get("ready_for_stream"))
        return {
            "session_id": valid_id,
            "media_items_set": True,
            "video_count": len(videos),
            "ready_video_count": ready_count,
            "skipped_non_video_count": skipped_non_videos,
            "videos": videos,
        }

    def delete_session(self, session_id: str) -> dict[str, Any]:
        """Delete and invalidate a Google Photos Picker session."""
        valid_id = validate_session_id(session_id)
        self._request_json("DELETE", f"sessions/{valid_id}")
        return {
            "session_id": valid_id,
            "deleted": True,
        }
