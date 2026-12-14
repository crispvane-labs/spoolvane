"""SpoolVane stdio MCP server entrypoint."""

from __future__ import annotations

import base64
import logging
import sys
from pathlib import Path
from typing import Any

from spoolvane_mcp import __version__
from spoolvane_mcp.doctor import run_doctor_check
from spoolvane_mcp.mcp_stdio import StdioMCPServer
from spoolvane_mcp.photos_picker import MAX_PICKER_ITEMS_LIMIT, PhotosPickerClient
from spoolvane_mcp.relay_client import MAX_BATCH_TRANSFER_VIDEOS, SpoolVaneRelayClient
from spoolvane_mcp.thumbnails import (
    THUMBNAIL_HEIGHT,
    THUMBNAIL_THEMES,
    THUMBNAIL_WIDTH,
    generate_thumbnail_png_bytes,
    sanitize_and_validate_thumbnail_bytes,
    wrap_thumbnail_lines,
)
from spoolvane_mcp.youtube_metadata import build_validated_video_metadata

# CRITICAL: stdio MCP servers must log strictly to stderr, never stdout.
logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

_CHAPTER_ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["timestamp", "title"],
    "properties": {
        "timestamp": {
            "type": "string",
            "description": "Chapter start timestamp in 'M:SS', 'MM:SS', or 'H:MM:SS' format (first chapter must be '0:00').",
        },
        "title": {
            "type": "string",
            "description": "Concise chapter title (must not contain '<' or '>').",
        },
    },
}

_METADATA_PROPERTIES_SCHEMA: dict[str, Any] = {
    "title": {
        "type": "string",
        "description": "YouTube Studio video title (1-100 chars, e.g. matching the companion blog post title; no '<' or '>').",
    },
    "description": {
        "type": "string",
        "description": "YouTube video description (combined UTF-8 length with chapters <= 5000 bytes; no '<' or '>').",
    },
    "chapters": {
        "type": "array",
        "description": "Optional ordered video chapters starting at '0:00'.",
        "items": _CHAPTER_ITEM_SCHEMA,
    },
    "category_id": {
        "type": "string",
        "description": "Numeric YouTube category ID (default '28' for Science & Technology; '27' Education; '22' People & Blogs).",
        "default": "28",
    },
    "tags": {
        "type": "array",
        "description": "Optional YouTube tags (combined length <= 500 chars; no '<' or '>').",
        "items": {"type": "string"},
    },
    "default_language": {
        "type": "string",
        "description": "Optional BCP-47 language tag such as 'en' or 'en-AU'.",
    },
    "self_declared_made_for_kids": {
        "type": "boolean",
        "description": "Whether the video is self-declared Made for Kids (default: false).",
        "default": False,
    },
    "privacy_status": {
        "type": "string",
        "description": "Locked to 'private' by SpoolVane policy.",
        "default": "private",
    },
}

_THUMBNAIL_TRANSFER_PROPS: dict[str, Any] = {
    "generate_thumbnail": {
        "type": "boolean",
        "default": False,
        "description": "If true, renders and attaches a 1280x720 zero-EXIF custom PNG thumbnail in memory immediately after upload.",
    },
    "thumbnail_subtitle": {
        "type": "string",
        "description": "Optional subtitle footer line on the generated 1280x720 thumbnail.",
    },
    "thumbnail_badge": {
        "type": "string",
        "default": "VIDEO GUIDE",
        "description": "Optional top pill badge text on the generated 1280x720 thumbnail.",
    },
    "thumbnail_theme": {
        "type": "string",
        "enum": sorted(THUMBNAIL_THEMES.keys()),
        "default": "midnight_cyan",
        "description": "Color palette theme for the generated 1280x720 thumbnail.",
    },
}


def _reject_unknown_args(arguments: dict[str, Any], allowed: set[str]) -> None:
    unknown = set(arguments.keys()) - allowed
    if unknown:
        raise ValueError(f"Unsupported argument(s): {', '.join(sorted(unknown))}")


def _handle_doctor_check(arguments: dict[str, Any]) -> dict[str, Any]:
    _reject_unknown_args(arguments, {"check_gcloud"})
    check_gcloud = arguments.get("check_gcloud", True)
    if not isinstance(check_gcloud, bool):
        raise ValueError("'check_gcloud' must be a boolean.")
    return run_doctor_check(check_gcloud=check_gcloud)


def _handle_create_picker_session(arguments: dict[str, Any]) -> dict[str, Any]:
    _reject_unknown_args(arguments, {"max_item_count"})
    max_item_count = arguments.get("max_item_count")
    client = PhotosPickerClient()
    return client.create_session(max_item_count=max_item_count)


def _handle_list_picked_videos(arguments: dict[str, Any]) -> dict[str, Any]:
    _reject_unknown_args(arguments, {"session_id", "max_items"})
    session_id = arguments.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError("'session_id' is required and must be a non-empty string.")
    max_items = arguments.get("max_items", 100)
    client = PhotosPickerClient()
    return client.list_picked_videos(
        session_id=session_id,
        max_items=max_items,
        include_stream_urls=False,
    )


def _handle_delete_picker_session(arguments: dict[str, Any]) -> dict[str, Any]:
    _reject_unknown_args(arguments, {"session_id"})
    session_id = arguments.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError("'session_id' is required and must be a non-empty string.")
    client = PhotosPickerClient()
    return client.delete_session(session_id=session_id)


def _handle_preview_youtube_metadata(arguments: dict[str, Any]) -> dict[str, Any]:
    _reject_unknown_args(arguments, set(_METADATA_PROPERTIES_SCHEMA.keys()))
    return build_validated_video_metadata(arguments)


def _handle_transfer_videos_to_youtube(arguments: dict[str, Any]) -> dict[str, Any]:
    _reject_unknown_args(arguments, {"session_id", "items", "dry_run"})
    session_id = arguments.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError("'session_id' is required and must be a non-empty string.")
    items = arguments.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError("'items' is required and must be a non-empty array of video transfer objects.")
    dry_run = arguments.get("dry_run", False)
    if not isinstance(dry_run, bool):
        raise ValueError("'dry_run' must be a boolean.")

    allowed_item_keys = (
        {"media_item_id"}
        | set(_METADATA_PROPERTIES_SCHEMA.keys())
        | set(_THUMBNAIL_TRANSFER_PROPS.keys())
    )
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"Item #{idx + 1} must be an object.")
        _reject_unknown_args(item, allowed_item_keys)

    relay = SpoolVaneRelayClient()
    return relay.transfer_picked_videos(
        session_id=session_id,
        items=items,
        dry_run=dry_run,
    )


def _handle_preview_thumbnail_png(arguments: dict[str, Any]) -> dict[str, Any]:
    _reject_unknown_args(arguments, {"title", "subtitle", "badge_text", "theme"})
    title = str(arguments.get("title", "")).strip()
    subtitle = str(arguments.get("subtitle", ""))
    badge_text = str(arguments.get("badge_text", "VIDEO GUIDE"))
    theme = str(arguments.get("theme", "midnight_cyan"))

    png_bytes = generate_thumbnail_png_bytes(
        title=title,
        subtitle=subtitle,
        badge_text=badge_text,
        theme=theme,
    )
    sanitized, mime = sanitize_and_validate_thumbnail_bytes(png_bytes)
    return {
        "width": THUMBNAIL_WIDTH,
        "height": THUMBNAIL_HEIGHT,
        "color_format": "24-bit RGB (no alpha)",
        "mime_type": mime,
        "png_bytes": len(sanitized),
        "zero_exif_verified": len(sanitized) == len(png_bytes),
        "theme": theme,
        "wrapped_lines": wrap_thumbnail_lines(title, max_chars_per_line=18, max_lines=3),
    }


def _handle_set_youtube_thumbnail(arguments: dict[str, Any]) -> dict[str, Any]:
    _reject_unknown_args(
        arguments,
        {"video_id", "title", "subtitle", "badge_text", "theme", "image_path"},
    )
    video_id = str(arguments.get("video_id", "")).strip()
    if not video_id:
        raise ValueError("'video_id' is required and must be a non-empty string.")

    image_b64 = ""
    raw_image_path = str(arguments.get("image_path", "")).strip()
    if raw_image_path:
        img_file = Path(raw_image_path).expanduser().resolve()
        if not img_file.is_file():
            raise FileNotFoundError(f"Thumbnail image file not found: {img_file.name}")
        sanitized, _ = sanitize_and_validate_thumbnail_bytes(img_file.read_bytes())
        image_b64 = base64.b64encode(sanitized).decode("ascii")

    relay = SpoolVaneRelayClient()
    return relay.set_video_thumbnail(
        video_id=video_id,
        title=str(arguments.get("title", "")),
        subtitle=str(arguments.get("subtitle", "")),
        badge_text=str(arguments.get("badge_text", "VIDEO GUIDE")),
        theme=str(arguments.get("theme", "midnight_cyan")),
        image_base64=image_b64,
    )


def create_mcp_server() -> StdioMCPServer:
    """Create and configure the SpoolVane MCP server instance."""
    server = StdioMCPServer(name="spoolvane", version=__version__)

    server.register_tool(
        name="doctor_check",
        description=(
            "Run a non-destructive SpoolVane readiness check verifying Python runtime, "
            "gcloud CLI availability, isolated data-directory permissions (0700/0600), "
            "Desktop OAuth 2.0 client & token scopes, and private Cloud Run relay configuration "
            "without exposing secrets."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "check_gcloud": {
                    "type": "boolean",
                    "description": "Whether to check if the gcloud CLI is installed on PATH (default: true).",
                    "default": True,
                }
            },
        },
        handler=_handle_doctor_check,
    )

    server.register_tool(
        name="create_picker_session",
        description=(
            "Create a Google Photos Picker API v1 session so the user can select videos to transfer "
            "to YouTube Studio without granting full-library access or downloading files locally."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "max_item_count": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_PICKER_ITEMS_LIMIT,
                    "description": "Optional maximum number of items the user may select in this session (1-2000).",
                }
            },
        },
        handler=_handle_create_picker_session,
    )

    server.register_tool(
        name="list_picked_videos",
        description=(
            "Inspect the status and user-selected VIDEO items of a Google Photos Picker session "
            "(checking media_items_set and videoMetadata.processingStatus == READY) without "
            "downloading video bytes or exposing raw download tokens."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["session_id"],
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Session ID returned by create_picker_session.",
                },
                "max_items": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 500,
                    "default": 100,
                    "description": "Maximum number of picked videos to return (1-500, default: 100).",
                },
            },
        },
        handler=_handle_list_picked_videos,
    )

    server.register_tool(
        name="delete_picker_session",
        description="Delete and invalidate a Google Photos Picker session once inspection or transfer is complete.",
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["session_id"],
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Session ID returned by create_picker_session.",
                }
            },
        },
        handler=_handle_delete_picker_session,
    )

    server.register_tool(
        name="preview_youtube_metadata",
        description=(
            "Validate and preview YouTube Studio video title, description, 0:00 video chapters, "
            "category ID, tags, character/byte budgets, and private visibility lock without making network calls."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["title"],
            "properties": _METADATA_PROPERTIES_SCHEMA,
        },
        handler=_handle_preview_youtube_metadata,
    )

    transfer_item_props = {
        "media_item_id": {
            "type": "string",
            "description": "Picked video media_item_id returned by list_picked_videos.",
        }
    }
    transfer_item_props.update(_METADATA_PROPERTIES_SCHEMA)
    transfer_item_props.update(_THUMBNAIL_TRANSFER_PROPS)

    server.register_tool(
        name="transfer_videos_to_youtube",
        description=(
            "Stream 1 to 50 user-picked Google Photos videos cloud-to-cloud (via private Cloud Run relay "
            "or zero-disk local RAM) into YouTube Studio as Private drafts (1 video = 1 YouTube video), "
            "optionally attaching generated 1280x720 thumbnails, and return each YouTube Studio edit URL."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["session_id", "items"],
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Google Photos Picker session_id containing the selected videos.",
                },
                "items": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": MAX_BATCH_TRANSFER_VIDEOS,
                    "description": "Per-video YouTube Studio metadata specifications (1 entry per picked video).",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["media_item_id", "title"],
                        "properties": transfer_item_props,
                    },
                },
                "dry_run": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, validates all metadata and confirms every picked video is READY without uploading bytes.",
                },
            },
        },
        handler=_handle_transfer_videos_to_youtube,
    )

    server.register_tool(
        name="preview_thumbnail_png",
        description=(
            "Render a 1280x720 24-bit RGB zero-EXIF custom YouTube thumbnail PNG in memory "
            "and return its exact byte size and wrapped headline lines without writing files to disk."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["title"],
            "properties": {
                "title": {
                    "type": "string",
                    "description": "Headline title text to render on the 1280x720 thumbnail.",
                },
                "subtitle": {
                    "type": "string",
                    "description": "Optional subtitle footer line.",
                },
                "badge_text": {
                    "type": "string",
                    "default": "VIDEO GUIDE",
                    "description": "Top pill badge label (default: 'VIDEO GUIDE').",
                },
                "theme": {
                    "type": "string",
                    "enum": sorted(THUMBNAIL_THEMES.keys()),
                    "default": "midnight_cyan",
                    "description": "Color palette theme.",
                },
            },
        },
        handler=_handle_preview_thumbnail_png,
    )

    server.register_tool(
        name="set_youtube_thumbnail",
        description=(
            "Generate a 1280x720 24-bit zero-EXIF PNG thumbnail in memory (or sanitize an existing PNG/JPEG) "
            "and upload it to an uploaded YouTube video via YouTube Data API v3 thumbnails.set."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["video_id"],
            "properties": {
                "video_id": {
                    "type": "string",
                    "description": "Target YouTube video ID returned by transfer_videos_to_youtube.",
                },
                "title": {
                    "type": "string",
                    "description": "Headline title for procedural 1280x720 PNG rendering (when image_path is not provided).",
                },
                "subtitle": {
                    "type": "string",
                    "description": "Optional subtitle footer text for procedural 1280x720 PNG rendering.",
                },
                "badge_text": {
                    "type": "string",
                    "default": "VIDEO GUIDE",
                    "description": "Optional top pill badge text (default: 'VIDEO GUIDE').",
                },
                "theme": {
                    "type": "string",
                    "enum": sorted(THUMBNAIL_THEMES.keys()),
                    "default": "midnight_cyan",
                    "description": "Color palette theme.",
                },
                "image_path": {
                    "type": "string",
                    "description": "Optional path to a custom PNG/JPEG (<=2 MiB, e.g. from image-generator); EXIF/PNG text chunks are stripped in memory before upload.",
                },
            },
        },
        handler=_handle_set_youtube_thumbnail,
    )

    return server


def main() -> None:
    server = create_mcp_server()
    server.run_stdio()


if __name__ == "__main__":
    main()
