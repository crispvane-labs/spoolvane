---
name: pick-photos-videos
description: Creates a Google Photos Picker API v1 session, presents the picker URL for user video selection, inspects picked VIDEO metadata and READY processing status without local downloads, and cleans up the session when finished.
---

# Pick Google Photos Videos (Zero-Disk Workflow)

Use this skill whenever the user wants to select one or more videos from Google Photos for transfer to YouTube Studio using **SpoolVane** (`spoolvane` MCP server).

## Workflow

1. **Verify Readiness (`doctor_check`):**
   - Call `doctor_check` first if OAuth token readiness has not been confirmed in the current session.
   - If `oauth_client.configured` or `oauth_tokens.configured` is `false`, follow the `setup-spoolvane` skill first.

2. **Create a Picker Session (`create_picker_session`):**
   - Call `create_picker_session` (passing `max_item_count` if the user specified an exact batch count).
   - Present the returned `picker_uri` (or `picker_uri_autoclose`) clearly to the user and ask them to open it, select the target Google Photos videos, and click **Done**.

3. **Inspect Picked Videos (`list_picked_videos`):**
   - Once the user confirms clicking **Done** (or after polling at `poll_interval_seconds`), call `list_picked_videos` with `session_id`.
   - If `media_items_set` is `false`, inform the user that selection is still open in Google Photos and wait for them to click **Done**.
   - Confirm each video has `ready_for_stream: true` (`processing_status == "READY"`). If any video reports `PROCESSING`, wait briefly and re-check before initiating transfer.
   - Note any `skipped_non_video_count` if non-video photos were selected alongside videos.

4. **Session Cleanup (`delete_picker_session`):**
   - After video transfer completes (or if the user cancels the workflow), call `delete_picker_session` with `session_id` to invalidate the short-lived Picker session cleanly.
