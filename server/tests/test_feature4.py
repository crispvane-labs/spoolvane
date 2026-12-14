"""Automated unit and integration tests for SpoolVane Feature 4 metadata & transfer client."""

from __future__ import annotations

import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.request import Request

from spoolvane_mcp.cli import main as cli_main
from spoolvane_mcp.config import load_config, save_relay_settings
from spoolvane_mcp.relay_client import (
    GOOGLE_ACCESS_TOKEN_HEADER,
    SpoolVaneRelayClient,
    mint_cloud_run_oidc_token,
)
from spoolvane_mcp.server import create_mcp_server
from spoolvane_mcp.youtube_metadata import (
    build_validated_video_metadata,
    format_and_validate_chapters,
    parse_chapter_timestamp,
)

# Wire directly into Feature 3's Cloud Run HTTP router for end-to-end contract verification
_RELAY_APP_PATH = Path(__file__).resolve().parents[2] / "cloud_relay" / "app.py"
_SPEC = importlib.util.spec_from_file_location("spoolvane_cloud_relay_app_f4", _RELAY_APP_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_RELAY_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_RELAY_MOD)
process_relay_http_request = _RELAY_MOD.process_relay_http_request


class _StubPickerClient:
    def __init__(self, media_items_set: bool = True, second_ready: bool = True) -> None:
        self.media_items_set = media_items_set
        self.second_ready = second_ready

    def list_picked_videos(
        self,
        session_id: str,
        max_items: int = 500,
        include_stream_urls: bool = False,
    ) -> dict[str, Any]:
        if not self.media_items_set:
            return {"session_id": session_id, "media_items_set": False, "videos": []}
        v1: dict[str, Any] = {
            "media_item_id": "vid_01",
            "filename": "clip_01.mp4",
            "mime_type": "video/mp4",
            "processing_status": "READY",
            "ready_for_stream": True,
        }
        v2: dict[str, Any] = {
            "media_item_id": "vid_02",
            "filename": "clip_02.mp4",
            "mime_type": "video/mp4",
            "processing_status": "READY" if self.second_ready else "PROCESSING",
            "ready_for_stream": self.second_ready,
        }
        if include_stream_urls:
            v1["download_url"] = "https://lh3.googleusercontent.com/pw/AP1GczVid01=dv"
            if self.second_ready:
                v2["download_url"] = "https://lh3.googleusercontent.com/pw/AP1GczVid02=dv"
        return {
            "session_id": session_id,
            "media_items_set": True,
            "video_count": 2,
            "ready_video_count": 2 if self.second_ready else 1,
            "skipped_non_video_count": 0,
            "videos": [v1, v2],
        }


class TestFeature4MetadataAndRelayClient(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.data_dir = self.tmp_path / "plugin_data"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_chapter_timestamps_and_metadata_composition(self) -> None:
        self.assertEqual(parse_chapter_timestamp("0:00"), (0, "0:00"))
        self.assertEqual(parse_chapter_timestamp("01:05"), (65, "1:05"))
        self.assertEqual(parse_chapter_timestamp("1:02:03"), (3723, "1:02:03"))

        for bad_ts in ("", "0:60", "1:60:00", "-0:10", "abc"):
            with self.subTest(bad_ts=bad_ts):
                with self.assertRaises(ValueError):
                    parse_chapter_timestamp(bad_ts)

        # Full scrub-bar eligible chapters (>=3 chapters, >=10s apart, starting at 0:00)
        norm, block, diag = format_and_validate_chapters(
            [
                {"timestamp": "0:00", "title": "Overview"},
                {"timestamp": "0:15", "title": "Architecture"},
                {"timestamp": "0:30", "title": "Takeaways"},
            ]
        )
        self.assertEqual(len(norm), 3)
        self.assertTrue(diag["scrub_bar_chapters_eligible"])
        self.assertIn("0:00 Overview\n0:15 Architecture\n0:30 Takeaways", block)

        # Short 15s clip chapters (2 chapters, <10s apart -> valid timestamp links, non-scrub-bar note)
        _, _, short_diag = format_and_validate_chapters(
            [
                {"timestamp": "0:00", "title": "Hook"},
                {"timestamp": "0:07", "title": "Result"},
            ]
        )
        self.assertFalse(short_diag["scrub_bar_chapters_eligible"])
        self.assertTrue(short_diag["starts_at_zero"])

        # Rejects non-0:00 start, non-increasing timestamps, or angle brackets
        for bad_chapters in (
            [{"timestamp": "0:05", "title": "Late Start"}],
            [{"timestamp": "0:00", "title": "A"}, {"timestamp": "0:00", "title": "Dup"}],
            [{"timestamp": "0:00", "title": "A"}, {"timestamp": "0:20", "title": "B"}, {"timestamp": "0:10", "title": "Back"}],
            [{"timestamp": "0:00", "title": "Bad <Tag>"}],
        ):
            with self.subTest(bad_chapters=bad_chapters):
                with self.assertRaises(ValueError):
                    format_and_validate_chapters(bad_chapters)

        composed = build_validated_video_metadata(
            {
                "title": "AI Workflow Post Title",
                "description": "Companion video from our latest technical post.",
                "chapters": [{"timestamp": "0:00", "title": "Intro"}, {"timestamp": "0:10", "title": "Demo"}],
                "category_id": "28",
                "tags": ["AI", "Productivity"],
                "default_language": "en-AU",
            }
        )
        self.assertEqual(composed["diagnostics"]["privacy_status"], "private")
        self.assertIn("Companion video from our latest technical post.\n\nChapters:\n0:00 Intro", composed["metadata_for_relay"]["description"])

    def test_oidc_token_minting_with_user_account_fallback(self) -> None:
        # 1. Service account succeeds on first call with --audiences
        tok1 = mint_cloud_run_oidc_token(
            "https://spoolvane-relay-abc.a.run.app",
            runner_fn=lambda cmd, to: (0, "eyJ_sa_oidc_jwt\n", ""),
        )
        self.assertEqual(tok1, "eyJ_sa_oidc_jwt")

        # 2. Human user account rejects --audiences on call 1, succeeds on fallback call 2
        calls: list[list[str]] = []

        def _human_gcloud(cmd: list[str], to: int) -> tuple[int, str, str]:
            calls.append(cmd)
            if any(arg.startswith("--audiences=") for arg in cmd):
                return (1, "", "ERROR: [--audiences] is only supported for service account credentials")
            return (0, "eyJ_human_oidc_jwt\n", "")

        tok2 = mint_cloud_run_oidc_token("https://spoolvane-relay-abc.a.run.app", runner_fn=_human_gcloud)
        self.assertEqual(tok2, "eyJ_human_oidc_jwt")
        self.assertEqual(len(calls), 2)

    def test_cloud_run_and_local_ram_batch_transfers(self) -> None:
        base_cfg = load_config({"SPOOLVANE_DATA_DIR": str(self.data_dir)})
        save_relay_settings(
            base_cfg,
            relay_url="https://spoolvane-relay-prod.a.run.app",
            gcp_project="demo-proj-123",
            gcp_region="australia-southeast1",
        )
        cloud_cfg = load_config({"SPOOLVANE_DATA_DIR": str(self.data_dir)})

        seen_oidc_headers: list[str] = []
        counter = {"n": 0}

        def _bridge_to_cloud_run_app(req: Request, timeout: int) -> tuple[int, bytes]:
            seen_oidc_headers.append(req.get_header("Authorization") or "")
            hdrs = {k: v for k, v in req.header_items()}

            def _fake_cloud_streamer(**kwargs: Any) -> dict[str, Any]:
                counter["n"] += 1
                vid = f"ytVid00{counter['n']}"
                return {
                    "video_id": vid,
                    "privacy_status": "private",
                    "bytes_transferred": 1048576 * counter["n"],
                    "chunks_uploaded": 1,
                    "buffers_wiped": 1,
                    "studio_edit_url": f"https://studio.youtube.com/video/{vid}/edit",
                }

            status, payload = process_relay_http_request(
                method=req.get_method(),
                path="/v1/relay/youtube",
                headers=hdrs,
                body_bytes=req.data if isinstance(req.data, bytes) else b"",
                streamer_fn=_fake_cloud_streamer,
            )
            return status, json.dumps(payload).encode("utf-8")

        client = SpoolVaneRelayClient(
            config=cloud_cfg,
            picker_client=_StubPickerClient(),  # type: ignore[arg-type]
            oauth_token_provider=lambda: "OAUTH_TOK_123",
            oidc_token_provider=lambda url: "OIDC_JWT_456",
            relay_http_sender=_bridge_to_cloud_run_app,
        )

        # Both videos share the exact same blog-post title (1 video = 1 YouTube video)
        batch_items = [
            {
                "media_item_id": "vid_01",
                "title": "Same Blog Post Title",
                "description": "Clip 1 walkthrough.",
                "chapters": [{"timestamp": "0:00", "title": "Part 1"}],
                "tags": ["Blog", "Tech"],
            },
            {
                "media_item_id": "vid_02",
                "title": "Same Blog Post Title",
                "description": "Clip 2 walkthrough.",
                "chapters": [{"timestamp": "0:00", "title": "Part 2"}],
                "tags": ["Blog", "Tech"],
            },
        ]

        # 1. Dry-run executes zero uploads and hides raw download_url
        dry = client.transfer_picked_videos("sess_batch_01", batch_items, dry_run=True)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["planned_count"], 2)
        self.assertEqual(counter["n"], 0)
        self.assertNotIn("download_url", json.dumps(dry))

        # 2. Live Cloud Run relay batch transfer
        live = client.transfer_picked_videos("sess_batch_01", batch_items, dry_run=False)
        self.assertEqual(live["relay_mode"], "cloud_run")
        self.assertEqual(live["succeeded_count"], 2)
        self.assertEqual(live["failed_count"], 0)
        self.assertEqual(seen_oidc_headers, ["Bearer OIDC_JWT_456", "Bearer OIDC_JWT_456"])
        self.assertEqual(live["results"][0]["studio_edit_url"], "https://studio.youtube.com/video/ytVid001/edit")
        self.assertEqual(live["results"][1]["studio_edit_url"], "https://studio.youtube.com/video/ytVid002/edit")

        # 3. Video still PROCESSING is caught in preflight before any upload begins
        not_ready_client = SpoolVaneRelayClient(
            config=cloud_cfg,
            picker_client=_StubPickerClient(second_ready=False),  # type: ignore[arg-type]
            oauth_token_provider=lambda: "OAUTH_TOK_123",
            oidc_token_provider=lambda url: "OIDC_JWT_456",
            relay_http_sender=_bridge_to_cloud_run_app,
        )
        with self.assertRaises(RuntimeError):
            not_ready_client.transfer_picked_videos("sess_batch_01", batch_items, dry_run=False)

        # 4. local_ram mode streams directly without minting Cloud Run OIDC tokens
        save_relay_settings(cloud_cfg, relay_url="local_ram")
        ram_cfg = load_config({"SPOOLVANE_DATA_DIR": str(self.data_dir)})
        ram_client = SpoolVaneRelayClient(
            config=ram_cfg,
            picker_client=_StubPickerClient(),  # type: ignore[arg-type]
            oauth_token_provider=lambda: "OAUTH_TOK_RAM",
            oidc_token_provider=lambda url: (_ for _ in ()).throw(AssertionError("OIDC should not be called in local_ram")),
            local_streamer_fn=lambda **kw: {
                "video_id": "ytRam01",
                "privacy_status": "private",
                "bytes_transferred": 524288,
                "chunks_uploaded": 2,
                "studio_edit_url": "https://studio.youtube.com/video/ytRam01/edit",
            },
        )
        ram_out = ram_client.transfer_picked_videos("sess_batch_01", [batch_items[0]])
        self.assertEqual(ram_out["relay_mode"], "local_ram")
        self.assertEqual(ram_out["results"][0]["studio_edit_url"], "https://studio.youtube.com/video/ytRam01/edit")

    def test_mcp_stdio_and_cli_feature4_tools(self) -> None:
        server = create_mcp_server()
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "preview_youtube_metadata",
                    "arguments": {
                        "title": "Blog Post Companion Title",
                        "description": "Detailed summary.",
                        "chapters": [{"timestamp": "0:00", "title": "Intro"}],
                        "tags": ["AI", "Cloud"],
                    },
                },
            },
        ]
        in_stream = io.BytesIO(b"".join((json.dumps(r) + "\n").encode("utf-8") for r in requests))
        out_stream = io.BytesIO()
        server.serve_streams(in_stream, out_stream)

        replies = [json.loads(line) for line in out_stream.getvalue().decode("utf-8").splitlines() if line.strip()]
        tool_names = [t["name"] for t in replies[0]["result"]["tools"]]
        for expected_tool in (
            "doctor_check",
            "create_picker_session",
            "list_picked_videos",
            "delete_picker_session",
            "preview_youtube_metadata",
            "transfer_videos_to_youtube",
        ):
            self.assertIn(expected_tool, tool_names)
        self.assertFalse(replies[1]["result"]["isError"])
        preview_data = json.loads(replies[1]["result"]["content"][0]["text"])
        self.assertEqual(preview_data["diagnostics"]["privacy_status"], "private")

        buf = io.StringIO()
        with patch("sys.stdout", buf):
            rc = cli_main(
                [
                    "preview-metadata",
                    "--title",
                    "CLI Preview Title",
                    "--description",
                    "Body text",
                    "--chapters-json",
                    '[{"timestamp":"0:00","title":"Start"}]',
                    "--tags",
                    "tag1,tag2",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue())["diagnostics"]["tag_count"], 2)


if __name__ == "__main__":
    unittest.main()
