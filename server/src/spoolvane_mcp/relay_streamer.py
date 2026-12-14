"""Zero-disk chunked video streaming pipe from Google Photos Picker (=dv) to YouTube Data API v3."""

from __future__ import annotations

import json
import re
import ssl
from dataclasses import dataclass
from typing import Any, BinaryIO, Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPSHandler, HTTPRedirectHandler, Request, build_opener

from spoolvane_mcp.config import redact_sensitive_text
from spoolvane_mcp.photos_picker import validate_photos_media_base_url

YOUTUBE_RESUMABLE_UPLOAD_URL = (
    "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status"
)
RESUMABLE_QUANTUM_BYTES = 262_144  # 256 KiB mandatory Google resumable upload quantum
DEFAULT_CHUNK_BYTES = 4 * 1024 * 1024  # 4 MiB (16 * 256 KiB)
MAX_CHUNK_BYTES = 32 * 1024 * 1024  # 32 MiB upper bound for bounded Cloud Run RAM
DEFAULT_YOUTUBE_CATEGORY_ID = "28"  # Science & Technology
MAX_YOUTUBE_TITLE_CHARS = 100
MAX_YOUTUBE_DESCRIPTION_BYTES = 5000
MAX_YOUTUBE_TOTAL_TAG_CHARS = 500

_GOOGLEUSERCONTENT_HOST_RE = re.compile(r"^([a-z0-9-]+\.)*googleusercontent\.com$", re.IGNORECASE)
_GOOGLEAPIS_HOST_RE = re.compile(r"^([a-z0-9-]+\.)*googleapis\.com$", re.IGNORECASE)
_CATEGORY_ID_RE = re.compile(r"^[0-9]{1,4}$")
_YOUTUBE_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,32}$")


@dataclass
class UpstreamVideoStream:
    """Wrapper around an open upstream HTTP video byte stream."""

    stream: BinaryIO
    content_type: str
    content_length: int | None

    def close(self) -> None:
        try:
            self.stream.close()
        except Exception:
            pass


@dataclass
class YouTubeHTTPResponse:
    """Normalized HTTP response returned by YouTube resumable upload requests."""

    status: int
    headers: dict[str, str]
    body: bytes

    def header(self, name: str) -> str:
        target = name.lower()
        for k, v in self.headers.items():
            if k.lower() == target:
                return v
        return ""


def validate_download_stream_url(download_url: str) -> str:
    """Validate that upstream URL is a strict *.googleusercontent.com HTTPS '=dv' video stream."""
    cleaned = download_url.strip()
    if not cleaned.endswith("=dv"):
        raise ValueError("Upstream video download_url must end with the '=dv' video stream parameter.")
    base_part = cleaned[:-3]
    validate_photos_media_base_url(base_part)
    return cleaned


def validate_youtube_upload_session_url(session_url: str) -> str:
    """Validate YouTube resumable upload Location URI against SSRF."""
    cleaned = session_url.strip()
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if parsed.scheme.lower() != "https" or not host or not _GOOGLEAPIS_HOST_RE.match(host):
        raise ValueError("Resumable upload session URI is not an allowlisted https://*.googleapis.com URL.")
    if parsed.username or parsed.password:
        raise ValueError("Resumable upload session URI must not contain embedded credentials.")
    return cleaned


def validate_redirect_target_url(new_url: str) -> str:
    """Allow upstream CDN redirects strictly to https://*.googleusercontent.com hosts."""
    cleaned = new_url.strip()
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if parsed.scheme.lower() != "https" or not host or not _GOOGLEUSERCONTENT_HOST_RE.match(host):
        raise PermissionError("Blocked unsafe upstream redirect target outside https://*.googleusercontent.com.")
    if parsed.username or parsed.password:
        raise PermissionError("Blocked upstream redirect containing embedded credentials.")
    return cleaned


def validate_private_video_metadata(metadata: Mapping[str, Any]) -> dict[str, Any]:
    """Validate YouTube snippet/status metadata and enforce privacyStatus='private'."""
    if not isinstance(metadata, Mapping):
        raise ValueError("Video metadata must be a JSON object.")

    raw_privacy = str(metadata.get("privacy_status", "private")).strip().lower()
    if raw_privacy != "private":
        raise ValueError(
            "SpoolVane enforces privacy_status='private' exclusively. "
            "Automatic public or unlisted uploads are prohibited."
        )

    title = str(metadata.get("title", "")).strip()
    if not title:
        raise ValueError("Video 'title' is required and cannot be empty.")
    if len(title) > MAX_YOUTUBE_TITLE_CHARS:
        raise ValueError(f"Video 'title' exceeds YouTube's {MAX_YOUTUBE_TITLE_CHARS}-character limit.")
    if "<" in title or ">" in title:
        raise ValueError("Video 'title' must not contain '<' or '>' characters (rejected by YouTube Data API v3).")

    description = str(metadata.get("description", ""))
    if len(description.encode("utf-8")) > MAX_YOUTUBE_DESCRIPTION_BYTES:
        raise ValueError(
            f"Video 'description' exceeds YouTube's {MAX_YOUTUBE_DESCRIPTION_BYTES}-byte UTF-8 limit."
        )
    if "<" in description or ">" in description:
        raise ValueError(
            "Video 'description' must not contain '<' or '>' characters (rejected by YouTube Data API v3)."
        )

    category_id = str(metadata.get("category_id", DEFAULT_YOUTUBE_CATEGORY_ID)).strip() or DEFAULT_YOUTUBE_CATEGORY_ID
    if not _CATEGORY_ID_RE.match(category_id):
        raise ValueError("Invalid YouTube 'category_id' (expected numeric category ID such as '28').")

    raw_tags = metadata.get("tags")
    cleaned_tags: list[str] = []
    if raw_tags is not None:
        if not isinstance(raw_tags, list) or not all(isinstance(t, str) for t in raw_tags):
            raise ValueError("'tags' must be a list of strings.")
        total_chars = 0
        for tag in raw_tags:
            stripped = tag.strip()
            if not stripped:
                continue
            if "<" in stripped or ">" in stripped:
                raise ValueError("YouTube tags must not contain '<' or '>' characters.")
            total_chars += len(stripped)
            cleaned_tags.append(stripped)
        if total_chars > MAX_YOUTUBE_TOTAL_TAG_CHARS:
            raise ValueError(
                f"Combined YouTube 'tags' length ({total_chars}) exceeds {MAX_YOUTUBE_TOTAL_TAG_CHARS} characters."
            )

    made_for_kids = metadata.get("self_declared_made_for_kids", False)
    if not isinstance(made_for_kids, bool):
        raise ValueError("'self_declared_made_for_kids' must be a boolean.")

    default_language = str(metadata.get("default_language", "")).strip()

    snippet: dict[str, Any] = {
        "title": title,
        "description": description,
        "categoryId": category_id,
    }
    if cleaned_tags:
        snippet["tags"] = cleaned_tags
    if default_language:
        snippet["defaultLanguage"] = default_language
        snippet["defaultAudioLanguage"] = default_language

    status: dict[str, Any] = {
        "privacyStatus": "private",
        "selfDeclaredMadeForKids": made_for_kids,
    }
    return {"snippet": snippet, "status": status}


class _SafeGoogleUserContentRedirectHandler(HTTPRedirectHandler):
    """Permits CDN redirects strictly within https://*.googleusercontent.com."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        validate_redirect_target_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _NoRedirectHandler(HTTPRedirectHandler):
    """Disables automatic redirect handling so HTTP 308 Resume Incomplete is preserved."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None

    def http_error_308(self, req, fp, code, msg, headers):  # type: ignore[override]
        raise HTTPError(req.full_url, code, msg, headers, fp)


def default_open_upstream_stream(
    download_url: str,
    access_token: str,
    timeout: int = 60,
) -> UpstreamVideoStream:
    """Open an authenticated HTTPS read stream from Google Photos (=dv) with SSRF redirect guard."""
    validated_url = validate_download_stream_url(download_url)
    ctx = ssl.create_default_context()
    opener = build_opener(HTTPSHandler(context=ctx), _SafeGoogleUserContentRedirectHandler())
    req = Request(
        validated_url,
        headers={"Authorization": f"Bearer {access_token}"},
        method="GET",
    )
    try:
        resp = opener.open(req, timeout=timeout)
    except HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            body = ""
        raise RuntimeError(
            f"Upstream Google Photos stream HTTP {exc.code}: {redact_sensitive_text(body or str(exc))}"
        ) from exc
    except URLError as exc:
        raise RuntimeError(
            f"Upstream Google Photos network error: {redact_sensitive_text(str(exc))}"
        ) from exc

    raw_ctype = str(resp.headers.get("Content-Type", "video/mp4")).split(";", 1)[0].strip().lower()
    content_type = raw_ctype if raw_ctype.startswith("video/") else "video/mp4"
    raw_clen = resp.headers.get("Content-Length")
    content_length: int | None = None
    if raw_clen is not None and str(raw_clen).strip().isdigit():
        parsed_len = int(str(raw_clen).strip())
        if parsed_len > 0:
            content_length = parsed_len

    return UpstreamVideoStream(
        stream=resp,
        content_type=content_type,
        content_length=content_length,
    )


def default_send_youtube_request(
    req: Request,
    timeout: int = 120,
) -> YouTubeHTTPResponse:
    """Send a YouTube Data API v3 request without auto-redirecting HTTP 308 Resume Incomplete."""
    ctx = ssl.create_default_context()
    opener = build_opener(HTTPSHandler(context=ctx), _NoRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            headers = {k: v for k, v in resp.headers.items()}
            return YouTubeHTTPResponse(
                status=int(resp.status),
                headers=headers,
                body=resp.read(),
            )
    except HTTPError as exc:
        headers = {k: v for k, v in exc.headers.items()} if exc.headers else {}
        body = b""
        try:
            body = exc.read()
        except Exception:
            body = b""
        if exc.code == 308:
            return YouTubeHTTPResponse(status=308, headers=headers, body=body)
        err_text = redact_sensitive_text(body.decode("utf-8", errors="replace") or str(exc))
        raise RuntimeError(f"YouTube Data API v3 HTTP {exc.code}: {err_text}") from exc
    except URLError as exc:
        raise RuntimeError(
            f"Network error contacting YouTube Data API v3: {redact_sensitive_text(str(exc))}"
        ) from exc


def _wipe_bytearray(buf: bytearray) -> None:
    """Overwrite mutable buffer bytes in place with zeroes before releasing."""
    if len(buf) > 0:
        buf[:] = b"\x00" * len(buf)
        buf.clear()


def _fill_buffer(stream: BinaryIO, buf: bytearray, target_bytes: int) -> None:
    """Read from stream until len(buf) == target_bytes or EOF."""
    while len(buf) < target_bytes:
        remaining = target_bytes - len(buf)
        piece = stream.read(min(65536, remaining))
        if not piece:
            break
        buf.extend(piece)


def stream_video_to_youtube(
    download_url: str,
    access_token: str,
    metadata: Mapping[str, Any],
    chunk_size: int = DEFAULT_CHUNK_BYTES,
    open_source_fn: Callable[[str, str, int], UpstreamVideoStream] = default_open_upstream_stream,
    send_youtube_fn: Callable[[Request, int], YouTubeHTTPResponse] = default_send_youtube_request,
    timeout: int = 120,
) -> dict[str, Any]:
    """Stream video chunks in RAM directly from Google Photos (=dv) to YouTube as Private."""
    validated_download_url = validate_download_stream_url(download_url)
    token = access_token.strip()
    if not token:
        raise ValueError("OAuth access_token is required.")

    if (
        isinstance(chunk_size, bool)
        or not isinstance(chunk_size, int)
        or chunk_size < RESUMABLE_QUANTUM_BYTES
        or chunk_size > MAX_CHUNK_BYTES
        or (chunk_size % RESUMABLE_QUANTUM_BYTES) != 0
    ):
        raise ValueError(
            f"chunk_size must be an integer multiple of {RESUMABLE_QUANTUM_BYTES} bytes (up to {MAX_CHUNK_BYTES})."
        )

    yt_body_obj = validate_private_video_metadata(metadata)
    upstream = open_source_fn(validated_download_url, token, timeout)

    chunk_buf = bytearray()
    buffers_wiped = 0
    try:
        # Pre-fill first chunk + 1-byte lookahead BEFORE initializing a YouTube upload session
        # so an empty upstream stream fails fast without creating an orphaned YouTube session.
        _fill_buffer(upstream.stream, chunk_buf, chunk_size)
        if len(chunk_buf) == 0:
            raise RuntimeError("Upstream Google Photos video stream returned 0 bytes.")

        init_headers: dict[str, str] = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "X-Upload-Content-Type": upstream.content_type,
        }
        if upstream.content_length is not None:
            init_headers["X-Upload-Content-Length"] = str(upstream.content_length)

        init_req = Request(
            YOUTUBE_RESUMABLE_UPLOAD_URL,
            data=json.dumps(yt_body_obj).encode("utf-8"),
            headers=init_headers,
            method="POST",
        )
        init_resp = send_youtube_fn(init_req, timeout)
        if init_resp.status not in (200, 201):
            raise RuntimeError(f"Unexpected YouTube session init status: HTTP {init_resp.status}")

        session_url = validate_youtube_upload_session_url(init_resp.header("Location"))

        offset = 0
        chunks_uploaded = 0
        final_response_body = b""

        while True:
            next_byte = upstream.stream.read(1) if len(chunk_buf) == chunk_size else b""
            is_final = len(next_byte) == 0
            chunk_len = len(chunk_buf)
            end_byte = offset + chunk_len - 1

            if is_final:
                total_label = str(offset + chunk_len)
            elif upstream.content_length is not None:
                total_label = str(upstream.content_length)
            else:
                total_label = "*"

            put_headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": upstream.content_type,
                "Content-Length": str(chunk_len),
                "Content-Range": f"bytes {offset}-{end_byte}/{total_label}",
            }
            put_req = Request(
                session_url,
                data=bytes(chunk_buf),
                headers=put_headers,
                method="PUT",
            )
            put_resp = send_youtube_fn(put_req, timeout)

            # Wipe buffer immediately in memory after transmission
            _wipe_bytearray(chunk_buf)
            buffers_wiped += 1
            chunks_uploaded += 1
            offset += chunk_len

            if is_final:
                if put_resp.status not in (200, 201):
                    raise RuntimeError(
                        f"Final YouTube upload chunk did not complete (expected HTTP 200/201, got {put_resp.status})."
                    )
                final_response_body = put_resp.body
                break

            if put_resp.status != 308:
                raise RuntimeError(
                    f"Intermediate YouTube upload chunk expected HTTP 308 Resume Incomplete, got {put_resp.status}."
                )

            # Seed next buffer with the 1-byte lookahead and fill up to chunk_size
            chunk_buf.extend(next_byte)
            _fill_buffer(upstream.stream, chunk_buf, chunk_size)

        parsed_video = json.loads(final_response_body.decode("utf-8")) if final_response_body else {}
        video_id = str(parsed_video.get("id", "")).strip()
        if not video_id or not _YOUTUBE_VIDEO_ID_RE.match(video_id):
            raise RuntimeError("YouTube upload completed without returning a valid video ID.")

        return {
            "video_id": video_id,
            "privacy_status": "private",
            "bytes_transferred": offset,
            "chunks_uploaded": chunks_uploaded,
            "buffers_wiped": buffers_wiped,
            "studio_edit_url": f"https://studio.youtube.com/video/{video_id}/edit",
        }
    finally:
        _wipe_bytearray(chunk_buf)
        upstream.close()
