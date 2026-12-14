"""Automated unit and integration tests for SpoolVane Feature 5 zero-disk thumbnails."""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.request import Request

from spoolvane_mcp.cli import main as cli_main
from spoolvane_mcp.config import load_config, save_relay_settings
from spoolvane_mcp.relay_client import SpoolVaneRelayClient
from spoolvane_mcp.relay_streamer import YouTubeHTTPResponse
from spoolvane_mcp.server import create_mcp_server
from spoolvane_mcp.thumbnails import (
    MAX_THUMBNAIL_BYTES,
    PNG_SIGNATURE,
    THUMBNAIL_HEIGHT,
    THUMBNAIL_THEMES,
    THUMBNAIL_WIDTH,
    _png_chunk,
    generate_thumbnail_png_bytes,
    sanitize_and_validate_thumbnail_bytes,
    upload_thumbnail_to_youtube,
)

_RELAY_APP_PATH = Path(__file__).resolve().parents[2] / "cloud_relay" / "app.py"
_SPEC = importlib.util.spec_from_file_location("spoolvane_cloud_relay_app_f5", _RELAY_APP_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_RELAY_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_RELAY_MOD)
process_relay_http_request = _RELAY_MOD.process_relay_http_request


class _StubSinglePicker:
    def list_picked_videos(
        self,
        session_id: str,
        max_items: int = 500,
        include_stream_urls: bool = False,
    ) -> dict[str, Any]:
        item: dict[str, Any] = {
            "media_item_id": "vid_thumb_1",
            "filename": "clip_thumb.mp4",
            "mime_type": "video/mp4",
            "processing_status": "READY",
            "ready_for_stream": True,
        }
        if include_stream_urls:
            item["download_url"] = "https://lh3.googleusercontent.com/pw/AP1GczThumbVid=dv"
        return {
            "session_id": session_id,
            "media_items_set": True,
            "video_count": 1,
            "ready_video_count": 1,
            "skipped_non_video_count": 0,
            "videos": [item],
        }


class TestFeature5Thumbnails(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.data_dir = self.tmp_path / "plugin_data"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_1280x720_24bit_rgb_png_structure_and_zero_exif(self) -> None:
        for theme in THUMBNAIL_THEMES:
            with self.subTest(theme=theme):
                png = generate_thumbnail_png_bytes(
                    title="Antigravity AI Workflows: E-Commerce Curation & Productivity",
                    subtitle="PART 1 OF 6 - PRIVATE DRAFT",
                    badge_text="VIDEO GUIDE",
                    theme=theme,
                )
                self.assertTrue(png.startswith(PNG_SIGNATURE))
                self.assertLess(len(png), MAX_THUMBNAIL_BYTES)

                # Parse chunks and verify CRC32, dimensions, 24-bit RGB color_type=2, and zero metadata chunks
                pos = len(PNG_SIGNATURE)
                chunk_types: list[bytes] = []
                idat_data = bytearray()
                while pos < len(png):
                    length = struct.unpack(">I", png[pos : pos + 4])[0]
                    ctype = png[pos + 4 : pos + 8]
                    payload = png[pos + 8 : pos + 8 + length]
                    crc_expected = struct.unpack(">I", png[pos + 8 + length : pos + 12 + length])[0]
                    crc_actual = zlib.crc32(ctype + payload) & 0xFFFFFFFF
                    self.assertEqual(crc_actual, crc_expected)
                    chunk_types.append(ctype)

                    if ctype == b"IHDR":
                        w, h, bit_depth, color_type, comp, filt, interlace = struct.unpack(">IIBBBBB", payload)
                        self.assertEqual((w, h), (THUMBNAIL_WIDTH, THUMBNAIL_HEIGHT))
                        self.assertEqual((bit_depth, color_type), (8, 2))  # 24-bit RGB, no alpha
                        self.assertEqual((comp, filt, interlace), (0, 0, 0))
                    elif ctype == b"IDAT":
                        idat_data.extend(payload)

                    pos += 12 + length

                self.assertEqual(chunk_types, [b"IHDR", b"IDAT", b"IEND"])
                raw_scanlines = zlib.decompress(bytes(idat_data))
                self.assertEqual(
                    len(raw_scanlines),
                    THUMBNAIL_HEIGHT * (1 + THUMBNAIL_WIDTH * 3),
                )

        with self.assertRaises(ValueError):
            generate_thumbnail_png_bytes(title="   ")
        with self.assertRaises(ValueError):
            generate_thumbnail_png_bytes(title="Valid", theme="unknown_palette")

    def test_png_and_jpeg_metadata_stripping_and_size_bounds(self) -> None:
        # 1. Inject tEXt and eXIf metadata chunks into a valid PNG and verify complete removal
        clean_png = generate_thumbnail_png_bytes(title="Metadata Strip Test")
        iend_offset = len(clean_png) - 12  # IEND chunk is 12 bytes
        injected_png = (
            clean_png[:iend_offset]
            + _png_chunk(b"tEXt", b"Author\x00SensitiveMetadataValue")
            + _png_chunk(b"eXIf", b"II*\x00SensitiveExifPayload")
            + clean_png[iend_offset:]
        )
        self.assertIn(b"SensitiveMetadataValue", injected_png)
        sanitized_png, mime_png = sanitize_and_validate_thumbnail_bytes(injected_png)
        self.assertEqual(mime_png, "image/png")
        self.assertNotIn(b"SensitiveMetadataValue", sanitized_png)
        self.assertNotIn(b"SensitiveExifPayload", sanitized_png)
        self.assertEqual(sanitized_png, clean_png)

        # 2. Inject JPEG APP1 (0xFFE1) and COM (0xFFFE) segments and verify complete removal
        exif_seg = b"\xff\xe1" + struct.pack(">H", 2 + len(b"Exif\x00\x00SecretCameraSerial")) + b"Exif\x00\x00SecretCameraSerial"
        com_seg = b"\xff\xfe" + struct.pack(">H", 2 + len(b"SecretComment")) + b"SecretComment"
        dqt_seg = b"\xff\xdb" + struct.pack(">H", 4) + b"\x00\x01"
        sos_and_scan = b"\xff\xda\x00\x02\xaa\xbb\xcc\xff\xd9"
        injected_jpeg = b"\xff\xd8" + exif_seg + com_seg + dqt_seg + sos_and_scan
        sanitized_jpg, mime_jpg = sanitize_and_validate_thumbnail_bytes(injected_jpeg)
        self.assertEqual(mime_jpg, "image/jpeg")
        self.assertNotIn(b"SecretCameraSerial", sanitized_jpg)
        self.assertNotIn(b"SecretComment", sanitized_jpg)
        self.assertIn(b"\xff\xdb", sanitized_jpg)

        # 3. Reject >2 MiB and invalid magic bytes
        with self.assertRaises(ValueError):
            sanitize_and_validate_thumbnail_bytes(b"x" * (MAX_THUMBNAIL_BYTES + 1))
        with self.assertRaises(ValueError):
            sanitize_and_validate_thumbnail_bytes(b"GIF89a_unsupported")

    def test_cloud_run_and_transfer_auto_thumbnail_upload(self) -> None:
        # 1. Direct upload_thumbnail_to_youtube request check
        seen_reqs: list[Request] = []

        def _fake_yt_thumb(req: Request, timeout: int) -> YouTubeHTTPResponse:
            seen_reqs.append(req)
            return YouTubeHTTPResponse(
                status=200,
                headers={"Content-Type": "application/json"},
                body=b'{"items":[{"default":{"url":"https://i.ytimg.com/vi/ytThumb01/default.jpg"}}]}',
            )

        png = generate_thumbnail_png_bytes(title="Direct Upload Check")
        up_out = upload_thumbnail_to_youtube(
            video_id="ytThumb01",
            access_token="TOK_THUMB",
            image_bytes=png,
            send_youtube_fn=_fake_yt_thumb,
        )
        self.assertTrue(up_out["thumbnail_updated"])
        self.assertTrue(up_out["api_returned_items"])
        self.assertIn("videoId=ytThumb01", seen_reqs[0].full_url)
        self.assertEqual(seen_reqs[0].get_header("Content-type"), "image/png")

        # 2. End-to-end Cloud Run batch transfer with generate_thumbnail=True
        base_cfg = load_config({"SPOOLVANE_DATA_DIR": str(self.data_dir)})
        save_relay_settings(
            base_cfg,
            relay_url="https://spoolvane-relay-prod.a.run.app",
            gcp_project="demo-proj-123",
            gcp_region="australia-southeast1",
        )
        cloud_cfg = load_config({"SPOOLVANE_DATA_DIR": str(self.data_dir)})

        hit_paths: list[str] = []

        def _bridge(req: Request, timeout: int) -> tuple[int, bytes]:
            from urllib.parse import urlparse

            path = urlparse(req.full_url).path
            hit_paths.append(path)
            hdrs = {k: v for k, v in req.header_items()}
            status, payload = process_relay_http_request(
                method=req.get_method(),
                path=path,
                headers=hdrs,
                body_bytes=req.data if isinstance(req.data, bytes) else b"",
                streamer_fn=lambda **kw: {
                    "video_id": "ytAutoThumb01",
                    "privacy_status": "private",
                    "bytes_transferred": 262144,
                    "chunks_uploaded": 1,
                    "studio_edit_url": "https://studio.youtube.com/video/ytAutoThumb01/edit",
                },
                thumbnail_uploader_fn=lambda video_id, access_token, image_bytes: {
                    "video_id": video_id,
                    "thumbnail_updated": True,
                    "mime_type": "image/png",
                    "thumbnail_bytes": len(image_bytes),
                    "studio_edit_url": f"https://studio.youtube.com/video/{video_id}/edit",
                },
            )
            return status, json.dumps(payload).encode("utf-8")

        client = SpoolVaneRelayClient(
            config=cloud_cfg,
            picker_client=_StubSinglePicker(),  # type: ignore[arg-type]
            oauth_token_provider=lambda: "OAUTH_T",
            oidc_token_provider=lambda url: "OIDC_T",
            relay_http_sender=_bridge,
        )

        batch_res = client.transfer_picked_videos(
            session_id="sess_thumb_01",
            items=[
                {
                    "media_item_id": "vid_thumb_1",
                    "title": "Blog Post Title With Auto Thumbnail",
                    "description": "0:00 Intro",
                    "generate_thumbnail": True,
                    "thumbnail_subtitle": "PART 1 OF 6",
                    "thumbnail_theme": "indigo_violet",
                }
            ],
        )
        self.assertEqual(hit_paths, ["/v1/relay/youtube", "/v1/relay/thumbnail"])
        self.assertTrue(batch_res["results"][0]["thumbnail_updated"])
        self.assertGreater(batch_res["results"][0]["thumbnail_bytes"], 1000)

        # Also verify custom base64 PNG upload path through Cloud Run strips metadata
        injected = (
            png[:-12] + _png_chunk(b"tEXt", b"Comment\x00StripMe") + png[-12:]
        )
        custom_res = client.set_video_thumbnail(
            video_id="ytAutoThumb01",
            image_base64=base64.b64encode(injected).decode("ascii"),
        )
        self.assertEqual(custom_res["thumbnail_bytes"], len(png))

    def test_mcp_stdio_and_cli_feature5_tools(self) -> None:
        server = create_mcp_server()
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "preview_thumbnail_png",
                    "arguments": {
                        "title": "Cloud Video Workflows: Automation Guide",
                        "subtitle": "VIDEO 1 OF 6",
                        "theme": "emerald_slate",
                    },
                },
            },
        ]
        in_stream = io.BytesIO(b"".join((json.dumps(r) + "\n").encode("utf-8") for r in requests))
        out_stream = io.BytesIO()
        server.serve_streams(in_stream, out_stream)

        replies = [json.loads(line) for line in out_stream.getvalue().decode("utf-8").splitlines() if line.strip()]
        tool_names = [t["name"] for t in replies[0]["result"]["tools"]]
        self.assertIn("preview_thumbnail_png", tool_names)
        self.assertIn("set_youtube_thumbnail", tool_names)
        self.assertFalse(replies[1]["result"]["isError"])
        preview = json.loads(replies[1]["result"]["content"][0]["text"])
        self.assertEqual((preview["width"], preview["height"]), (1280, 720))
        self.assertTrue(preview["zero_exif_verified"])

        buf = io.StringIO()
        with patch("sys.stdout", buf):
            rc = cli_main(
                [
                    "preview-thumbnail",
                    "--title",
                    "CLI Thumbnail Test",
                    "--subtitle",
                    "PART 1",
                    "--theme",
                    "amber_obsidian",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(buf.getvalue())["zero_exif_verified"])


if __name__ == "__main__":
    unittest.main()
