# SpoolVane — Cloud Video Relay

**SpoolVane** is a zero-PII, zero-local-disk Antigravity plugin, MCP server, and stateless Google Cloud Run streaming relay that transfers user-picked Google Photos videos directly into YouTube Studio as **Private** drafts—complete with validated metadata, `0:00` video chapters, category IDs, tags, `1280×720` zero-EXIF custom PNG thumbnails, and YouTube Studio edit links.

## Architecture

1. **Local Stdio MCP Server & CLI (`server/`):** Zero-dependency Python `>=3.9` standard-library MCP server (`dependencies = []`) exposing 8 tools and an interactive setup CLI (`spoolvane-cli`).
2. **Stateless Google Cloud Run Relay (`cloud_relay/` + `Dockerfile`):** Rootless (`UID 65532`) container deployed strictly with `--no-allow-unauthenticated`, separating Cloud Run IAM (`Authorization: Bearer <OIDC_ID_TOKEN>`) from Google Photos/YouTube OAuth (`X-SpoolVane-Google-Access-Token`). Streams `4 MiB` (`16 × 256 KiB`) RAM buffers from `*.googleusercontent.com/...=dv` into YouTube Data API v3 (`videos.insert` `uploadType=resumable`), wiping buffers in memory immediately after each chunk.
3. **Optional `local_ram` Mode:** Streams the exact same bounded `4 MiB` chunks in local RAM with zero local disk video writes when no Cloud Run service is deployed.

## MCP Tools (8)

| Tool | Purpose |
| :--- | :--- |
| `doctor_check` | Non-destructive readiness check for Python, `gcloud`, `0700`/`0600` secret file permissions, OAuth scopes, and relay configuration. |
| `create_picker_session` | Creates a Google Photos Picker API v1 session (`picker_uri` + `/autoclose`, 30-minute interactive selection timeout). |
| `list_picked_videos` | Inspects `media_items_set`, `VIDEO` items, and `videoMetadata.processingStatus == READY` without exposing raw download tokens. |
| `delete_picker_session` | Invalidates and deletes a completed Google Photos Picker session. |
| `preview_youtube_metadata` | Offline validator for titles (`<=100` chars), descriptions (`<=5000` UTF-8 bytes), `0:00` video chapters, tags, and `private` lock. |
| `transfer_videos_to_youtube` | Streams 1–50 picked videos cloud-to-cloud (or `local_ram`) as `private` YouTube drafts, optionally generating `1280×720` thumbnails, and returns each `https://studio.youtube.com/video/<video_id>/edit` URL. |
| `preview_thumbnail_png` | Offline renderer checking `1280×720` 24-bit RGB zero-EXIF PNG dimensions, wrapped lines, and byte size in RAM. |
| `set_youtube_thumbnail` | Cloud-renders a `1280×720` zero-EXIF PNG (or strips EXIF/PNG-text chunks from a custom PNG/JPEG `<=2 MiB`) and uploads via YouTube Data API v3 `thumbnails.set`. |

## Quick Start

### 1. Enable Required Google Cloud APIs

Enable the following APIs on your Google Cloud project:
- `photospicker.googleapis.com` (Google Photos Picker API)
- `youtube.googleapis.com` (YouTube Data API v3)
- `run.googleapis.com`, `cloudbuild.googleapis.com`, `artifactregistry.googleapis.com` (for optional Cloud Run deployment)

### 2. Deploy Your Private IAM-Authenticated Cloud Run Relay (Optional)

```bash
gcloud run deploy spoolvane-relay \
  --source=. \
  --project=<your-gcp-project-id> \
  --region=australia-southeast1 \
  --no-allow-unauthenticated \
  --min-instances=0 \
  --max-instances=2 \
  --memory=512Mi \
  --timeout=900
```

Register the deployed Cloud Run URL (or `local_ram`) locally at `0600`:

```bash
PYTHONPATH="./server/src" python3 -B -m spoolvane_mcp.cli configure-relay \
  --relay-url https://<your-cloud-run-service>.run.app \
  --gcp-project <your-gcp-project-id> \
  --gcp-region australia-southeast1
```

### 3. Authorize Desktop OAuth 2.0 PKCE Credentials Locally

Create a **Desktop app** OAuth 2.0 Client ID in Google Cloud Console, download the JSON outside any Git repository, and run:

```bash
PYTHONPATH="./server/src" python3 -B -m spoolvane_mcp.cli setup-oauth \
  --client-secret /path/to/client_secret.json
```

Verify readiness:

```bash
PYTHONPATH="./server/src" python3 -B -m spoolvane_mcp.cli doctor
```

## Running Automated Tests

All 24 unit and stdio MCP integration tests run 100% offline with zero external dependencies:

```bash
PYTHONPATH="./server/src" python3 -B -m unittest discover -s "./server/tests" -v
```

## Security, Privacy & Legal Governance

- **Strictly Private Uploads:** All uploads enforce `privacyStatus="private"` and return YouTube Studio edit links for human review before publishing.
- **Zero-PII & Supply Chain:** Pure Python standard library runtime (`sbom.cdx.json`), strict `*.googleusercontent.com` SSRF & CDN redirect allowlists, and `0700`/`0600` local credential storage outside Git.
- License: [MIT License with ACL Notice](./LICENSE)
- Privacy: [PRIVACY.md](./PRIVACY.md)
- Security: [SECURITY.md](./SECURITY.md)
- Trademarks: [TRADEMARK_NOTICE.md](./TRADEMARK_NOTICE.md)
- Third-Party Notices: [THIRD_PARTY_NOTICES.md](./THIRD_PARTY_NOTICES.md)

## Official Website & Legal Documentation

- **Official Website:** [https://www.crispvanelabs.com/](https://www.crispvanelabs.com/)
- **Privacy Policy:** [https://www.crispvanelabs.com/spoolvane-privacy](https://www.crispvanelabs.com/spoolvane-privacy)
