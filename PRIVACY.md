# Privacy Policy — SpoolVane

**Effective Date:** 14 December 2026

## 1. Zero-PII & Stateless Architecture

SpoolVane is an open-source local MCP plugin and optional self-hosted Cloud Run streaming relay operated entirely by the end user under their own Google Cloud project:

- **Zero Developer Telemetry or Analytics:** SpoolVane collects, transmits, or stores **zero** analytics, crash telemetry, advertising identifiers, or personal identifying information on developer-controlled servers.
- **Zero Local Disk Video Storage:** Video transfers stream directly in bounded memory chunks (`4 MiB` buffers) from official Google Photos Picker `baseUrl=dv` streams into official YouTube Data API v3 resumable upload sessions (`videos.insert`), either inside the user's private Google Cloud Run service or local RAM. No video files are written to local disk.
- **Stateless Cloud Relay:** When deployed by the user to Google Cloud Run, the relay runs without a database or persistent volume (`--no-allow-unauthenticated`), wipes transient byte buffers upon stream completion, and redacts `Authorization` headers and media URLs from structured logs.

## 2. Credentials & Local Storage

- OAuth 2.0 client secrets and tokens are stored strictly on the user's own machine inside the isolated plugin data directory (`${PLUGIN_DATA}`, outside any Git repository) with POSIX `0700`/`0600` owner-only permissions.
- Requested OAuth scopes are minimized to:
  - `https://www.googleapis.com/auth/photospicker.mediaitems.readonly` (read user-picked media items only)
  - `https://www.googleapis.com/auth/youtube.upload` (upload private video drafts)
  - `https://www.googleapis.com/auth/youtube.force-ssl` (apply custom thumbnails to uploaded drafts)
- Users may revoke and delete local tokens at any time using `spoolvane-cli revoke-local-tokens` and revoke Google account access at `https://myaccount.google.com/permissions`.

## 3. Google API Services User Data Policy & Limited Use Compliance

SpoolVane's use and transfer of information received from Google APIs adheres to the Google API Services User Data Policy (including Limited Use requirements) and the YouTube API Services Terms of Service (`https://www.youtube.com/t/terms` and Google Privacy Policy `https://policies.google.com/privacy`). No Google user data is used for AI model training, advertising, or third-party sharing.

## 4. Regulatory Compliance (Australia, EU/UK, US)

- **Australia (Privacy Act 1988 & APPs, Dec 2026 baseline):** No automated decision-making (APP 1.7–1.9) affecting user rights or personal data retention occurs; all actions are explicitly initiated by the authenticated user.
- **GDPR / UK GDPR / CCPA:** Because the user acts as sole controller running SpoolVane against their own Google Cloud project with zero third-party data processor storage, full access, erasure, and revocation remain under the user's direct local control.

## Official Website & Legal Documentation

- **Official Website:** [https://www.crispvanelabs.com/](https://www.crispvanelabs.com/)
- **Privacy Policy:** [https://www.crispvanelabs.com/spoolvane-privacy](https://www.crispvanelabs.com/spoolvane-privacy)
