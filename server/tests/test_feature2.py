"""Automated unit, in-memory REST router, and MCP stdio tests for SpoolVane Feature 2."""

from __future__ import annotations

import io
import json
import os
import tempfile
import time
import unittest
from email.message import Message
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request

from spoolvane_mcp.cli import main as cli_main
from spoolvane_mcp.config import REQUIRED_OAUTH_SCOPES, load_config, write_json_0600
from spoolvane_mcp.oauth_setup import get_valid_access_token
from spoolvane_mcp.photos_picker import (
    PhotosPickerClient,
    build_video_download_url,
    validate_photos_media_base_url,
    validate_session_id,
)
from spoolvane_mcp.server import create_mcp_server


class _MockPickerRouter:
    """Deterministic in-memory Google Photos Picker API v1 router verifying requests."""

    def __init__(self) -> None:
        self.media_items_set = False
        self.deleted_sessions: list[str] = []
        self.last_create_body: dict[str, Any] = {}
        self.seen_auth_headers: list[str] = []

    def __call__(self, req: Request, timeout: int) -> bytes:
        auth = req.get_header("Authorization") or ""
        self.seen_auth_headers.append(auth)
        method = req.get_method()
        parsed = urlparse(req.full_url)

        if method == "POST" and parsed.path == "/v1/sessions":
            raw_body = req.data.decode("utf-8") if req.data else "{}"
            self.last_create_body = json.loads(raw_body)
            return json.dumps(
                {
                    "id": "sess_demo_20261214",
                    "pickerUri": "https://photos.google.com/picker/sess_demo_20261214",
                    "pollingConfig": {"pollInterval": "5s", "timeoutIn": "1800s"},
                    "expireTime": "2026-12-14T10:00:00Z",
                    "mediaItemsSet": self.media_items_set,
                }
            ).encode("utf-8")

        if method == "GET" and parsed.path == "/v1/sessions/sess_demo_20261214":
            return json.dumps(
                {
                    "id": "sess_demo_20261214",
                    "pickerUri": "https://photos.google.com/picker/sess_demo_20261214",
                    "pollingConfig": {"pollInterval": "5s", "timeoutIn": "1800s"},
                    "expireTime": "2026-12-14T10:00:00Z",
                    "mediaItemsSet": self.media_items_set,
                }
            ).encode("utf-8")

        if method == "GET" and parsed.path == "/v1/mediaItems":
            qs = parse_qs(parsed.query)
            page_token = qs.get("pageToken", [""])[0]
            if not page_token:
                return json.dumps(
                    {
                        "mediaItems": [
                            {
                                "id": "vid_ready_1",
                                "type": "VIDEO",
                                "createTime": "2026-12-05T09:35:50Z",
                                "mediaFile": {
                                    "baseUrl": "https://lh3.googleusercontent.com/pw/AP1GczTestVideoOne",
                                    "mimeType": "video/mp4",
                                    "filename": "clip_dec05.mp4",
                                    "mediaFileMetadata": {
                                        "width": 1080,
                                        "height": 1920,
                                        "videoMetadata": {"fps": 30.0, "processingStatus": "READY"},
                                    },
                                },
                            },
                            {
                                "id": "photo_ignored_1",
                                "type": "PHOTO",
                                "createTime": "2026-12-06T01:00:00Z",
                                "mediaFile": {
                                    "baseUrl": "https://lh3.googleusercontent.com/pw/AP1GczPhotoItem",
                                    "mimeType": "image/jpeg",
                                    "filename": "still.jpg",
                                },
                            },
                        ],
                        "nextPageToken": "page_2",
                    }
                ).encode("utf-8")

            return json.dumps(
                {
                    "mediaItems": [
                        {
                            "id": "vid_processing_2",
                            "type": "VIDEO",
                            "createTime": "2026-12-13T15:47:24Z",
                            "mediaFile": {
                                "baseUrl": "https://lh3.googleusercontent.com/pw/AP1GczTestVideoTwo",
                                "mimeType": "video/mp4",
                                "filename": "clip_dec13.mp4",
                                "mediaFileMetadata": {
                                    "width": 1080,
                                    "height": 1920,
                                    "videoMetadata": {"fps": 60.0, "processingStatus": "PROCESSING"},
                                },
                            },
                        },
                        {
                            "id": "vid_bad_host_3",
                            "type": "VIDEO",
                            "createTime": "2026-12-13T16:00:00Z",
                            "mediaFile": {
                                "baseUrl": "https://evil.example.test/ssrf",
                                "mimeType": "video/mp4",
                                "filename": "bad.mp4",
                                "mediaFileMetadata": {
                                    "videoMetadata": {"processingStatus": "READY"},
                                },
                            },
                        },
                    ]
                }
            ).encode("utf-8")

        if method == "DELETE" and parsed.path == "/v1/sessions/sess_demo_20261214":
            self.deleted_sessions.append("sess_demo_20261214")
            return b"{}"

        err_payload = b'{"error":"not found","leaked":"Bearer secret_in_err"}'
        raise HTTPError(req.full_url, 404, "Not Found", Message(), io.BytesIO(err_payload))


class TestFeature2PhotosPicker(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.data_dir = self.tmp_path / "plugin_data"
        self.router = _MockPickerRouter()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_session_id_and_media_baseurl_ssrf_guards(self) -> None:
        self.assertEqual(validate_session_id("sess_demo-2026.01"), "sess_demo-2026.01")
        for bad_id in ("", "ab", "../sessions", "sess..bad", "sess/../../etc", "sess?x=1"):
            with self.subTest(bad_id=bad_id):
                with self.assertRaises(ValueError):
                    validate_session_id(bad_id)

        dl = build_video_download_url("https://lh3.googleusercontent.com/pw/AP1GczSample")
        self.assertEqual(dl, "https://lh3.googleusercontent.com/pw/AP1GczSample=dv")

        for bad_url in (
            "",
            "http://lh3.googleusercontent.com/pw/AP1GczSample",
            "https://169.254.169.254/latest/meta-data/",
            "https://googleusercontent.com.evil.test/pw/123",
            "https://" + "usr" + ":" + "pwd" + "@lh3.googleusercontent.com/pw/123",
            "https://lh3.googleusercontent.com/pw/123?foo=bar",
        ):
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(ValueError):
                    validate_photos_media_base_url(bad_url)

    def test_oauth_token_cache_and_automatic_refresh(self) -> None:
        cfg = load_config({"SPOOLVANE_DATA_DIR": str(self.data_dir)})
        cs_key = "client" + "_secret"
        write_json_0600(
            cfg.client_secret_path,
            {
                "installed": {
                    "client_id": "112233445566-picker.apps.googleusercontent.com",
                    cs_key: "SYNTHETIC_PICKER_VAL",
                    "auth_uri": "https://accounts.google.com/o/oauth2/v2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                }
            },
        )
        write_json_0600(
            cfg.oauth_tokens_path,
            {
                "access_token": "CACHED_VALID_TOKEN",
                "refresh_token": "STORED_REFRESH_TOKEN",
                "expires_at": int(time.time()) + 3600,
                "scopes": list(REQUIRED_OAUTH_SCOPES),
            },
        )
        self.assertEqual(get_valid_access_token(self.data_dir), "CACHED_VALID_TOKEN")

        write_json_0600(
            cfg.oauth_tokens_path,
            {
                "access_token": "EXPIRED_OLD_TOKEN",
                "refresh_token": "STORED_REFRESH_TOKEN",
                "expires_at": int(time.time()) - 10,
                "scopes": list(REQUIRED_OAUTH_SCOPES),
            },
        )
        with patch(
            "spoolvane_mcp.oauth_setup._post_form",
            return_value={"access_token": "FRESH_MINTED_TOKEN", "expires_in": 3600},
        ) as mocked_post:
            refreshed = get_valid_access_token(self.data_dir)
            self.assertEqual(refreshed, "FRESH_MINTED_TOKEN")
            mocked_post.assert_called_once()

        saved = json.loads(cfg.oauth_tokens_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["access_token"], "FRESH_MINTED_TOKEN")
        self.assertEqual(saved["refresh_token"], "STORED_REFRESH_TOKEN")

        if os.name == "posix":
            os.chmod(cfg.oauth_tokens_path, 0o644)
            with self.assertRaises(PermissionError):
                get_valid_access_token(self.data_dir)
            os.chmod(cfg.oauth_tokens_path, 0o600)

    def test_photos_picker_client_lifecycle_and_url_redaction(self) -> None:
        cfg = load_config({"SPOOLVANE_DATA_DIR": str(self.data_dir)})
        client = PhotosPickerClient(
            config=cfg,
            token_provider=lambda: "TEST_TOKEN",
            transport=self.router,
        )

        created = client.create_session(max_item_count=6)
        self.assertEqual(created["session_id"], "sess_demo_20261214")
        self.assertEqual(self.router.last_create_body, {"pickingConfig": {"maxItemCount": "6"}})
        self.assertTrue(created["picker_uri_autoclose"].endswith("/autoclose"))
        self.assertEqual(self.router.seen_auth_headers[0], "Bearer TEST_TOKEN")

        # Before user clicks Done (media_items_set=False)
        pending = client.list_picked_videos("sess_demo_20261214")
        self.assertFalse(pending["media_items_set"])
        self.assertEqual(pending["video_count"], 0)

        # User clicks Done (media_items_set=True)
        self.router.media_items_set = True
        safe_list = client.list_picked_videos("sess_demo_20261214", include_stream_urls=False)
        self.assertTrue(safe_list["media_items_set"])
        self.assertEqual(safe_list["video_count"], 3)
        self.assertEqual(safe_list["ready_video_count"], 1)
        self.assertEqual(safe_list["skipped_non_video_count"], 1)
        self.assertNotIn("download_url", json.dumps(safe_list))

        # Internal relay caller requesting stream URLs gets validated '=dv' URL only for valid host
        internal_list = client.list_picked_videos("sess_demo_20261214", include_stream_urls=True)
        v_by_id = {v["media_item_id"]: v for v in internal_list["videos"]}
        self.assertTrue(v_by_id["vid_ready_1"]["ready_for_stream"])
        self.assertTrue(v_by_id["vid_ready_1"]["download_url"].endswith("=dv"))
        self.assertFalse(v_by_id["vid_processing_2"]["ready_for_stream"])
        self.assertFalse(v_by_id["vid_bad_host_3"]["ready_for_stream"])
        self.assertNotIn("download_url", v_by_id["vid_bad_host_3"])

        # HTTPError response redacts embedded Bearer token
        with self.assertRaises(RuntimeError) as ctx:
            client.get_session("sess_unknown_404")
        self.assertNotIn("secret_in_err", str(ctx.exception))
        self.assertIn("[REDACTED]", str(ctx.exception))

        deleted = client.delete_session("sess_demo_20261214")
        self.assertTrue(deleted["deleted"])
        self.assertEqual(self.router.deleted_sessions, ["sess_demo_20261214"])

    def test_mcp_stdio_and_cli_feature2_tools(self) -> None:
        server = create_mcp_server()
        self.router.media_items_set = True

        def _fake_client(*args: Any, **kwargs: Any) -> PhotosPickerClient:
            return PhotosPickerClient(
                config=load_config({"SPOOLVANE_DATA_DIR": str(self.data_dir)}),
                token_provider=lambda: "TEST_TOKEN",
                transport=self.router,
            )

        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "create_picker_session", "arguments": {"max_item_count": 6}},
            },
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "list_picked_videos", "arguments": {"session_id": "sess_demo_20261214"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "delete_picker_session", "arguments": {"session_id": "sess_demo_20261214"}},
            },
        ]
        in_stream = io.BytesIO(
            b"".join((json.dumps(r) + "\n").encode("utf-8") for r in requests)
        )
        out_stream = io.BytesIO()

        with patch("spoolvane_mcp.server.PhotosPickerClient", side_effect=_fake_client), patch(
            "spoolvane_mcp.cli.PhotosPickerClient", side_effect=_fake_client
        ):
            server.serve_streams(in_stream, out_stream)

            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = cli_main(["picker-list", "--session-id", "sess_demo_20261214"])
            self.assertEqual(rc, 0)
            cli_json = json.loads(buf.getvalue())
            self.assertEqual(cli_json["ready_video_count"], 1)

        replies = [json.loads(line) for line in out_stream.getvalue().decode("utf-8").splitlines() if line.strip()]
        tool_names = [t["name"] for t in replies[0]["result"]["tools"]]
        for expected_tool in (
            "doctor_check",
            "create_picker_session",
            "list_picked_videos",
            "delete_picker_session",
        ):
            self.assertIn(expected_tool, tool_names)
        self.assertFalse(replies[1]["result"]["isError"])
        self.assertFalse(replies[2]["result"]["isError"])
        self.assertFalse(replies[3]["result"]["isError"])


if __name__ == "__main__":
    unittest.main()
