---
name: setup-spoolvane
description: Guides interactive setup, OAuth 2.0 PKCE configuration, Cloud Run relay registration, and readiness diagnostics for SpoolVane using doctor_check and spoolvane-cli without exposing secrets in chat.
---

# SpoolVane Setup & Readiness Diagnostics

Use this skill whenever the user wants to check, configure, or troubleshoot **SpoolVane** (`spoolvane` MCP server), set up Google Cloud OAuth 2.0 Desktop credentials for Google Photos Picker API and YouTube Data API v3, or register their private Cloud Run streaming relay URL.

## Workflow

1. **Run `doctor_check` First:**
   - Call `doctor_check` on the `spoolvane` MCP server to inspect Python runtime readiness, `gcloud` CLI availability, isolated `${PLUGIN_DATA}` directory permissions (`0700`), OAuth client secret and token health (`0600`), and Cloud Run relay configuration.
   - `doctor_check` redacts all sensitive fields automatically and never prints raw tokens or client secrets.

2. **Prerequisites in Google Cloud Console (User Action in Browser):**
   - Enable **Google Photos Picker API** (`photospicker.googleapis.com`) and **YouTube Data API v3** (`youtube.googleapis.com`) on the user's Google Cloud project.
   - Configure the OAuth Consent Screen (add the user's Google account as a Test User if in Testing mode) and create an **OAuth 2.0 Client ID** of application type **Desktop app**.
   - Download the OAuth client JSON file locally outside any Git repository.

3. **Run Interactive OAuth Setup in Terminal (Never Paste Secrets in Chat):**
   - Direct the user to run the CLI helper in their own terminal:
     ```bash
     PYTHONPATH="${HOME}/.gemini/config/plugins/spoolvane/server/src" \
       python3 -m spoolvane_mcp.cli setup-oauth --client-secret /path/to/client_secret.json
     ```
   - This copies the client configuration into `${PLUGIN_DATA}/client_secret.json` with strict `0600` permissions, runs a local loopback PKCE (`S256`) browser consent flow for `photospicker.mediaitems.readonly`, `youtube.upload`, and `youtube.force-ssl`, and stores refresh/access tokens at `${PLUGIN_DATA}/oauth_tokens.json` (`0600`).

4. **Configure Relay Mode (`Cloud Run` or `local_ram`):**
   - Once the private IAM-authenticated Cloud Run relay is deployed (or to test immediately with zero-disk RAM streaming), configure the relay target:
     ```bash
     PYTHONPATH="${HOME}/.gemini/config/plugins/spoolvane/server/src" \
       python3 -m spoolvane_mcp.cli configure-relay \
       --relay-url https://<service-hash>.a.run.app \
       --gcp-project <your-gcp-project-id> \
       --gcp-region australia-southeast1
     ```
   - Re-run `doctor_check` to verify `ready: true`.
