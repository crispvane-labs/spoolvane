"""YouTube Studio metadata, blog-post title, tags, category, and 0:00 video chapters validator."""

from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

from spoolvane_mcp.relay_streamer import (
    DEFAULT_YOUTUBE_CATEGORY_ID,
    validate_private_video_metadata,
)

_TIMESTAMP_RE = re.compile(r"^(?:(\d{1,2}):)?(\d{1,2}):(\d{2})$")


def parse_chapter_timestamp(raw_ts: str) -> tuple[int, str]:
    """Parse 'M:SS', 'MM:SS', or 'H:MM:SS' into (total_seconds, canonical_display_string)."""
    cleaned = raw_ts.strip()
    match = _TIMESTAMP_RE.match(cleaned)
    if not match:
        raise ValueError(
            f"Invalid chapter timestamp '{raw_ts}' (expected 'M:SS', 'MM:SS', or 'H:MM:SS', e.g. '0:00')."
        )
    hours_s, mins_s, secs_s = match.groups()
    hours = int(hours_s) if hours_s is not None else 0
    mins = int(mins_s)
    secs = int(secs_s)

    if secs >= 60:
        raise ValueError(f"Invalid seconds '{secs_s}' in timestamp '{raw_ts}' (must be 00-59).")
    if hours_s is not None and mins >= 60:
        raise ValueError(f"Invalid minutes '{mins_s}' in timestamp '{raw_ts}' (must be 00-59).")

    total_seconds = (hours * 3600) + (mins * 60) + secs
    if hours > 0:
        canonical = f"{hours}:{mins:02d}:{secs:02d}"
    else:
        canonical = f"{mins}:{secs:02d}"
    return total_seconds, canonical


def format_and_validate_chapters(
    chapters: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], str, dict[str, Any]]:
    """Validate ordered YouTube chapters starting at 0:00 and build description block."""
    if not isinstance(chapters, Sequence) or isinstance(chapters, (str, bytes)):
        raise ValueError("'chapters' must be a list of {'timestamp': '0:00', 'title': '...'} objects.")

    if len(chapters) == 0:
        return (
            [],
            "",
            {
                "chapter_count": 0,
                "scrub_bar_chapters_eligible": False,
                "note": "No structured chapters supplied.",
            },
        )

    normalized: list[dict[str, Any]] = []
    lines: list[str] = []
    prev_seconds = -1
    gaps_at_least_10s = True

    for idx, entry in enumerate(chapters):
        if not isinstance(entry, Mapping):
            raise ValueError(f"Chapter entry #{idx + 1} must be an object with 'timestamp' and 'title'.")
        raw_ts = str(entry.get("timestamp", "")).strip()
        raw_label = str(entry.get("title", "")).strip()
        if not raw_ts or not raw_label:
            raise ValueError(f"Chapter entry #{idx + 1} requires non-empty 'timestamp' and 'title'.")
        if "<" in raw_label or ">" in raw_label:
            raise ValueError(f"Chapter title '{raw_label}' must not contain '<' or '>' characters.")

        sec, canonical = parse_chapter_timestamp(raw_ts)
        if idx == 0 and sec != 0:
            raise ValueError("The first YouTube video chapter must start at '0:00'.")
        if sec <= prev_seconds:
            raise ValueError(
                f"Chapter timestamps must increase strictly (got '{canonical}' after {prev_seconds}s)."
            )
        if prev_seconds >= 0 and (sec - prev_seconds) < 10:
            gaps_at_least_10s = False

        prev_seconds = sec
        normalized.append({"timestamp": canonical, "seconds": sec, "title": raw_label})
        lines.append(f"{canonical} {raw_label}")

    scrub_eligible = (len(normalized) >= 3) and gaps_at_least_10s
    if scrub_eligible:
        note = (
            "Meets YouTube's full scrub-bar Video Chapters criteria (>=3 chapters starting at 0:00 "
            "with >=10s spacing, assuming final chapter is >=10s before video end)."
        )
    else:
        note = (
            "Valid timestamps starting at 0:00: renders as clickable timestamp jump links in the description "
            "(YouTube's interactive scrub-bar chapters require >=3 chapters of >=10s each, which short clips under 30s cannot fit)."
        )

    block = "Chapters:\n" + "\n".join(lines)
    diagnostics = {
        "chapter_count": len(normalized),
        "starts_at_zero": True,
        "all_intervals_at_least_10s": gaps_at_least_10s,
        "scrub_bar_chapters_eligible": scrub_eligible,
        "note": note,
    }
    return normalized, block, diagnostics


def build_validated_video_metadata(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Compose description + chapters, enforce private visibility, and return relay + diagnostic payload."""
    if not isinstance(raw, Mapping):
        raise ValueError("Metadata input must be a JSON object.")

    base_description = str(raw.get("description", "")).rstrip()
    raw_chapters = raw.get("chapters")
    normalized_chapters: list[dict[str, Any]] = []
    chapters_block = ""
    chapters_diag: dict[str, Any] = {
        "chapter_count": 0,
        "scrub_bar_chapters_eligible": False,
        "note": "No structured chapters supplied.",
    }

    if raw_chapters is not None:
        normalized_chapters, chapters_block, chapters_diag = format_and_validate_chapters(raw_chapters)

    if chapters_block:
        if base_description:
            combined_description = f"{base_description}\n\n{chapters_block}"
        else:
            combined_description = chapters_block
    else:
        combined_description = base_description

    tags_raw = raw.get("tags")
    category_id = str(raw.get("category_id", DEFAULT_YOUTUBE_CATEGORY_ID)).strip() or DEFAULT_YOUTUBE_CATEGORY_ID
    default_language = str(raw.get("default_language", "")).strip()
    made_for_kids = raw.get("self_declared_made_for_kids", False)
    privacy_status = raw.get("privacy_status", "private")

    metadata_for_relay: dict[str, Any] = {
        "title": raw.get("title", ""),
        "description": combined_description,
        "category_id": category_id,
        "privacy_status": privacy_status,
        "self_declared_made_for_kids": made_for_kids,
    }
    if tags_raw is not None:
        metadata_for_relay["tags"] = tags_raw
    if default_language:
        metadata_for_relay["default_language"] = default_language

    yt_api_body = validate_private_video_metadata(metadata_for_relay)
    snippet = yt_api_body["snippet"]
    clean_tags = snippet.get("tags", [])

    # Sync normalized title/tags back into metadata_for_relay
    metadata_for_relay["title"] = snippet["title"]
    if clean_tags:
        metadata_for_relay["tags"] = clean_tags
    elif "tags" in metadata_for_relay:
        del metadata_for_relay["tags"]

    return {
        "metadata_for_relay": metadata_for_relay,
        "youtube_api_body": yt_api_body,
        "chapters": normalized_chapters,
        "diagnostics": {
            "privacy_status": "private",
            "title_chars": len(snippet["title"]),
            "description_utf8_bytes": len(snippet["description"].encode("utf-8")),
            "category_id": snippet["categoryId"],
            "tag_count": len(clean_tags),
            "tag_total_chars": sum(len(t) for t in clean_tags),
            "chapters": chapters_diag,
        },
    }
