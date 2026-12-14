---
name: transfer-to-youtube
description: Validates YouTube Studio metadata (blog-post titles, descriptions, 0:00 video chapters, category IDs, tags) and streams user-picked Google Photos videos cloud-to-cloud into YouTube Studio as Private drafts with zero local disk storage.
---

# Transfer Picked Videos to YouTube Studio (Private Drafts)

Use this skill whenever transferring one or more selected Google Photos videos (1 video = 1 YouTube video) into YouTube Studio via **SpoolVane** (`spoolvane` MCP server).

## Workflow

1. **Match Titles & Metadata Carefully:**
   - When the user specifies matching a companion blog post title, use that exact blog post title (up to YouTube's `100`-character limit, replacing any `<` or `>` characters cleanly since YouTube Data API v3 rejects angle brackets).
   - Compose a clear `description` summarizing the video/post context, plus structured `chapters` starting strictly at `0:00` (`[{"timestamp": "0:00", "title": "..."}, ...]`).
   - Select the best numeric `category_id` (`"28"` Science & Technology, `"27"` Education, `"22"` People & Blogs) and concise `tags` (`<= 500` total characters).

2. **Preview & Pre-Flight Validation (`preview_youtube_metadata` / `dry_run=True`):**
   - Call `preview_youtube_metadata` (or `transfer_videos_to_youtube` with `dry_run=True`) to verify all character/byte budgets, `0:00` chapter ordering, scrub-bar vs. timestamp-link eligibility notes, and confirm every `media_item_id` in `session_id` has `processing_status == "READY"`.

3. **Execute Cloud-to-Cloud Transfer (`transfer_videos_to_youtube`):**
   - Call `transfer_videos_to_youtube` with `session_id`, `items` (1 object per video), and `dry_run=False`.
   - Pass `"generate_thumbnail": true` (plus optional `thumbnail_subtitle`, `thumbnail_badge`, and `thumbnail_theme` from `midnight_cyan`, `indigo_violet`, `emerald_slate`, `amber_obsidian`) on each item to render and attach a `1280x720` zero-EXIF PNG thumbnail automatically in Cloud Run RAM—or call `set_youtube_thumbnail` afterward (which also accepts an optional `image_path` from `image-generator` and strips EXIF/PNG-text chunks in memory before calling `thumbnails.set`).
   - Every upload is hard-locked to `privacy_status="private"` and streams directly via the configured private Cloud Run relay (or `local_ram` mode) with **zero local disk video files**.

4. **Return Studio Edit Links & Clean Up:**
   - Present each returned `studio_edit_url` (`https://studio.youtube.com/video/<video_id>/edit`) clearly so the human creator can review and publish manually in YouTube Studio.
   - Once all videos and thumbnails are finalized, call `delete_picker_session` to close out the short-lived Google Photos Picker session.
