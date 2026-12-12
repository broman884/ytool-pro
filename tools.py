"""Editor helper tools: media viewer/inspector, comment explorer, and SRT/transcript extractor."""

from __future__ import annotations

import html
import re
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse

import yt_dlp


TIMESTAMP_RE = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")
VTT_TIMING_RE = re.compile(
    r"^\s*(?:(\d{1,2}):)?(\d{2}):(\d{2})[.,](\d{3})\s*-->\s*(?:(\d{1,2}):)?(\d{2}):(\d{2})[.,](\d{3})"
)
VTT_TAG_RE = re.compile(r"<[^>]+>")


def detect_platform(url: str) -> str:
    """Identify the platform from a media URL."""
    host = (urlparse((url or "").strip()).hostname or "").lower()
    if any(d in host for d in ("youtube.com", "youtu.be", "music.youtube.com")):
        return "youtube"
    if "instagram.com" in host or "instagr.am" in host:
        return "instagram"
    if "tiktok.com" in host or "vm.tiktok.com" in host:
        return "tiktok"
    return "other"


def parse_time_to_seconds(value: str | int | float | None) -> float | None:
    """Parse SS, MM:SS, or HH:MM:SS into seconds. Returns None when empty."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        if value < 0:
            raise ValueError("Time value cannot be negative.")
        return float(value)

    text = str(value).strip()
    if not text:
        return None

    parts = text.split(":")
    if len(parts) > 3:
        raise ValueError(f"Invalid time format: '{text}'. Use SS, MM:SS, or HH:MM:SS.")
    try:
        nums = [float(p) for p in parts]
    except ValueError as exc:
        raise ValueError(f"Invalid time format: '{text}'. Use SS, MM:SS, or HH:MM:SS.") from exc

    if any(n < 0 for n in nums):
        raise ValueError("Time value cannot be negative.")

    if len(nums) == 1:
        return nums[0]
    if len(nums) == 2:
        return nums[0] * 60.0 + nums[1]
    return nums[0] * 3600.0 + nums[1] * 60.0 + nums[2]


def _format_duration(seconds: Any) -> str:
    if seconds is None:
        return ""
    try:
        total = int(float(seconds))
    except (TypeError, ValueError):
        return ""
    if total < 0:
        return ""
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def _format_upload_date(raw: Any) -> str:
    s = str(raw or "").strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[0:4]}-{s[4:6]}-{s[6:8]}"
    return s


def inspect_media(url: str) -> dict[str, Any]:
    """Inspect a YouTube, Instagram, or TikTok URL without downloading media."""
    url = (url or "").strip()
    if not url:
        raise ValueError("URL cannot be empty.")

    ydl_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)

    if not info:
        raise RuntimeError("Could not extract media metadata for this URL.")

    if isinstance(info.get("entries"), list) and info["entries"]:
        info = next((e for e in info["entries"] if isinstance(e, dict)), info)

    platform = detect_platform(info.get("webpage_url") or url)
    vid = str(info.get("id") or "")

    # Deduplicate thumbnails and sort highest resolution first
    seen_urls: set[str] = set()
    thumbs: list[dict[str, Any]] = []
    for t in info.get("thumbnails") or []:
        if not isinstance(t, dict):
            continue
        turl = (t.get("url") or "").strip()
        if not turl or turl in seen_urls:
            continue
        seen_urls.add(turl)
        w = int(t.get("width") or 0)
        h = int(t.get("height") or 0)
        res = t.get("resolution") or (f"{w}x{h}" if w and h else "Unknown")
        thumbs.append({"url": turl, "width": w, "height": h, "resolution": res})

    if platform == "youtube" and vid:
        for label, suffix, w, h in (
            ("Max Resolution (1280x720)", "maxresdefault.jpg", 1280, 720),
            ("Standard HQ (480x360)", "hqdefault.jpg", 480, 360),
        ):
            yt_turl = f"https://i.ytimg.com/vi/{vid}/{suffix}"
            if yt_turl not in seen_urls:
                seen_urls.add(yt_turl)
                thumbs.append({"url": yt_turl, "width": w, "height": h, "resolution": label})

    thumbs.sort(key=lambda item: (item["width"] * item["height"], item["width"]), reverse=True)
    primary_thumb = info.get("thumbnail") or (thumbs[0]["url"] if thumbs else "")

    heights: set[int] = set()
    abr_values: set[int] = set()
    for f in info.get("formats") or []:
        if not isinstance(f, dict):
            continue
        fh = f.get("height")
        if isinstance(fh, int) and fh > 0 and f.get("vcodec") not in (None, "none"):
            heights.add(fh)
        abr = f.get("abr")
        if isinstance(abr, (int, float)) and abr > 0 and f.get("acodec") not in (None, "none"):
            abr_values.add(int(round(abr)))

    embed_url = f"https://www.youtube.com/embed/{vid}" if platform == "youtube" and vid else ""

    return {
        "platform": platform,
        "id": vid,
        "url": info.get("webpage_url") or url,
        "title": info.get("title") or "Untitled Media",
        "uploader": info.get("uploader") or info.get("channel") or "",
        "uploader_url": info.get("uploader_url") or info.get("channel_url") or "",
        "upload_date": _format_upload_date(info.get("upload_date")),
        "duration": info.get("duration"),
        "duration_text": _format_duration(info.get("duration")),
        "view_count": info.get("view_count"),
        "like_count": info.get("like_count"),
        "comment_count": info.get("comment_count"),
        "description": info.get("description") or "",
        "tags": list(info.get("tags") or [])[:30],
        "thumbnail": primary_thumb,
        "thumbnails": thumbs[:12],
        "embed_url": embed_url,
        "formats_summary": {
            "video_heights": sorted(heights, reverse=True),
            "audio_bitrates": sorted(abr_values, reverse=True),
        },
    }


def fetch_comments(url: str, max_comments: int = 200, sort: str = "top") -> dict[str, Any]:
    """Fetch comments from a YouTube or TikTok video URL for search and export."""
    url = (url or "").strip()
    if not url:
        raise ValueError("URL cannot be empty.")

    try:
        limit = int(max_comments)
    except (TypeError, ValueError):
        limit = 200
    limit = max(10, min(500, limit))
    sort_mode = "new" if str(sort).lower() == "new" else "top"

    ydl_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "getcomments": True,
        "extractor_args": {
            "youtube": {
                "max_comments": [str(limit), "all", "20", "2"],
                "comment_sort": [sort_mode],
            }
        },
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)

    if not info:
        raise RuntimeError("Could not extract comments for this URL.")

    raw_comments = (info.get("comments") or [])[:limit]
    normalized: list[dict[str, Any]] = []
    for c in raw_comments:
        if not isinstance(c, dict):
            continue
        text = str(c.get("text") or "").strip()
        normalized.append(
            {
                "id": str(c.get("id") or ""),
                "author": str(c.get("author") or "Anonymous"),
                "text": text,
                "like_count": int(c.get("like_count") or 0),
                "timestamp": c.get("timestamp"),
                "time_text": str(c.get("_time_text") or ""),
                "is_favorited": bool(c.get("is_favorited")),
                "parent": str(c.get("parent") or "root"),
                "has_timestamp": bool(TIMESTAMP_RE.search(text)),
            }
        )

    return {
        "title": info.get("title") or "Untitled Video",
        "platform": detect_platform(info.get("webpage_url") or url),
        "url": info.get("webpage_url") or url,
        "total_fetched": len(normalized),
        "comments": normalized,
    }


def _to_srt_timestamp(h: str | None, m: str, s: str, ms: str) -> str:
    hours = int(h or "0")
    return f"{hours:02d}:{int(m):02d}:{int(s):02d},{int(ms):03d}"


def _parse_vtt(vtt_text: str) -> list[dict[str, str]]:
    """Parse WebVTT cues into clean deduplicated segments."""
    lines = vtt_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    cues: list[dict[str, str]] = []
    i = 0
    while i < len(lines):
        match = VTT_TIMING_RE.match(lines[i])
        if not match:
            i += 1
            continue

        start_srt = _to_srt_timestamp(match.group(1), match.group(2), match.group(3), match.group(4))
        end_srt = _to_srt_timestamp(match.group(5), match.group(6), match.group(7), match.group(8))
        i += 1

        text_lines: list[str] = []
        while i < len(lines) and lines[i].strip() != "":
            cleaned = VTT_TAG_RE.sub("", lines[i])
            cleaned = html.unescape(cleaned).strip()
            if cleaned and cleaned != "[Music]" or cleaned == "[Music]":
                if cleaned:
                    text_lines.append(cleaned)
            i += 1

        cue_text = " ".join(text_lines).strip()
        if not cue_text:
            continue

        # YouTube auto-captions often repeat the previous line as a rolling cue.
        if cues and cues[-1]["text"] == cue_text:
            cues[-1]["end_text"] = end_srt
        else:
            cues.append({"start_text": start_srt, "end_text": end_srt, "text": cue_text})

    return cues


def fetch_subtitles(url: str, lang: str = "en") -> dict[str, Any]:
    """Fetch manual or auto-generated subtitles/transcript and return cues + SRT."""
    url = (url or "").strip()
    if not url:
        raise ValueError("URL cannot be empty.")

    requested_lang = (lang or "en").strip().lower()
    ydl_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "writesubtitles": True,
        "writeautomaticsub": True,
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)
        if not info:
            raise RuntimeError("Could not extract subtitle metadata for this URL.")

        title = info.get("title") or "Untitled Video"
        manual_subs = info.get("subtitles") or {}
        auto_subs = info.get("automatic_captions") or {}

        all_langs = sorted(set(list(manual_subs.keys()) + list(auto_subs.keys())))
        if not all_langs:
            return {
                "title": title,
                "url": info.get("webpage_url") or url,
                "language_used": "",
                "is_auto": False,
                "available_languages": [],
                "cues": [],
                "srt": "",
                "plain_text": "",
                "message": "No subtitles or auto-captions are available for this video.",
            }

        def pick_from(source: dict[str, Any]) -> str | None:
            if not source:
                return None
            lower_map = {k.lower(): k for k in source}
            if requested_lang in lower_map:
                return lower_map[requested_lang]
            for k_low, k_orig in lower_map.items():
                if k_low.startswith(requested_lang + "-"):
                    return k_orig
            return None

        chosen_lang = pick_from(manual_subs)
        is_auto = False
        chosen_tracks = manual_subs.get(chosen_lang) if chosen_lang else None

        if not chosen_tracks:
            chosen_lang = pick_from(auto_subs)
            if chosen_lang:
                is_auto = True
                chosen_tracks = auto_subs.get(chosen_lang)

        if not chosen_tracks:
            if manual_subs:
                chosen_lang = next(iter(manual_subs.keys()))
                chosen_tracks = manual_subs[chosen_lang]
                is_auto = False
            else:
                chosen_lang = next(iter(auto_subs.keys()))
                chosen_tracks = auto_subs[chosen_lang]
                is_auto = True

        vtt_track = next(
            (t for t in chosen_tracks if isinstance(t, dict) and t.get("ext") == "vtt" and t.get("url")),
            None,
        )
        if not vtt_track:
            return {
                "title": title,
                "url": info.get("webpage_url") or url,
                "language_used": chosen_lang or "",
                "is_auto": is_auto,
                "available_languages": all_langs,
                "cues": [],
                "srt": "",
                "plain_text": "",
                "message": "No WebVTT subtitle track was available to parse.",
            }

        try:
            with ydl.urlopen(vtt_track["url"]) as resp:
                vtt_text = resp.read().decode("utf-8", errors="replace")
        except Exception as exc:
            return {
                "title": title,
                "url": info.get("webpage_url") or url,
                "language_used": chosen_lang or "",
                "is_auto": is_auto,
                "available_languages": all_langs,
                "cues": [],
                "srt": "",
                "plain_text": "",
                "message": f"Subtitles temporarily unavailable ({exc}).",
            }

    cues = _parse_vtt(vtt_text)
    srt_blocks = [
        f"{idx}\n{cue['start_text']} --> {cue['end_text']}\n{cue['text']}"
        for idx, cue in enumerate(cues, start=1)
    ]
    srt_text = "\n\n".join(srt_blocks)
    plain_text = "\n".join(f"[{cue['start_text'].split(',')[0]}] {cue['text']}" for cue in cues)

    return {
        "title": title,
        "url": info.get("webpage_url") or url,
        "language_used": chosen_lang or "",
        "is_auto": is_auto,
        "available_languages": all_langs,
        "cues": cues,
        "srt": srt_text,
        "plain_text": plain_text,
        "message": "" if cues else "Subtitle file was empty.",
    }
