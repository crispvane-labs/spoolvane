"""Zero-disk 1280x720 24-bit RGB PNG thumbnail renderer, EXIF/text stripper, and thumbnails.set client."""

from __future__ import annotations

import base64
import json
import re
import struct
import zlib
from typing import Any, Callable
from urllib.parse import quote
from urllib.request import Request

from spoolvane_mcp.relay_streamer import (
    YouTubeHTTPResponse,
    default_send_youtube_request,
)

THUMBNAIL_WIDTH = 1280
THUMBNAIL_HEIGHT = 720
MAX_THUMBNAIL_BYTES = 2 * 1024 * 1024  # 2 MiB YouTube Data API v3 limit
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

YOUTUBE_THUMBNAIL_UPLOAD_URL_TEMPLATE = (
    "https://www.googleapis.com/upload/youtube/v3/thumbnails/set?videoId={video_id}&uploadType=media"
)

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,32}$")
_STRIPPED_PNG_CHUNKS = {b"tEXt", b"zTXt", b"iTXt", b"eXIf", b"tIME"}

THUMBNAIL_THEMES: dict[str, dict[str, tuple[int, int, int]]] = {
    "midnight_cyan": {
        "bg_top": (11, 19, 43),
        "bg_bottom": (28, 37, 65),
        "card_bg": (18, 28, 54),
        "accent": (14, 165, 233),
        "accent_alt": (56, 189, 248),
        "title": (248, 250, 252),
        "subtitle": (186, 230, 253),
        "badge_text": (11, 19, 43),
    },
    "indigo_violet": {
        "bg_top": (17, 14, 46),
        "bg_bottom": (42, 26, 84),
        "card_bg": (27, 21, 64),
        "accent": (129, 140, 248),
        "accent_alt": (167, 139, 250),
        "title": (248, 250, 252),
        "subtitle": (221, 214, 254),
        "badge_text": (17, 14, 46),
    },
    "emerald_slate": {
        "bg_top": (9, 28, 26),
        "bg_bottom": (19, 48, 44),
        "card_bg": (14, 38, 35),
        "accent": (16, 185, 129),
        "accent_alt": (52, 211, 153),
        "title": (248, 250, 252),
        "subtitle": (167, 243, 208),
        "badge_text": (9, 28, 26),
    },
    "amber_obsidian": {
        "bg_top": (24, 20, 17),
        "bg_bottom": (48, 34, 22),
        "card_bg": (34, 26, 20),
        "accent": (245, 158, 11),
        "accent_alt": (251, 191, 36),
        "title": (254, 252, 232),
        "subtitle": (253, 230, 138),
        "badge_text": (24, 20, 17),
    },
}

# Clean 5x7 pixel bitmap font for crisp block headline rendering without external font binaries
_GLYPHS_5X7: dict[str, tuple[int, ...]] = {
    " ": (0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00),
    "A": (0x0E, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11),
    "B": (0x1E, 0x11, 0x11, 0x1E, 0x11, 0x11, 0x1E),
    "C": (0x0E, 0x11, 0x10, 0x10, 0x10, 0x11, 0x0E),
    "D": (0x1C, 0x12, 0x11, 0x11, 0x11, 0x12, 0x1C),
    "E": (0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x1F),
    "F": (0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x10),
    "G": (0x0E, 0x11, 0x10, 0x17, 0x11, 0x11, 0x0F),
    "H": (0x11, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11),
    "I": (0x0E, 0x04, 0x04, 0x04, 0x04, 0x04, 0x0E),
    "J": (0x07, 0x02, 0x02, 0x02, 0x12, 0x12, 0x0C),
    "K": (0x11, 0x12, 0x14, 0x18, 0x14, 0x12, 0x11),
    "L": (0x10, 0x10, 0x10, 0x10, 0x10, 0x10, 0x1F),
    "M": (0x11, 0x1B, 0x15, 0x15, 0x11, 0x11, 0x11),
    "N": (0x11, 0x19, 0x15, 0x13, 0x11, 0x11, 0x11),
    "O": (0x0E, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E),
    "P": (0x1E, 0x11, 0x11, 0x1E, 0x10, 0x10, 0x10),
    "Q": (0x0E, 0x11, 0x11, 0x11, 0x15, 0x12, 0x0D),
    "R": (0x1E, 0x11, 0x11, 0x1E, 0x14, 0x12, 0x11),
    "S": (0x0F, 0x10, 0x10, 0x0E, 0x01, 0x01, 0x1E),
    "T": (0x1F, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04),
    "U": (0x11, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E),
    "V": (0x11, 0x11, 0x11, 0x11, 0x11, 0x0A, 0x04),
    "W": (0x11, 0x11, 0x11, 0x15, 0x15, 0x1B, 0x11),
    "X": (0x11, 0x11, 0x0A, 0x04, 0x0A, 0x11, 0x11),
    "Y": (0x11, 0x11, 0x0A, 0x04, 0x04, 0x04, 0x04),
    "Z": (0x1F, 0x01, 0x02, 0x04, 0x08, 0x10, 0x1F),
    "0": (0x0E, 0x11, 0x13, 0x15, 0x19, 0x11, 0x0E),
    "1": (0x04, 0x0C, 0x04, 0x04, 0x04, 0x04, 0x0E),
    "2": (0x0E, 0x11, 0x01, 0x02, 0x04, 0x08, 0x1F),
    "3": (0x1F, 0x02, 0x04, 0x02, 0x01, 0x11, 0x0E),
    "4": (0x02, 0x06, 0x0A, 0x12, 0x1F, 0x02, 0x02),
    "5": (0x1F, 0x10, 0x1E, 0x01, 0x01, 0x11, 0x0E),
    "6": (0x06, 0x08, 0x10, 0x1E, 0x11, 0x11, 0x0E),
    "7": (0x1F, 0x01, 0x02, 0x04, 0x08, 0x08, 0x08),
    "8": (0x0E, 0x11, 0x11, 0x0E, 0x11, 0x11, 0x0E),
    "9": (0x0E, 0x11, 0x11, 0x0F, 0x01, 0x02, 0x0C),
    ":": (0x00, 0x04, 0x04, 0x00, 0x04, 0x04, 0x00),
    "-": (0x00, 0x00, 0x00, 0x1F, 0x00, 0x00, 0x00),
    "/": (0x01, 0x02, 0x02, 0x04, 0x08, 0x08, 0x10),
    "&": (0x0C, 0x12, 0x14, 0x08, 0x15, 0x12, 0x0D),
    ".": (0x00, 0x00, 0x00, 0x00, 0x00, 0x0C, 0x0C),
    ",": (0x00, 0x00, 0x00, 0x00, 0x04, 0x04, 0x08),
    "!": (0x04, 0x04, 0x04, 0x04, 0x04, 0x00, 0x04),
    "?": (0x0E, 0x11, 0x01, 0x02, 0x04, 0x00, 0x04),
    "'": (0x04, 0x04, 0x08, 0x00, 0x00, 0x00, 0x00),
    '"': (0x0A, 0x0A, 0x00, 0x00, 0x00, 0x00, 0x00),
    "(": (0x02, 0x04, 0x08, 0x08, 0x08, 0x04, 0x02),
    ")": (0x08, 0x04, 0x02, 0x02, 0x02, 0x04, 0x08),
    "+": (0x00, 0x04, 0x04, 0x1F, 0x04, 0x04, 0x00),
    "#": (0x0A, 0x1F, 0x0A, 0x0A, 0x1F, 0x0A, 0x00),
    "%": (0x19, 0x1A, 0x02, 0x04, 0x08, 0x13, 0x13),
}


def validate_youtube_video_id(video_id: str) -> str:
    cleaned = video_id.strip()
    if not cleaned or not _VIDEO_ID_RE.match(cleaned):
        raise ValueError("Invalid YouTube video_id format.")
    return cleaned


def _normalize_glyph_text(text: str) -> str:
    upper = (
        text.replace("—", "-")
        .replace("–", "-")
        .replace("’", "'")
        .replace("‘", "'")
        .replace("“", '"')
        .replace("”", '"')
        .upper()
    )
    out = []
    for ch in upper:
        out.append(ch if ch in _GLYPHS_5X7 else " ")
    return re.sub(r"\s+", " ", "".join(out)).strip()


def wrap_thumbnail_lines(text: str, max_chars_per_line: int = 19, max_lines: int = 3) -> list[str]:
    """Word-wrap normalized headline text cleanly into at most max_lines balanced lines."""
    normalized = _normalize_glyph_text(text)
    if not normalized:
        return ["VIDEO DRAFT"]

    words = normalized.split(" ")
    lines: list[str] = []
    current = ""

    for word in words:
        if len(word) > max_chars_per_line:
            word = word[: max_chars_per_line - 1] + "."
        candidate = f"{current} {word}".strip() if current else word
        if len(candidate) <= max_chars_per_line:
            current = candidate
        else:
            if current:
                lines.append(current)
            current = word
            if len(lines) == max_lines:
                break

    if current and len(lines) < max_lines:
        lines.append(current)
    elif current and len(lines) == max_lines:
        last = lines[-1]
        lines[-1] = (last[: max(1, max_chars_per_line - 3)].rstrip() + "...")[:max_chars_per_line]

    return lines


def _png_chunk(chunk_type: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + chunk_type + payload + struct.pack(">I", crc)


def _fill_rect(
    canvas: bytearray,
    stride: int,
    width: int,
    height: int,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    rgb: tuple[int, int, int],
) -> None:
    cx0 = max(0, min(width, x0))
    cx1 = max(0, min(width, x1))
    cy0 = max(0, min(height, y0))
    cy1 = max(0, min(height, y1))
    if cx1 <= cx0 or cy1 <= cy0:
        return
    span = bytes(rgb) * (cx1 - cx0)
    col_start = 1 + (cx0 * 3)
    col_end = 1 + (cx1 * 3)
    for y in range(cy0, cy1):
        row_base = y * stride
        canvas[row_base + col_start : row_base + col_end] = span


def _draw_text_line(
    canvas: bytearray,
    stride: int,
    width: int,
    height: int,
    text: str,
    x: int,
    y: int,
    scale: int,
    rgb: tuple[int, int, int],
    shadow_rgb: tuple[int, int, int] | None = (6, 10, 22),
) -> None:
    norm = _normalize_glyph_text(text)
    advance = 6 * scale  # 5 cols + 1 col spacing
    if shadow_rgb is not None:
        offset = max(2, scale // 2)
        _draw_text_line(
            canvas,
            stride,
            width,
            height,
            norm,
            x + offset,
            y + offset,
            scale,
            shadow_rgb,
            shadow_rgb=None,
        )

    cursor_x = x
    for ch in norm:
        rows = _GLYPHS_5X7.get(ch, _GLYPHS_5X7[" "])
        for row_idx, mask in enumerate(rows):
            if mask == 0:
                continue
            py0 = y + (row_idx * scale)
            py1 = py0 + scale
            for col_idx in range(5):
                if mask & (1 << (4 - col_idx)):
                    px0 = cursor_x + (col_idx * scale)
                    _fill_rect(canvas, stride, width, height, px0, py0, px0 + scale, py1, rgb)
        cursor_x += advance


def generate_thumbnail_png_bytes(
    title: str,
    subtitle: str = "",
    badge_text: str = "VIDEO GUIDE",
    theme: str = "midnight_cyan",
) -> bytes:
    """Render a crisp 1280x720 24-bit RGB no-alpha, zero-EXIF PNG thumbnail directly in RAM."""
    clean_title = title.strip()
    if not clean_title:
        raise ValueError("Thumbnail 'title' cannot be empty.")
    if theme not in THUMBNAIL_THEMES:
        raise ValueError(
            f"Unsupported thumbnail theme '{theme}' (choose from {', '.join(sorted(THUMBNAIL_THEMES))})."
        )

    palette = THUMBNAIL_THEMES[theme]
    w, h = THUMBNAIL_WIDTH, THUMBNAIL_HEIGHT
    stride = 1 + (w * 3)  # 1 PNG filter byte (0x00) + w * RGB
    canvas = bytearray(stride * h)

    r0, g0, b0 = palette["bg_top"]
    r1, g1, b1 = palette["bg_bottom"]

    # 1. Smooth vertical background gradient across 720 scanlines
    for y in range(h):
        t = y / float(h - 1)
        r = int(r0 + (r1 - r0) * t)
        g = int(g0 + (g1 - g0) * t)
        b = int(b0 + (b1 - b0) * t)
        row_start = y * stride
        canvas[row_start] = 0  # Filter type 0 (None)
        canvas[row_start + 1 : row_start + stride] = bytes((r, g, b)) * w

    # 2. Inner studio card container & vibrant accent borders
    _fill_rect(canvas, stride, w, h, 56, 56, w - 56, h - 56, palette["accent"])
    _fill_rect(canvas, stride, w, h, 62, 62, w - 62, h - 62, palette["card_bg"])
    _fill_rect(canvas, stride, w, h, 62, 62, 84, h - 62, palette["accent_alt"])

    # 3. Decorative geometric play/spool emblem on right column
    _fill_rect(canvas, stride, w, h, 1060, 250, 1170, 470, palette["bg_top"])
    for step in range(80):
        half = max(2, 76 - step)
        _fill_rect(
            canvas,
            stride,
            w,
            h,
            1085 + step,
            360 - half,
            1087 + step,
            360 + half,
            palette["accent_alt"],
        )

    # 4. Top pill badge
    clean_badge = _normalize_glyph_text(badge_text or "VIDEO GUIDE")[:22]
    if clean_badge:
        badge_w = min(900, 44 + (len(clean_badge) * 24))
        _fill_rect(canvas, stride, w, h, 124, 116, 124 + badge_w, 174, palette["accent_alt"])
        _draw_text_line(
            canvas,
            stride,
            w,
            h,
            clean_badge,
            146,
            131,
            4,
            palette["badge_text"],
            shadow_rgb=None,
        )

    # 5. Wrapped headline lines (up to 3 balanced lines, 40x56 px glyphs)
    lines = wrap_thumbnail_lines(clean_title, max_chars_per_line=18, max_lines=3)
    start_y = 228 if len(lines) == 3 else (258 if len(lines) == 2 else 296)
    line_step = 96
    for idx, line in enumerate(lines):
        _draw_text_line(
            canvas,
            stride,
            w,
            h,
            line,
            124,
            start_y + (idx * line_step),
            8,
            palette["title"],
        )

    # 6. Optional subtitle footer line
    clean_sub = _normalize_glyph_text(subtitle)[:32]
    if clean_sub:
        _fill_rect(canvas, stride, w, h, 124, 548, 980, 553, palette["accent"])
        _draw_text_line(
            canvas,
            stride,
            w,
            h,
            clean_sub,
            124,
            574,
            5,
            palette["subtitle"],
        )

    # 7. Encode 24-bit RGB (color_type=2, bit_depth=8) PNG with ONLY IHDR, IDAT, IEND (zero metadata)
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    compressed = zlib.compress(bytes(canvas), level=6)
    canvas[:] = b"\x00" * len(canvas)
    canvas.clear()

    png_bytes = (
        PNG_SIGNATURE
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )
    return png_bytes


def sanitize_and_validate_thumbnail_bytes(raw_bytes: bytes) -> tuple[bytes, str]:
    """Verify PNG/JPEG magic bytes, strip ancillary PNG text/EXIF or JPEG EXIF/COM chunks, and enforce <=2 MiB."""
    if not isinstance(raw_bytes, (bytes, bytearray)) or len(raw_bytes) == 0:
        raise ValueError("Thumbnail image payload is empty.")
    if len(raw_bytes) > MAX_THUMBNAIL_BYTES:
        raise ValueError(
            f"Thumbnail size ({len(raw_bytes)} bytes) exceeds YouTube's {MAX_THUMBNAIL_BYTES}-byte (2 MiB) limit."
        )

    data = bytes(raw_bytes)

    # 1. PNG validation + ancillary metadata chunk stripping
    if data.startswith(PNG_SIGNATURE):
        pos = len(PNG_SIGNATURE)
        out = bytearray(PNG_SIGNATURE)
        saw_ihdr = False
        saw_iend = False
        while pos + 8 <= len(data):
            length = struct.unpack(">I", data[pos : pos + 4])[0]
            ctype = data[pos + 4 : pos + 8]
            chunk_end = pos + 8 + length + 4
            if chunk_end > len(data):
                raise ValueError("Truncated or corrupted PNG chunk structure.")
            if ctype == b"IHDR":
                saw_ihdr = True
            if ctype not in _STRIPPED_PNG_CHUNKS:
                out.extend(data[pos:chunk_end])
            if ctype == b"IEND":
                saw_iend = True
                break
            pos = chunk_end

        if not (saw_ihdr and saw_iend):
            raise ValueError("Invalid PNG image (missing IHDR or IEND chunk).")
        return bytes(out), "image/png"

    # 2. JPEG validation + APP1 (EXIF/XMP) & COM stripping
    if data.startswith(b"\xff\xd8\xff"):
        out = bytearray(b"\xff\xd8")
        pos = 2
        while pos + 2 <= len(data):
            if data[pos] != 0xFF:
                raise ValueError("Malformed JPEG segment marker.")
            while pos < len(data) and data[pos] == 0xFF:
                pos += 1
            if pos >= len(data):
                break
            marker = data[pos]
            pos += 1
            if marker == 0xD9:  # EOI
                out.extend(b"\xff\xd9")
                break
            if marker == 0xDA:  # SOS (entropy-coded scan data through end of file)
                out.extend(b"\xff\xda")
                out.extend(data[pos - 0 :])
                break
            if pos + 2 > len(data):
                raise ValueError("Truncated JPEG segment length.")
            seg_len = struct.unpack(">H", data[pos : pos + 2])[0]
            if seg_len < 2 or (pos + seg_len) > len(data):
                raise ValueError("Invalid JPEG segment length.")
            # Strip APP1 (0xE1 EXIF/XMP), APP13 (0xED IPTC), and COM (0xFE comment)
            if marker not in (0xE1, 0xED, 0xFE):
                out.extend(bytes((0xFF, marker)))
                out.extend(data[pos : pos + seg_len])
            pos += seg_len

        return bytes(out), "image/jpeg"

    raise ValueError("Unsupported thumbnail format (expected PNG or JPEG image bytes).")


def decode_base64_thumbnail(image_base64: str) -> tuple[bytes, str]:
    cleaned = image_base64.strip()
    if cleaned.startswith("data:"):
        _, _, cleaned = cleaned.partition(",")
    try:
        decoded = base64.b64decode(cleaned, validate=True)
    except Exception as exc:
        raise ValueError("Invalid base64-encoded thumbnail image data.") from exc
    return sanitize_and_validate_thumbnail_bytes(decoded)


def upload_thumbnail_to_youtube(
    video_id: str,
    access_token: str,
    image_bytes: bytes,
    send_youtube_fn: Callable[[Request, int], YouTubeHTTPResponse] = default_send_youtube_request,
    timeout: int = 90,
) -> dict[str, Any]:
    """Sanitize PNG/JPEG bytes in memory and upload to YouTube Data API v3 thumbnails.set."""
    valid_vid = validate_youtube_video_id(video_id)
    token = access_token.strip()
    if not token:
        raise ValueError("OAuth access_token is required.")

    sanitized_bytes, mime_type = sanitize_and_validate_thumbnail_bytes(image_bytes)
    url = YOUTUBE_THUMBNAIL_UPLOAD_URL_TEMPLATE.format(video_id=quote(valid_vid, safe=""))

    req = Request(
        url,
        data=sanitized_bytes,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": mime_type,
            "Content-Length": str(len(sanitized_bytes)),
            "Accept": "application/json",
        },
        method="POST",
    )
    resp = send_youtube_fn(req, timeout)
    if resp.status not in (200, 201):
        raise RuntimeError(f"YouTube thumbnails.set returned unexpected HTTP {resp.status}.")

    # Parse response items if JSON returned
    parsed = json.loads(resp.body.decode("utf-8")) if resp.body.strip() else {}
    items = parsed.get("items") if isinstance(parsed, dict) else None
    has_items = bool(isinstance(items, list) and len(items) > 0)

    return {
        "video_id": valid_vid,
        "thumbnail_updated": True,
        "mime_type": mime_type,
        "thumbnail_bytes": len(sanitized_bytes),
        "api_returned_items": has_items,
        "studio_edit_url": f"https://studio.youtube.com/video/{valid_vid}/edit",
    }
