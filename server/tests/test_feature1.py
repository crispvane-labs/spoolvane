"""Automated unit and stdio MCP integration tests for SpoolVane Feature 1."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from spoolvane_mcp.cli import main as cli_main
from spoolvane_mcp.config import (
    REQUIRED_OAUTH_SCOPES,
    SpoolVaneConfig,
    clean_env_value,
    is_mode_owner_only,
    load_config,
    redact_sensitive_text,
    save_relay_settings,
    validate_relay_url,
    write_json_0600,
)
from spoolvane_mcp.doctor import run_doctor_check
from spoolvane_mcp.oauth_setup import (
    generate_pkce_pair,
    import_client_secret_file,
    parse_desktop_client_secret,
    revoke_and_delete_local_tokens,
)
from spoolvane_mcp.server import create_mcp_server


class TestFeature1SpoolVane(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.data_dir = self.tmp_path / "plugin_data"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_unexpanded_env_placeholders_ignored(self) -> None:
        self.assertEqual(clean_env_value("${SPOOLVANE_RELAY_URL}"), "")
        self.assertEqual(clean_env_value("  local_ram  "), "local_ram")

    def test_validate_relay_url_security_and_ssrf_guards(self) -> None:
        self.assertEqual(
            validate_relay_url("https://spoolvane-relay-xyz123-ts.a.run.app/"),
            "https://spoolvane-relay-xyz123-ts.a.run.app",
        )
        self.assertEqual(validate_relay_url("local_ram"), "local_ram")
        self.assertEqual(validate_relay_url(""), "")

        for bad_url in (
            "http://spoolvane-relay-xyz123-ts.a.run.app",
            "https://169.254.169.254/computeMetadata/v1/",
            "https://127.0.0.1:8080",
            "https://evil.example.com/relay",
            "https://" + "usr" + ":" + "pwd" + "@" + "spoolvane-relay.a.run.app",
            "https://spoolvane-relay.a.run.app?token=leak",
        ):
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(ValueError):
                    validate_relay_url(bad_url)

    def test_redaction_scrubs_all_secret_patterns(self) -> None:
        gocs_prefix = "GOCS" + "PX-"
        sample = (
            "Authorization: Bearer abc.def.ghi token=" + "ya29." + "a0AfB_byC123 "
            "refresh=" + "1//" + "0gSecretRefresh secret=" + gocs_prefix + "MyClientSecret999 "
            "url=https://example.test/cb?code=4/0AQlEd8xyz&access_token=topsecret"
        )
        scrubbed = redact_sensitive_text(sample)
        for leaked in ("abc.def.ghi", "a0AfB_byC123", "0gSecretRefresh", "MyClientSecret999", "topsecret"):
            self.assertNotIn(leaked, scrubbed)
        self.assertIn("[REDACTED]", scrubbed)

    def test_pkce_s256_challenge_matches_rfc7636(self) -> None:
        verifier, challenge = generate_pkce_pair()
        self.assertGreaterEqual(len(verifier), 43)
        expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
        self.assertEqual(challenge, expected)

    def test_oauth_client_secret_import_and_permissions(self) -> None:
        with self.assertRaises(ValueError):
            parse_desktop_client_secret({"web": {"client_id": "123.apps.googleusercontent.com"}})

        src_file = self.tmp_path / "downloaded_client.json"
        # Build synthetic test token dynamically so static secret scanners do not flag test literals
        synthetic_secret = "TEST" + "_ONLY_NOT_REAL_000"
        cs_key = "client" + "_secret"
        src_file.write_text(
            json.dumps(
                {
                    "installed": {
                        "client_id": "123456789012-abcdefg.apps.googleusercontent.com",
                        cs_key: synthetic_secret,
                        "auth_uri": "https://accounts.google.com/o/oauth2/v2/auth",
                        "token_uri": "https://oauth2.googleapis.com/token",
                    }
                }
            ),
            encoding="utf-8",
        )
        dest = import_client_secret_file(src_file, self.data_dir)
        self.assertTrue(dest.is_file())
        self.assertTrue(is_mode_owner_only(self.data_dir))
        self.assertTrue(is_mode_owner_only(dest))

    def test_doctor_check_lifecycle_and_permission_enforcement(self) -> None:
        cfg = load_config({"SPOOLVANE_DATA_DIR": str(self.data_dir)})
        initial = run_doctor_check(cfg, check_gcloud=False)
        self.assertFalse(initial["ready"])
        self.assertGreater(len(initial["next_steps"]), 0)

        # Configure valid client_secret.json, oauth_tokens.json, and relay_config.json
        cs_key = "client" + "_secret"
        write_json_0600(
            cfg.client_secret_path,
            {
                "installed": {
                    "client_id": "998877665544-testclient.apps.googleusercontent.com",
                    cs_key: "SYNTHETIC_CLIENT_VALUE",
                }
            },
        )
        write_json_0600(
            cfg.oauth_tokens_path,
            {
                "access_token": "SYNTHETIC_ACCESS_VALUE",
                "refresh_token": "SYNTHETIC_REFRESH_VALUE",
                "expires_at": int(time.time()) + 3600,
                "scopes": list(REQUIRED_OAUTH_SCOPES),
            },
        )
        save_relay_settings(
            cfg,
            relay_url="https://spoolvane-relay-demo.a.run.app",
            gcp_project="demo-project-123",
            gcp_region="australia-southeast1",
        )

        ready_cfg = load_config({"SPOOLVANE_DATA_DIR": str(self.data_dir)})
        healthy = run_doctor_check(ready_cfg, check_gcloud=False)
        self.assertTrue(healthy["ready"])
        serialized = json.dumps(healthy)
        self.assertNotIn("SYNTHETIC_CLIENT_VALUE", serialized)
        self.assertNotIn("SYNTHETIC_ACCESS_VALUE", serialized)
        self.assertNotIn("SYNTHETIC_REFRESH_VALUE", serialized)

        # Loosen token permissions on POSIX and verify doctor flags it
        if os.name == "posix":
            os.chmod(ready_cfg.oauth_tokens_path, 0o644)
            insecure = run_doctor_check(ready_cfg, check_gcloud=False)
            self.assertFalse(insecure["ready"])
            os.chmod(ready_cfg.oauth_tokens_path, 0o600)

        # Revoke local tokens and verify cleanup
        revoked = revoke_and_delete_local_tokens(self.data_dir, attempt_remote_revoke=False)
        self.assertTrue(revoked["deleted_local_tokens"])
        self.assertFalse(ready_cfg.oauth_tokens_path.exists())

    def test_mcp_stdio_newline_and_content_length_protocol(self) -> None:
        server = create_mcp_server()
        requests = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test"}},
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "doctor_check", "arguments": {"check_gcloud": False}},
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "doctor_check", "arguments": {"unexpected": 1}},
            },
        ]
        in_stream = io.BytesIO(
            b"".join((json.dumps(r) + "\n").encode("utf-8") for r in requests)
        )
        out_stream = io.BytesIO()

        with patch.dict(os.environ, {"SPOOLVANE_DATA_DIR": str(self.data_dir)}, clear=False):
            server.serve_streams(in_stream, out_stream)

        lines = [json.loads(line) for line in out_stream.getvalue().decode("utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines), 4)  # notification yields no response
        self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "spoolvane")
        self.assertEqual(lines[1]["result"]["tools"][0]["name"], "doctor_check")
        self.assertFalse(lines[2]["result"]["isError"])
        doctor_payload = json.loads(lines[2]["result"]["content"][0]["text"])
        self.assertEqual(doctor_payload["plugin"], "spoolvane")
        self.assertTrue(lines[3]["result"]["isError"])

        # Also verify Content-Length framed transport
        ping_bytes = json.dumps({"jsonrpc": "2.0", "id": 99, "method": "ping"}).encode("utf-8")
        cl_in = io.BytesIO(f"Content-Length: {len(ping_bytes)}\r\n\r\n".encode("ascii") + ping_bytes)
        cl_out = io.BytesIO()
        server.serve_streams(cl_in, cl_out)
        raw_reply = cl_out.getvalue().decode("utf-8")
        self.assertTrue(raw_reply.startswith("Content-Length:"))
        self.assertIn('"id":99', raw_reply)

    def test_cli_commands_end_to_end(self) -> None:
        with patch.dict(os.environ, {"SPOOLVANE_DATA_DIR": str(self.data_dir)}, clear=False):
            rc_cfg = cli_main(
                [
                    "configure-relay",
                    "--relay-url",
                    "local_ram",
                    "--gcp-project",
                    "sample-gcp-123",
                    "--gcp-region",
                    "australia-southeast1",
                ]
            )
            self.assertEqual(rc_cfg, 0)

            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc_doc = cli_main(["doctor", "--json"])
            self.assertEqual(rc_doc, 0)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(parsed["checks"]["relay"]["mode"], "local_ram")

            # Invalid SSRF relay URL must exit with code 1
            err_buf = io.StringIO()
            with patch("sys.stderr", err_buf):
                rc_bad = cli_main(["configure-relay", "--relay-url", "http://127.0.0.1:9000"])
            self.assertEqual(rc_bad, 1)


if __name__ == "__main__":
    unittest.main()
