"""Stateless, zero-disk Google Cloud Run HTTP relay service for SpoolVane."""

from __future__ import annotations

import json
import logging
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Mapping

# Ensure spoolvane_mcp is importable whether run from repo root or /app container
_REPO_SRC = Path(__file__).resolve().parent.parent / "server" / "src"
if _REPO_SRC.is_dir() and str(_REPO_SRC) not in sys.path:
    sys.path.insert(0, str(_REPO_SRC))

from spoolvane_mcp import __version__  # noqa: E402
from spoolvane_mcp.config import redact_sensitive_text  # noqa: E402
from spoolvane_mcp.relay_streamer import (  # noqa: E402
    DEFAULT_CHUNK_BYTES,
    stream_video_to_youtube,
)
from spoolvane_mcp.thumbnails import (  # noqa: E402
    decode_base64_thumbnail,
    generate_thumbnail_png_bytes,
    upload_thumbnail_to_youtube,
)

logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] spoolvane-relay: %(message)s",
)
logger = logging.getLogger("spoolvane-relay")

GOOGLE_ACCESS_TOKEN_HEADER = "X-SpoolVane-Google-Access-Token"
MAX_RELAY_JSON_BYTES = 512 * 1024  # 512 KiB cap for /v1/relay/youtube control JSON
MAX_THUMBNAIL_JSON_BYTES = 3 * 1024 * 1024  # 3 MiB cap for /v1/relay/thumbnail (<=2 MiB base64 image)


def _get_header_ci(headers: Mapping[str, str], target_name: str) -> str:
    lower = target_name.lower()
    for key, val in headers.items():
        if key.lower() == lower:
            return str(val).strip()
    return ""


def process_relay_http_request(
    method: str,
    path: str,
    headers: Mapping[str, str],
    body_bytes: bytes,
    streamer_fn: Callable[..., dict[str, Any]] = stream_video_to_youtube,
    thumbnail_uploader_fn: Callable[..., dict[str, Any]] = upload_thumbnail_to_youtube,
) -> tuple[int, dict[str, Any]]:
    """Pure, deterministic HTTP request router for Cloud Run relay endpoints."""
    clean_method = method.upper().strip()
    clean_path = path.split("?", 1)[0].rstrip("/") or "/"

    if clean_path in ("/healthz", "/health", "/v1/health"):
        if clean_method != "GET":
            return 405, {"error": "Method not allowed; expected GET."}
        return 200, {
            "status": "ok",
            "service": "spoolvane-relay",
            "version": __version__,
            "stateless": True,
            "zero_disk": True,
        }

    if clean_path not in ("/v1/relay/youtube", "/v1/relay/thumbnail"):
        return 404, {"error": "Endpoint not found."}

    if clean_method != "POST":
        return 405, {"error": "Method not allowed; expected POST."}

    max_bytes = (
        MAX_THUMBNAIL_JSON_BYTES if clean_path == "/v1/relay/thumbnail" else MAX_RELAY_JSON_BYTES
    )
    if len(body_bytes) > max_bytes:
        return 413, {"error": f"Request payload exceeds {max_bytes}-byte limit."}

    ctype = _get_header_ci(headers, "Content-Type").lower()
    if ctype and not ctype.startswith("application/json"):
        return 415, {"error": "Content-Type must be application/json."}

    oauth_token = _get_header_ci(headers, GOOGLE_ACCESS_TOKEN_HEADER)
    if not oauth_token:
        return 401, {
            "error": f"Missing required {GOOGLE_ACCESS_TOKEN_HEADER} header.",
        }

    try:
        payload = json.loads(body_bytes.decode("utf-8") if body_bytes else "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return 400, {"error": "Malformed JSON request body."}

    if not isinstance(payload, dict):
        return 400, {"error": "Request body must be a JSON object."}

    try:
        if clean_path == "/v1/relay/youtube":
            allowed_keys = {"download_url", "metadata", "chunk_size"}
            unknown = set(payload.keys()) - allowed_keys
            if unknown:
                return 400, {"error": f"Unsupported request field(s): {', '.join(sorted(unknown))}"}

            download_url = payload.get("download_url")
            if not isinstance(download_url, str) or not download_url.strip():
                return 400, {"error": "'download_url' is required and must be a non-empty string."}

            metadata = payload.get("metadata")
            if not isinstance(metadata, dict):
                return 400, {"error": "'metadata' is required and must be a JSON object."}

            chunk_size = payload.get("chunk_size", DEFAULT_CHUNK_BYTES)
            result = streamer_fn(
                download_url=download_url,
                access_token=oauth_token,
                metadata=metadata,
                chunk_size=chunk_size,
            )
            return 200, result

        # /v1/relay/thumbnail: either cloud-renders 1280x720 PNG in RAM or sanitizes base64 PNG/JPEG
        allowed_thumb_keys = {
            "video_id",
            "title",
            "subtitle",
            "badge_text",
            "theme",
            "image_base64",
        }
        unknown_t = set(payload.keys()) - allowed_thumb_keys
        if unknown_t:
            return 400, {"error": f"Unsupported request field(s): {', '.join(sorted(unknown_t))}"}

        video_id = payload.get("video_id")
        if not isinstance(video_id, str) or not video_id.strip():
            return 400, {"error": "'video_id' is required and must be a non-empty string."}

        raw_b64 = payload.get("image_base64")
        if isinstance(raw_b64, str) and raw_b64.strip():
            img_bytes, _ = decode_base64_thumbnail(raw_b64)
        else:
            title = str(payload.get("title", "")).strip()
            if not title:
                return 400, {
                    "error": "Provide either 'title' (for cloud-rendered 1280x720 PNG) or 'image_base64'."
                }
            img_bytes = generate_thumbnail_png_bytes(
                title=title,
                subtitle=str(payload.get("subtitle", "")),
                badge_text=str(payload.get("badge_text", "VIDEO GUIDE")),
                theme=str(payload.get("theme", "midnight_cyan")),
            )

        thumb_res = thumbnail_uploader_fn(
            video_id=video_id,
            access_token=oauth_token,
            image_bytes=img_bytes,
        )
        return 200, thumb_res

    except ValueError as exc:
        return 400, {"error": redact_sensitive_text(str(exc))}
    except PermissionError as exc:
        return 403, {"error": redact_sensitive_text(str(exc))}
    except RuntimeError as exc:
        safe_err = redact_sensitive_text(str(exc))
        logger.error("Upstream/downstream relay failed: %s", safe_err)
        return 502, {"error": safe_err}
    except Exception as exc:
        safe_err = redact_sensitive_text(str(exc))
        logger.error("Unexpected relay failure: %s", safe_err)
        return 500, {"error": "Internal relay failure."}


class CloudRunRelayHTTPHandler(BaseHTTPRequestHandler):
    """HTTP handler wired to process_relay_http_request with zero token logging."""

    server_version = "SpoolVaneRelay/0.5"
    sys_version = ""

    def _dispatch(self) -> None:
        raw_len = self.headers.get("Content-Length", "0").strip()
        if not raw_len.isdigit():
            self._write_json(400, {"error": "Invalid Content-Length header."})
            return

        length = int(raw_len)
        clean_path = self.path.split("?", 1)[0].rstrip("/") or "/"
        max_bytes = (
            MAX_THUMBNAIL_JSON_BYTES
            if clean_path == "/v1/relay/thumbnail"
            else MAX_RELAY_JSON_BYTES
        )
        if length > max_bytes:
            self._write_json(
                413,
                {"error": f"Request payload exceeds {max_bytes}-byte limit."},
            )
            return

        body = self.rfile.read(length) if length > 0 else b""
        hdr_map = {k: v for k, v in self.headers.items()}
        status, resp_payload = process_relay_http_request(
            method=self.command,
            path=self.path,
            headers=hdr_map,
            body_bytes=body,
        )
        self._write_json(status, resp_payload)

    def _write_json(self, status: int, payload: Mapping[str, Any]) -> None:
        encoded = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch()

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch()

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch()

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch()

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        route = self.path.split("?", 1)[0]
        logger.info("%s %s", self.command, route)


def run_server(host: str = "0.0.0.0", port: int | None = None) -> None:
    resolved_port = int(os.environ.get("PORT", "8080")) if port is None else port
    httpd = ThreadingHTTPServer((host, resolved_port), CloudRunRelayHTTPHandler)
    logger.info("SpoolVane stateless Cloud Run relay v%s listening on %s:%d", __version__, host, resolved_port)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    run_server()
