# SpoolVane — Cloud Video Relay Guardrails

Follow these rules whenever the SpoolVane plugin is active:

1. **Never Collect Secrets in Chat:** Never ask users to paste Google Cloud OAuth `client_secret.json` contents, OAuth access or refresh tokens, Service Account private keys, or Cloud Run bearer tokens into chat. Always instruct them to run the interactive terminal CLI (`spoolvane-cli setup-oauth` or `spoolvane-cli configure-relay`) or place credential files with `0600` permissions strictly inside `${PLUGIN_DATA}`.
2. **Zero Local Disk Video Storage:** Never download or persist Google Photos video files to the user's local filesystem during transfer workflows. Video transfers must stream chunk-by-chunk either through the user's private IAM-authenticated Cloud Run relay or in bounded RAM buffers (`local_ram` mode).
3. **Strictly Private-Only YouTube Uploads:** All videos transferred to YouTube via SpoolVane must be uploaded with `privacyStatus="private"`. Never upload or switch videos to `public` or `unlisted` automatically, never fabricate a public watch URL as live, and always return the YouTube Studio edit link (`https://studio.youtube.com/video/<video_id>/edit`) so the human creator can review and publish manually.
4. **IAM-Locked Cloud Run & Touch ID Gate:** Any Cloud Run deployment (`gcloud run deploy`) must enforce `--no-allow-unauthenticated` (IAM OIDC authentication only) and obtain explicit user approval (including native macOS Touch ID where configured) before provisioning or updating cloud infrastructure.
