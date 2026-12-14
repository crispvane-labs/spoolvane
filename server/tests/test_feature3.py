"""Automated unit tests for SpoolVane Feature 3 zero-disk streamer and Cloud Run relay."""

from __future__ import annotations

import hashlib
import importlib.util
import os
import unittest
from pathlib import Path
from typing import Any
from urllib.request import Request

from spoolvane_mcp.relay_streamer import (
    RESUMABLE_QUANTUM_BYTES,
    UpstreamVideoStream,
    YouTubeHTTPResponse,
    stream_video_to_youtube,
    validate_download_stream_url,
    validate_private_video_metadata,
    validate_redirect_target_url,
    validate_youtube_upload_session_url,
)

# Load cloud_relay/app.py directly from repository root relative to server/tests
_RELAY_APP_PATH = Path(__file__).resolve().parents[2] / "cloud_relay" / "app.py"
_SPEC = importlib.util.spec_from_file_location("spoolvane_cloud_relay_app", _RELAY_APP_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_RELAY_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_RELAY_MOD)
process_relay_http_request = _RELAY_MOD.process_relay_http_request
GOOGLE_ACCESS_TOKEN_HEADER = _RELAY_MOD.GOOGLE_ACCESS_TOKEN_HEADER
MAX_RELAY_JSON_BYTES = _RELAY_MOD.MAX_RELAY_JSON_BYTES


class _FragmentedMemoryStream:
    """Simulates TLS socket returning arbitrary partial reads (e.g. 7,777 bytes at a time)."""

    def __init__(self, payload: bytes, max_read_piece: int = 7777) -> None:
        self._payload = payload
        self._pos = 0
        self._max_piece = max_read_piece
        self.closed = False

    def read(self, size: int = -1) -> bytes:
        if self._pos >= len(self._payload):
            return b""
        if size < 0:
            size = len(self._payload) - self._pos
        take = min(size, self._max_piece, len(self._payload) - self._pos)
        chunk = self._payload[self._pos : self._pos + take]
        self._pos += take
        return chunk

    def close(self) -> None:
        self.closed = True


class _MockYouTubeResumableEndpoint:
    """Simulates YouTube Data API v3 resumable upload session init + 308/200 PUT protocol."""

    def __init__(self, video_id: str = "ytPrivVid2026") -> None:
        self.video_id = video_id
        self.init_requests: list[Request] = []
        self.put_ranges: list[str] = []
        self.received_bytes = bytearray()

    def __call__(self, req: Request, timeout: int) -> YouTubeHTTPResponse:
        method = req.get_method()
        if method == "POST":
            self.init_requests.append(req)
            return YouTubeHTTPResponse(
                status=200,
                headers={
                    "Location": "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&upload_id=sess_yt_001"
                },
                body=b"",
            )

        if method == "PUT":
            content_range = req.get_header("Content-range") or ""
            self.put_ranges.append(content_range)
            body = req.data if isinstance(req.data, (bytes, bytearray)) else b""
            self.received_bytes.extend(body)

            # Parse 'bytes start-end/total'
            _, spec = content_range.split(" ", 1)
            span, total_str = spec.split("/", 1)
            start_s, end_s = span.split("-", 1)
            start_idx, end_idx = int(start_s), int(end_s)
            assert (end_idx - start_idx + 1) == len(body)

            if total_str != "*" and (end_idx + 1) == int(total_str):
                return YouTubeHTTPResponse(
                    status=200,
                    headers={"Content-Type": "application/json"},
                    body=f'{{"id": "{self.video_id}", "status": {{"privacyStatus": "private"}}}}'.encode(
                        "utf-8"
                    ),
                )

            return YouTubeHTTPResponse(
                status=308,
                headers={"Range": f"bytes=0-{end_idx}"},
                body=b"",
            )

        raise AssertionError(f"Unexpected HTTP method: {method}")


class TestFeature3CloudRelayAndStreamer(unittest.TestCase):
    def test_ssrf_and_redirect_allowlists(self) -> None:
        valid = validate_download_stream_url("https://lh3.googleusercontent.com/pw/AP1GczVideo=dv")
        self.assertTrue(valid.endswith("=dv"))

        for bad_dl in (
            "https://lh3.googleusercontent.com/pw/AP1GczVideo",  # missing =dv
            "http://lh3.googleusercontent.com/pw/AP1GczVideo=dv",
            "https://169.254.169.254/computeMetadata/v1/=dv",
            "https://evil.example.test/pw/AP1GczVideo=dv",
        ):
            with self.subTest(bad_dl=bad_dl):
                with self.assertRaises(ValueError):
                    validate_download_stream_url(bad_dl)

        # CDN redirect to video-downloads.googleusercontent.com with signed query is permitted
        cdn_url = "https://video-downloads.googleusercontent.com/ADGPM2xyz?sig=123"
        self.assertEqual(validate_redirect_target_url(cdn_url), cdn_url)

        # Open redirect to external or HTTP host is blocked with PermissionError
        for bad_redir in (
            "http://video-downloads.googleusercontent.com/ADGPM2xyz",
            "https://169.254.169.254/latest/meta-data/",
            "https://attacker.example.test/steal",
        ):
            with self.subTest(bad_redir=bad_redir):
                with self.assertRaises(PermissionError):
                    validate_redirect_target_url(bad_redir)

        with self.assertRaises(ValueError):
            validate_youtube_upload_session_url("https://evil.example.test/upload")

    def test_metadata_validation_and_private_lock(self) -> None:
        meta = validate_private_video_metadata(
            {
                "title": "Curated AI Workflow Demo",
                "description": "0:00 Intro\n0:10 Live Walkthrough",
                "category_id": "28",
                "tags": ["AI", "Workflow", "Automation"],
                "default_language": "en",
            }
        )
        self.assertEqual(meta["status"]["privacyStatus"], "private")
        self.assertEqual(meta["snippet"]["categoryId"], "28")

        for forbidden_vis in ("public", "unlisted", "PUBLIC"):
            with self.subTest(forbidden_vis=forbidden_vis):
                with self.assertRaises(ValueError):
                    validate_private_video_metadata(
                        {"title": "Valid Title", "privacy_status": forbidden_vis}
                    )

        for bad_meta in (
            {"title": ""},
            {"title": "A" * 101},
            {"title": "Bad <Angle> Title"},
            {"title": "Valid", "description": "Bad > Angle"},
            {"title": "Valid", "category_id": "abc"},
            {"title": "Valid", "tags": ["a" * 501]},
        ):
            with self.subTest(bad_meta=bad_meta):
                with self.assertRaises(ValueError):
                    validate_private_video_metadata(bad_meta)

    def test_multi_chunk_uneven_and_exact_boundary_streaming(self) -> None:
        # 1. Uneven size: 2 * 256 KiB + 10,000 bytes = 534,288 bytes, unknown upstream Content-Length
        raw_video = os.urandom((2 * RESUMABLE_QUANTUM_BYTES) + 10_000)
        frag_stream = _FragmentedMemoryStream(raw_video, max_read_piece=7777)
        yt_mock = _MockYouTubeResumableEndpoint(video_id="vidUneven01")

        result = stream_video_to_youtube(
            download_url="https://lh3.googleusercontent.com/pw/AP1GczUneven=dv",
            access_token="TOKEN_UNEVEN",
            metadata={"title": "Blog Post Video 1", "description": "0:00 Start"},
            chunk_size=RESUMABLE_QUANTUM_BYTES,
            open_source_fn=lambda url, tok, to: UpstreamVideoStream(frag_stream, "video/mp4", None),  # type: ignore[arg-type]
            send_youtube_fn=yt_mock,
        )

        self.assertEqual(result["video_id"], "vidUneven01")
        self.assertEqual(result["privacy_status"], "private")
        self.assertEqual(result["bytes_transferred"], len(raw_video))
        self.assertEqual(result["chunks_uploaded"], 3)
        self.assertEqual(result["buffers_wiped"], 3)
        self.assertEqual(result["studio_edit_url"], "https://studio.youtube.com/video/vidUneven01/edit")
        self.assertTrue(frag_stream.closed)
        self.assertEqual(
            yt_mock.put_ranges,
            [
                "bytes 0-262143/*",
                "bytes 262144-524287/*",
                "bytes 524288-534287/534288",
            ],
        )
        self.assertEqual(
            hashlib.sha256(bytes(yt_mock.received_bytes)).hexdigest(),
            hashlib.sha256(raw_video).hexdigest(),
        )

        # 2. Exact multiple of chunk_size (2 * 256 KiB = 524,288 bytes) with unknown Content-Length:
        #    1-byte EOF lookahead must finalize on chunk 2 without sending a 0-byte chunk 3!
        exact_video = os.urandom(2 * RESUMABLE_QUANTUM_BYTES)
        exact_stream = _FragmentedMemoryStream(exact_video, max_read_piece=16384)
        yt_exact = _MockYouTubeResumableEndpoint(video_id="vidExact02")

        exact_res = stream_video_to_youtube(
            download_url="https://lh3.googleusercontent.com/pw/AP1GczExact=dv",
            access_token="TOKEN_EXACT",
            metadata={"title": "Blog Post Video 2"},
            chunk_size=RESUMABLE_QUANTUM_BYTES,
            open_source_fn=lambda url, tok, to: UpstreamVideoStream(exact_stream, "video/mp4", None),  # type: ignore[arg-type]
            send_youtube_fn=yt_exact,
        )
        self.assertEqual(exact_res["chunks_uploaded"], 2)
        self.assertEqual(
            yt_exact.put_ranges,
            [
                "bytes 0-262143/*",
                "bytes 262144-524287/524288",
            ],
        )
        self.assertEqual(bytes(yt_exact.received_bytes), exact_video)

        # 3. Empty 0-byte upstream stream aborts BEFORE initializing YouTube session
        empty_stream = _FragmentedMemoryStream(b"")
        yt_empty = _MockYouTubeResumableEndpoint()
        with self.assertRaises(RuntimeError):
            stream_video_to_youtube(
                download_url="https://lh3.googleusercontent.com/pw/AP1GczEmpty=dv",
                access_token="TOKEN_EMPTY",
                metadata={"title": "Empty Test"},
                chunk_size=RESUMABLE_QUANTUM_BYTES,
                open_source_fn=lambda url, tok, to: UpstreamVideoStream(empty_stream, "video/mp4", None),  # type: ignore[arg-type]
                send_youtube_fn=yt_empty,
            )
        self.assertEqual(len(yt_empty.init_requests), 0)

        # 4. Non-quantum chunk_size rejected
        with self.assertRaises(ValueError):
            stream_video_to_youtube(
                download_url="https://lh3.googleusercontent.com/pw/AP1GczBadChunk=dv",
                access_token="TOKEN",
                metadata={"title": "Bad Chunk"},
                chunk_size=100_000,
            )

    def test_cloud_run_relay_http_router_and_header_separation(self) -> None:
        # 1. Health endpoint
        st_h, body_h = process_relay_http_request("GET", "/healthz", {}, b"")
        self.assertEqual(st_h, 200)
        self.assertTrue(body_h["stateless"])
        self.assertTrue(body_h["zero_disk"])

        # 2. Missing X-SpoolVane-Google-Access-Token rejected even when Cloud Run OIDC header exists
        st_401, _ = process_relay_http_request(
            "POST",
            "/v1/relay/youtube",
            {"Authorization": "Bearer oidc_id_token", "Content-Type": "application/json"},
            b'{"download_url":"https://lh3.googleusercontent.com/pw/1=dv","metadata":{"title":"T"}}',
        )
        self.assertEqual(st_401, 401)

        # 3. Oversized JSON payload rejected with 413
        st_413, _ = process_relay_http_request(
            "POST",
            "/v1/relay/youtube",
            {GOOGLE_ACCESS_TOKEN_HEADER: "tok", "Content-Type": "application/json"},
            b"x" * (MAX_RELAY_JSON_BYTES + 1),
        )
        self.assertEqual(st_413, 413)

        # 4. Happy-path relay invocation with separated OIDC + OAuth headers
        captured: dict[str, Any] = {}

        def _fake_streamer(**kwargs: Any) -> dict[str, Any]:
            captured.update(kwargs)
            return {
                "video_id": "ytCloudRun99",
                "privacy_status": "private",
                "bytes_transferred": 4194304,
                "chunks_uploaded": 1,
                "buffers_wiped": 1,
                "studio_edit_url": "https://studio.youtube.com/video/ytCloudRun99/edit",
            }

        req_json = (
            '{"download_url":"https://lh3.googleusercontent.com/pw/AP1GczCloud=dv",'
            '"metadata":{"title":"Cloud Relay Video"}}'
        ).encode("utf-8")

        st_ok, body_ok = process_relay_http_request(
            "POST",
            "/v1/relay/youtube",
            {
                "Authorization": "Bearer cloud_run_iam_oidc_token",
                GOOGLE_ACCESS_TOKEN_HEADER: "google_photos_youtube_oauth_token",
                "Content-Type": "application/json; charset=utf-8",
            },
            req_json,
            streamer_fn=_fake_streamer,
        )
        self.assertEqual(st_ok, 200)
        self.assertEqual(captured["access_token"], "google_photos_youtube_oauth_token")
        self.assertEqual(body_ok["studio_edit_url"], "https://studio.youtube.com/video/ytCloudRun99/edit")

        # 5. Upstream error returns 502 with redacted bearer token
        def _failing_streamer(**kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("Upstream error with Bearer leaked_token_xyz")

        st_502, body_502 = process_relay_http_request(
            "POST",
            "/v1/relay/youtube",
            {GOOGLE_ACCESS_TOKEN_HEADER: "tok", "Content-Type": "application/json"},
            req_json,
            streamer_fn=_failing_streamer,
        )
        self.assertEqual(st_502, 502)
        self.assertNotIn("leaked_token_xyz", body_502["error"])
        self.assertIn("[REDACTED]", body_502["error"])


if __name__ == "__main__":
    unittest.main()
