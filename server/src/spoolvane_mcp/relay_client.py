"""Dual-mode Cloud Run IAM OIDC client and zero-disk local_ram transfer orchestrator."""

from __future__ import annotations

import json
import subprocess
from typing import Any, Callable, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from spoolvane_mcp.config import (
    LOCAL_RAM_RELAY_MODE,
    SpoolVaneConfig,
    load_config,
    redact_sensitive_text,
    validate_relay_url,
)
from spoolvane_mcp.oauth_setup import get_valid_access_token
from spoolvane_mcp.photos_picker import PhotosPickerClient, validate_session_id
from spoolvane_mcp.relay_streamer import DEFAULT_CHUNK_BYTES, stream_video_to_youtube
from spoolvane_mcp.thumbnails import (
    THUMBNAIL_THEMES,
    decode_base64_thumbnail,
    generate_thumbnail_png_bytes,
    sanitize_and_validate_thumbnail_bytes,
    upload_thumbnail_to_youtube,
    validate_youtube_video_id,
)
from spoolvane_mcp.youtube_metadata import build_validated_video_metadata

GOOGLE_ACCESS_TOKEN_HEADER = "X-SpoolVane-Google-Access-Token"
MAX_BATCH_TRANSFER_VIDEOS = 50


def _default_subprocess_runner(cmd: list[str], timeout: int) -> tuple[int, str, str]:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def mint_cloud_run_oidc_token(
    relay_url: str,
    runner_fn: Callable[[list[str], int], tuple[int, str, str]] = _default_subprocess_runner,
    timeout: int = 20,
) -> str:
    """Mint a short-lived Google Cloud OIDC identity token for an IAM-protected Cloud Run service.

    Tries `--audiences=<relay_url>` first (Service Account credentials) and falls back
    automatically to `gcloud auth print-identity-token` (human `gcloud auth login` credentials).
    """
    validated_url = validate_relay_url(relay_url)
    if not validated_url or validated_url == LOCAL_RAM_RELAY_MODE:
        raise ValueError("mint_cloud_run_oidc_token requires an https://*.run.app Cloud Run URL.")

    rc, out, err = runner_fn(
        ["gcloud", "auth", "print-identity-token", f"--audiences={validated_url}"],
        timeout,
    )
    if rc != 0:
        # Human user accounts on gcloud do not accept --audiences; retry standard user ID token
        rc2, out2, err2 = runner_fn(["gcloud", "auth", "print-identity-token"], timeout)
        if rc2 != 0:
            safe_err = redact_sensitive_text((err2 or err or "gcloud failed").strip())
            raise RuntimeError(
                f"Unable to mint Cloud Run IAM identity token via gcloud: {safe_err}"
            )
        out = out2

    token = out.strip().splitlines()[0].strip() if out.strip() else ""
    if not token or " " in token:
        raise RuntimeError("gcloud returned an empty or malformed OIDC identity token.")
    return token


def _default_relay_http_sender(req: Request, timeout: int) -> tuple[int, bytes]:
    try:
        with urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read()
    except HTTPError as exc:
        body = b""
        try:
            body = exc.read()
        except Exception:
            body = b""
        return int(exc.code), body
    except URLError as exc:
        raise RuntimeError(
            f"Network error contacting Cloud Run relay: {redact_sensitive_text(str(exc))}"
        ) from exc


class SpoolVaneRelayClient:
    """Orchestrates zero-disk video transfers from Google Photos Picker to YouTube Studio."""

    def __init__(
        self,
        config: SpoolVaneConfig | None = None,
        picker_client: PhotosPickerClient | None = None,
        oauth_token_provider: Callable[[], str] | None = None,
        oidc_token_provider: Callable[[str], str] = mint_cloud_run_oidc_token,
        relay_http_sender: Callable[[Request, int], tuple[int, bytes]] = _default_relay_http_sender,
        local_streamer_fn: Callable[..., dict[str, Any]] = stream_video_to_youtube,
        local_thumbnail_uploader_fn: Callable[..., dict[str, Any]] = upload_thumbnail_to_youtube,
    ) -> None:
        self.config = load_config() if config is None else config
        self.picker = PhotosPickerClient(self.config) if picker_client is None else picker_client
        self._oauth_token_provider = oauth_token_provider
        self._oidc_token_provider = oidc_token_provider
        self._relay_http_sender = relay_http_sender
        self._local_streamer_fn = local_streamer_fn
        self._local_thumbnail_uploader_fn = local_thumbnail_uploader_fn

    def _get_oauth_token(self) -> str:
        if self._oauth_token_provider is not None:
            return self._oauth_token_provider()
        return get_valid_access_token(self.config.data_dir)

    def _resolve_relay_mode(self) -> tuple[str, str]:
        if self.config.relay_url_error:
            raise ValueError(f"Invalid relay configuration: {self.config.relay_url_error}")
        if not self.config.relay_url:
            raise RuntimeError(
                "Relay is not configured yet. Run `spoolvane-cli configure-relay --relay-url https://<service>.a.run.app` "
                "(or `--relay-url local_ram`)."
            )
        if self.config.relay_url == LOCAL_RAM_RELAY_MODE:
            return LOCAL_RAM_RELAY_MODE, ""
        return "cloud_run", validate_relay_url(self.config.relay_url)

    def _invoke_cloud_run_single(
        self,
        relay_url: str,
        oidc_token: str,
        oauth_token: str,
        download_url: str,
        metadata_for_relay: dict[str, Any],
        chunk_size: int = DEFAULT_CHUNK_BYTES,
        timeout: int = 600,
    ) -> dict[str, Any]:
        endpoint = f"{relay_url.rstrip('/')}/v1/relay/youtube"
        payload_bytes = json.dumps(
            {
                "download_url": download_url,
                "metadata": metadata_for_relay,
                "chunk_size": chunk_size,
            }
        ).encode("utf-8")

        req = Request(
            endpoint,
            data=payload_bytes,
            headers={
                "Authorization": f"Bearer {oidc_token}",
                GOOGLE_ACCESS_TOKEN_HEADER: oauth_token,
                "Content-Type": "application/json; charset=utf-8",
                "Accept": "application/json",
            },
            method="POST",
        )
        status, resp_bytes = self._relay_http_sender(req, timeout)
        raw_text = resp_bytes.decode("utf-8", errors="replace") if resp_bytes else "{}"
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            parsed = {"error": redact_sensitive_text(raw_text)}

        if status != 200 or not isinstance(parsed, dict):
            err_msg = redact_sensitive_text(
                str(parsed.get("error", raw_text)) if isinstance(parsed, dict) else raw_text
            )
            raise RuntimeError(f"Cloud Run relay HTTP {status}: {err_msg}")
        return parsed

    def set_video_thumbnail(
        self,
        video_id: str,
        title: str = "",
        subtitle: str = "",
        badge_text: str = "VIDEO GUIDE",
        theme: str = "midnight_cyan",
        image_base64: str = "",
    ) -> dict[str, Any]:
        """Generate a 1280x720 zero-EXIF PNG (or sanitize base64 PNG/JPEG) and set YouTube thumbnail."""
        valid_vid = validate_youtube_video_id(video_id)
        if not image_base64.strip() and not title.strip():
            raise ValueError("Provide either 'title' (for 1280x720 procedural PNG) or 'image_base64'.")
        if not image_base64.strip() and theme not in THUMBNAIL_THEMES:
            raise ValueError(
                f"Unsupported thumbnail theme '{theme}' (choose from {', '.join(sorted(THUMBNAIL_THEMES))})."
            )

        relay_mode, relay_url = self._resolve_relay_mode()
        oauth_token = self._get_oauth_token()

        if relay_mode == "cloud_run":
            oidc_token = self._oidc_token_provider(relay_url)
            endpoint = f"{relay_url.rstrip('/')}/v1/relay/thumbnail"
            body_obj: dict[str, Any] = {"video_id": valid_vid}
            if image_base64.strip():
                # Validate & strip EXIF/PNG text chunks locally before transmitting base64
                sanitized, _ = decode_base64_thumbnail(image_base64)
                import base64 as _b64

                body_obj["image_base64"] = _b64.b64encode(sanitized).decode("ascii")
            else:
                body_obj.update(
                    {
                        "title": title.strip(),
                        "subtitle": subtitle,
                        "badge_text": badge_text,
                        "theme": theme,
                    }
                )
            req = Request(
                endpoint,
                data=json.dumps(body_obj).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {oidc_token}",
                    GOOGLE_ACCESS_TOKEN_HEADER: oauth_token,
                    "Content-Type": "application/json; charset=utf-8",
                    "Accept": "application/json",
                },
                method="POST",
            )
            status, resp_bytes = self._relay_http_sender(req, 120)
            raw_text = resp_bytes.decode("utf-8", errors="replace") if resp_bytes else "{}"
            try:
                parsed = json.loads(raw_text)
            except json.JSONDecodeError:
                parsed = {"error": redact_sensitive_text(raw_text)}
            if status != 200 or not isinstance(parsed, dict):
                err_msg = redact_sensitive_text(
                    str(parsed.get("error", raw_text)) if isinstance(parsed, dict) else raw_text
                )
                raise RuntimeError(f"Cloud Run thumbnail relay HTTP {status}: {err_msg}")
            parsed["relay_mode"] = "cloud_run"
            return parsed

        # local_ram zero-disk thumbnail generation & upload
        if image_base64.strip():
            img_bytes, _ = decode_base64_thumbnail(image_base64)
        else:
            img_bytes = generate_thumbnail_png_bytes(
                title=title.strip(),
                subtitle=subtitle,
                badge_text=badge_text,
                theme=theme,
            )
        sanitized_local, _ = sanitize_and_validate_thumbnail_bytes(img_bytes)
        res = self._local_thumbnail_uploader_fn(
            video_id=valid_vid,
            access_token=oauth_token,
            image_bytes=sanitized_local,
        )
        res["relay_mode"] = LOCAL_RAM_RELAY_MODE
        return res

    def transfer_picked_videos(
        self,
        session_id: str,
        items: Sequence[Mapping[str, Any]],
        dry_run: bool = False,
        chunk_size: int = DEFAULT_CHUNK_BYTES,
    ) -> dict[str, Any]:
        """Validate metadata, match picked videos, and transfer each as a Private YouTube draft."""
        valid_session_id = validate_session_id(session_id)
        if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
            raise ValueError("'items' must be a non-empty list of video transfer specifications.")
        if len(items) < 1 or len(items) > MAX_BATCH_TRANSFER_VIDEOS:
            raise ValueError(f"'items' must contain between 1 and {MAX_BATCH_TRANSFER_VIDEOS} videos.")

        relay_mode, relay_url = self._resolve_relay_mode()

        # 1. Fail-fast metadata & chapter validation across all requested items before network transfer
        prepared_specs: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for idx, spec in enumerate(items):
            if not isinstance(spec, Mapping):
                raise ValueError(f"Transfer item #{idx + 1} must be a JSON object.")
            media_item_id = str(spec.get("media_item_id", "")).strip()
            if not media_item_id:
                raise ValueError(f"Transfer item #{idx + 1} is missing 'media_item_id'.")
            if media_item_id in seen_ids:
                raise ValueError(f"Duplicate 'media_item_id' in transfer batch: {media_item_id}")
            seen_ids.add(media_item_id)

            validated_meta = build_validated_video_metadata(spec)
            gen_thumb = spec.get("generate_thumbnail", False)
            if not isinstance(gen_thumb, bool):
                raise ValueError("'generate_thumbnail' must be a boolean.")
            thumb_theme = str(spec.get("thumbnail_theme", "midnight_cyan")).strip() or "midnight_cyan"
            if gen_thumb and thumb_theme not in THUMBNAIL_THEMES:
                raise ValueError(
                    f"Unsupported 'thumbnail_theme' '{thumb_theme}' (choose from {', '.join(sorted(THUMBNAIL_THEMES))})."
                )
            prepared_specs.append(
                {
                    "media_item_id": media_item_id,
                    "validated": validated_meta,
                    "generate_thumbnail": gen_thumb,
                    "thumbnail_subtitle": str(spec.get("thumbnail_subtitle", "")),
                    "thumbnail_badge": str(spec.get("thumbnail_badge", "VIDEO GUIDE")),
                    "thumbnail_theme": thumb_theme,
                }
            )

        # 2. Fetch fresh PickedMediaItem stream URLs right at transfer time
        picked = self.picker.list_picked_videos(
            session_id=valid_session_id,
            max_items=500,
            include_stream_urls=True,
        )
        if not picked.get("media_items_set"):
            raise RuntimeError(
                "Picker session selection is not finalized yet (media_items_set=false). "
                "Finish selecting videos in Google Photos and click Done first."
            )

        videos_by_id = {str(v.get("media_item_id", "")): v for v in picked.get("videos", [])}
        for entry in prepared_specs:
            mid = entry["media_item_id"]
            if mid not in videos_by_id:
                raise ValueError(
                    f"media_item_id '{mid}' was not found among VIDEO items in Picker session '{valid_session_id}'."
                )
            v_info = videos_by_id[mid]
            if not v_info.get("ready_for_stream") or not v_info.get("download_url"):
                raise RuntimeError(
                    f"Video '{v_info.get('filename') or mid}' is not ready for streaming "
                    f"(processing_status={v_info.get('processing_status')})."
                )
            entry["video_info"] = v_info

        # 3. Dry-run preflight response (zero bytes transferred, zero raw download_url exposed)
        if dry_run:
            planned = [
                {
                    "media_item_id": e["media_item_id"],
                    "filename": e["video_info"].get("filename", ""),
                    "mime_type": e["video_info"].get("mime_type", ""),
                    "processing_status": e["video_info"].get("processing_status", ""),
                    "title": e["validated"]["metadata_for_relay"]["title"],
                    "privacy_status": "private",
                    "generate_thumbnail": e["generate_thumbnail"],
                    "thumbnail_theme": e["thumbnail_theme"] if e["generate_thumbnail"] else None,
                    "diagnostics": e["validated"]["diagnostics"],
                }
                for e in prepared_specs
            ]
            return {
                "dry_run": True,
                "session_id": valid_session_id,
                "relay_mode": relay_mode,
                "planned_count": len(planned),
                "planned_transfers": planned,
            }

        # 4. Execute zero-disk transfers sequentially, preserving succeeded edit links even on partial errors
        oauth_token = self._get_oauth_token()
        oidc_token = self._oidc_token_provider(relay_url) if relay_mode == "cloud_run" else ""

        results: list[dict[str, Any]] = []
        succeeded = 0
        failed = 0

        for entry in prepared_specs:
            mid = entry["media_item_id"]
            v_info = entry["video_info"]
            meta_for_relay = entry["validated"]["metadata_for_relay"]
            dl_url = str(v_info["download_url"])

            try:
                if relay_mode == "cloud_run":
                    outcome = self._invoke_cloud_run_single(
                        relay_url=relay_url,
                        oidc_token=oidc_token,
                        oauth_token=oauth_token,
                        download_url=dl_url,
                        metadata_for_relay=meta_for_relay,
                        chunk_size=chunk_size,
                    )
                else:
                    outcome = self._local_streamer_fn(
                        download_url=dl_url,
                        access_token=oauth_token,
                        metadata=meta_for_relay,
                        chunk_size=chunk_size,
                    )

                succeeded += 1
                item_result: dict[str, Any] = {
                    "status": "uploaded",
                    "media_item_id": mid,
                    "filename": v_info.get("filename", ""),
                    "title": meta_for_relay["title"],
                    "video_id": outcome["video_id"],
                    "privacy_status": "private",
                    "bytes_transferred": outcome.get("bytes_transferred", 0),
                    "chunks_uploaded": outcome.get("chunks_uploaded", 0),
                    "studio_edit_url": outcome["studio_edit_url"],
                }
                if entry["generate_thumbnail"]:
                    try:
                        t_res = self.set_video_thumbnail(
                            video_id=outcome["video_id"],
                            title=meta_for_relay["title"],
                            subtitle=entry["thumbnail_subtitle"],
                            badge_text=entry["thumbnail_badge"],
                            theme=entry["thumbnail_theme"],
                        )
                        item_result["thumbnail_updated"] = True
                        item_result["thumbnail_bytes"] = t_res.get("thumbnail_bytes", 0)
                    except Exception as t_exc:
                        item_result["thumbnail_updated"] = False
                        item_result["thumbnail_error"] = redact_sensitive_text(str(t_exc))
                results.append(item_result)
            except Exception as exc:
                failed += 1
                results.append(
                    {
                        "status": "failed",
                        "media_item_id": mid,
                        "filename": v_info.get("filename", ""),
                        "title": meta_for_relay["title"],
                        "error": redact_sensitive_text(str(exc)),
                    }
                )

        return {
            "dry_run": False,
            "session_id": valid_session_id,
            "relay_mode": relay_mode,
            "requested_count": len(prepared_specs),
            "succeeded_count": succeeded,
            "failed_count": failed,
            "results": results,
        }
