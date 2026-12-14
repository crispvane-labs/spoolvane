"""Interactive terminal setup and diagnostic CLI for SpoolVane."""

from __future__ import annotations

import argparse
import base64
import json
import sys
from pathlib import Path
from typing import Sequence

from spoolvane_mcp import __version__
from spoolvane_mcp.config import (
    DEFAULT_GCP_REGION,
    load_config,
    redact_sensitive_text,
    save_relay_settings,
)
from spoolvane_mcp.doctor import run_doctor_check
from spoolvane_mcp.oauth_setup import (
    revoke_and_delete_local_tokens,
    run_interactive_pkce_oauth,
)
from spoolvane_mcp.photos_picker import PhotosPickerClient
from spoolvane_mcp.relay_client import SpoolVaneRelayClient
from spoolvane_mcp.thumbnails import (
    THUMBNAIL_HEIGHT,
    THUMBNAIL_THEMES,
    THUMBNAIL_WIDTH,
    generate_thumbnail_png_bytes,
    sanitize_and_validate_thumbnail_bytes,
    wrap_thumbnail_lines,
)
from spoolvane_mcp.youtube_metadata import build_validated_video_metadata


def _format_human_doctor(report: dict) -> str:
    status = "READY" if report["ready"] else "ACTION REQUIRED"
    checks = report["checks"]
    lines = [
        f"SpoolVane v{report['version']} — Readiness Check: {status}",
        "-" * 56,
        f"Python runtime (>=3.9) : {'OK' if checks['python']['ok'] else 'FAIL'} ({checks['python']['version']})",
        f"gcloud CLI installed   : {'YES' if checks['gcloud_cli']['installed'] else 'NO'}",
        f"OAuth Desktop client   : {'OK' if checks['oauth_client']['configured'] else 'MISSING'} "
        f"{'(' + checks['oauth_client']['masked_client_id'] + ')' if checks['oauth_client']['masked_client_id'] else ''}".rstrip(),
        f"OAuth PKCE tokens      : {'OK' if checks['oauth_tokens']['configured'] else 'MISSING'}",
        f"Relay configuration    : {checks['relay']['mode']} "
        f"{'(' + checks['relay']['relay_url'] + ')' if checks['relay']['relay_url'] else ''}".rstrip(),
    ]
    if report["next_steps"]:
        lines.append("\nNext Steps:")
        for idx, step in enumerate(report["next_steps"], start=1):
            lines.append(f"  {idx}. {step}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="spoolvane-cli",
        description="Configure OAuth 2.0 PKCE credentials, Cloud Run relay settings, and readiness checks for SpoolVane.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    doc_p = sub.add_parser("doctor", help="Run non-destructive SpoolVane readiness diagnostics.")
    doc_p.add_argument("--json", action="store_true", help="Emit JSON output.")

    oauth_p = sub.add_parser(
        "setup-oauth",
        help="Import Desktop OAuth client JSON (0600) and run local loopback PKCE browser consent.",
    )
    oauth_p.add_argument(
        "--client-secret",
        type=Path,
        default=None,
        help="Path to downloaded Desktop OAuth 2.0 client JSON file.",
    )
    oauth_p.add_argument(
        "--no-browser",
        action="store_true",
        help="Print the consent URL without automatically launching a browser tab.",
    )
    oauth_p.add_argument(
        "--timeout",
        type=int,
        default=180,
        help="Seconds to wait for the local loopback OAuth callback (default: 180).",
    )

    relay_p = sub.add_parser(
        "configure-relay",
        help="Save private Cloud Run relay URL (https://*.run.app) or 'local_ram' mode.",
    )
    relay_p.add_argument(
        "--relay-url",
        required=True,
        help="HTTPS URL of your IAM-authenticated Cloud Run service, or 'local_ram'.",
    )
    relay_p.add_argument("--gcp-project", default="", help="Google Cloud Project ID.")
    relay_p.add_argument(
        "--gcp-region",
        default=DEFAULT_GCP_REGION,
        help=f"Google Cloud region (default: {DEFAULT_GCP_REGION}).",
    )

    rev_p = sub.add_parser(
        "revoke-local-tokens",
        help="Revoke and delete stored OAuth tokens in SPOOLVANE_DATA_DIR.",
    )
    rev_p.add_argument(
        "--local-only",
        action="store_true",
        help="Delete local oauth_tokens.json without calling Google's remote revocation endpoint.",
    )

    pk_create = sub.add_parser(
        "picker-create",
        help="Create a Google Photos Picker session and print picker_uri + session_id as JSON.",
    )
    pk_create.add_argument(
        "--max-items",
        type=int,
        default=None,
        help="Optional maximum number of items selectable in this Picker session (1-2000).",
    )

    pk_list = sub.add_parser(
        "picker-list",
        help="List user-picked VIDEO items and READY processing status for a Picker session.",
    )
    pk_list.add_argument("--session-id", required=True, help="Picker session ID.")
    pk_list.add_argument(
        "--max-items",
        type=int,
        default=100,
        help="Maximum videos to inspect (1-500, default: 100).",
    )

    pk_del = sub.add_parser(
        "picker-delete",
        help="Delete and invalidate a Google Photos Picker session.",
    )
    pk_del.add_argument("--session-id", required=True, help="Picker session ID.")

    meta_p = sub.add_parser(
        "preview-metadata",
        help="Validate YouTube Studio title, description, 0:00 chapters, category, tags, and private lock.",
    )
    meta_p.add_argument("--title", required=True, help="YouTube video title (<=100 chars).")
    meta_p.add_argument("--description", default="", help="Base video description.")
    meta_p.add_argument(
        "--chapters-json",
        default="",
        help='Optional JSON array of chapters, e.g. \'[{"timestamp":"0:00","title":"Intro"}]\'.',
    )
    meta_p.add_argument("--category-id", default="28", help="Numeric YouTube category ID (default: 28).")
    meta_p.add_argument("--tags", default="", help="Comma-separated YouTube tags.")
    meta_p.add_argument("--language", default="", help="Optional BCP-47 language code (e.g. en).")

    xfer_p = sub.add_parser(
        "transfer-video",
        help="Transfer a single picked Google Photos video to YouTube Studio as Private with zero disk writes.",
    )
    xfer_p.add_argument("--session-id", required=True, help="Picker session ID.")
    xfer_p.add_argument("--media-item-id", required=True, help="Picked video media_item_id.")
    xfer_p.add_argument("--title", required=True, help="YouTube video title (<=100 chars).")
    xfer_p.add_argument("--description", default="", help="Base video description.")
    xfer_p.add_argument(
        "--chapters-json",
        default="",
        help='Optional JSON array of chapters starting at 0:00.',
    )
    xfer_p.add_argument("--category-id", default="28", help="Numeric YouTube category ID (default: 28).")
    xfer_p.add_argument("--tags", default="", help="Comma-separated YouTube tags.")
    xfer_p.add_argument("--language", default="", help="Optional BCP-47 language code (e.g. en).")
    xfer_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate metadata and picked video READY status without uploading bytes.",
    )

    tp_p = sub.add_parser(
        "preview-thumbnail",
        help="Render a 1280x720 zero-EXIF PNG thumbnail in RAM and print size/layout diagnostics.",
    )
    tp_p.add_argument("--title", required=True, help="Thumbnail headline text.")
    tp_p.add_argument("--subtitle", default="", help="Optional subtitle footer line.")
    tp_p.add_argument("--badge", default="VIDEO GUIDE", help="Top pill badge text.")
    tp_p.add_argument(
        "--theme",
        default="midnight_cyan",
        choices=sorted(THUMBNAIL_THEMES.keys()),
        help="Color theme palette.",
    )

    ts_p = sub.add_parser(
        "set-thumbnail",
        help="Generate (in RAM) or sanitize a custom PNG/JPEG and upload via YouTube thumbnails.set.",
    )
    ts_p.add_argument("--video-id", required=True, help="Target YouTube video ID.")
    ts_p.add_argument("--title", default="", help="Headline text for procedural 1280x720 PNG.")
    ts_p.add_argument("--subtitle", default="", help="Optional subtitle footer text.")
    ts_p.add_argument("--badge", default="VIDEO GUIDE", help="Top pill badge text.")
    ts_p.add_argument(
        "--theme",
        default="midnight_cyan",
        choices=sorted(THUMBNAIL_THEMES.keys()),
        help="Color theme palette.",
    )
    ts_p.add_argument(
        "--image-file",
        type=Path,
        default=None,
        help="Optional path to an existing PNG/JPEG (<=2 MiB); EXIF/PNG text metadata is stripped in RAM.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = load_config()

    try:
        if args.command == "doctor":
            report = run_doctor_check(cfg)
            if args.json:
                print(json.dumps(report, indent=2))
            else:
                print(_format_human_doctor(report))
            return 0

        if args.command == "setup-oauth":
            saved = run_interactive_pkce_oauth(
                data_dir=cfg.data_dir,
                client_secret_source=args.client_secret,
                open_browser=not args.no_browser,
                timeout_seconds=args.timeout,
            )
            print(f"OAuth PKCE tokens saved with 0600 permissions: {saved.name}")
            return 0

        if args.command == "configure-relay":
            saved = save_relay_settings(
                config=cfg,
                relay_url=args.relay_url,
                gcp_project=args.gcp_project,
                gcp_region=args.gcp_region,
            )
            print(f"Relay settings saved with 0600 permissions: {saved.name}")
            return 0

        if args.command == "revoke-local-tokens":
            result = revoke_and_delete_local_tokens(
                data_dir=cfg.data_dir,
                attempt_remote_revoke=not args.local_only,
            )
            print(json.dumps(result, indent=2))
            return 0

        if args.command == "picker-create":
            client = PhotosPickerClient(cfg)
            print(json.dumps(client.create_session(max_item_count=args.max_items), indent=2))
            return 0

        if args.command == "picker-list":
            client = PhotosPickerClient(cfg)
            print(
                json.dumps(
                    client.list_picked_videos(
                        session_id=args.session_id,
                        max_items=args.max_items,
                        include_stream_urls=False,
                    ),
                    indent=2,
                )
            )
            return 0

        if args.command == "picker-delete":
            client = PhotosPickerClient(cfg)
            print(json.dumps(client.delete_session(session_id=args.session_id), indent=2))
            return 0

        if args.command in ("preview-metadata", "transfer-video"):
            spec: dict = {
                "title": args.title,
                "description": args.description,
                "category_id": args.category_id,
            }
            if args.chapters_json.strip():
                spec["chapters"] = json.loads(args.chapters_json)
            if args.tags.strip():
                spec["tags"] = [t.strip() for t in args.tags.split(",") if t.strip()]
            if args.language.strip():
                spec["default_language"] = args.language.strip()

            if args.command == "preview-metadata":
                print(json.dumps(build_validated_video_metadata(spec), indent=2))
                return 0

            spec["media_item_id"] = args.media_item_id
            relay = SpoolVaneRelayClient(cfg)
            print(
                json.dumps(
                    relay.transfer_picked_videos(
                        session_id=args.session_id,
                        items=[spec],
                        dry_run=args.dry_run,
                    ),
                    indent=2,
                )
            )
            return 0

        if args.command == "preview-thumbnail":
            png = generate_thumbnail_png_bytes(
                title=args.title,
                subtitle=args.subtitle,
                badge_text=args.badge,
                theme=args.theme,
            )
            sanitized, mime = sanitize_and_validate_thumbnail_bytes(png)
            print(
                json.dumps(
                    {
                        "width": THUMBNAIL_WIDTH,
                        "height": THUMBNAIL_HEIGHT,
                        "color_format": "24-bit RGB (no alpha)",
                        "mime_type": mime,
                        "png_bytes": len(sanitized),
                        "zero_exif_verified": len(sanitized) == len(png),
                        "theme": args.theme,
                        "wrapped_lines": wrap_thumbnail_lines(
                            args.title, max_chars_per_line=18, max_lines=3
                        ),
                    },
                    indent=2,
                )
            )
            return 0

        if args.command == "set-thumbnail":
            image_b64 = ""
            if args.image_file is not None:
                img_path = args.image_file.expanduser().resolve()
                if not img_path.is_file():
                    raise FileNotFoundError(f"Thumbnail image file not found: {img_path.name}")
                sanitized, _ = sanitize_and_validate_thumbnail_bytes(img_path.read_bytes())
                image_b64 = base64.b64encode(sanitized).decode("ascii")

            relay = SpoolVaneRelayClient(cfg)
            print(
                json.dumps(
                    relay.set_video_thumbnail(
                        video_id=args.video_id,
                        title=args.title,
                        subtitle=args.subtitle,
                        badge_text=args.badge,
                        theme=args.theme,
                        image_base64=image_b64,
                    ),
                    indent=2,
                )
            )
            return 0

    except Exception as exc:
        print(f"Error: {redact_sensitive_text(str(exc))}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
