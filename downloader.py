"""YouTube Playlist to MP3 Converter (128 kbps default) — core engine and CLI."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time
import uuid
from typing import Any

import yt_dlp

from tools import detect_platform, parse_time_to_seconds


def _get_default_output_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "downloads"
    return Path(__file__).resolve().parent / "downloads"


INVALID_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
DEFAULT_OUTPUT_DIR = _get_default_output_dir()
VALID_BITRATES = ("128", "192", "256", "320")


class CancelledError(Exception):
    """Raised internally when a download job is cancelled."""


def sanitize_filename(name: str, fallback: str = "YouTube Playlist") -> str:
    """Strip Windows-invalid path characters and normalize whitespace."""
    if not name:
        return fallback
    cleaned = INVALID_FILENAME_CHARS_RE.sub("_", name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned or fallback


def read_archive_ids(archive_path: Path) -> set[str]:
    """Read yt-dlp download archive IDs (e.g. 'youtube <id>') into a set."""
    if not archive_path.is_file():
        return set()
    ids: set[str] = set()
    try:
        with archive_path.open("r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                stripped = line.strip()
                if stripped:
                    ids.add(stripped)
    except OSError:
        pass
    return ids


def _format_duration(seconds: Any) -> str:
    """Format seconds into MM:SS or H:MM:SS."""
    if seconds is None:
        return ""
    try:
        total = int(float(seconds))
    except (TypeError, ValueError):
        return ""
    if total < 0:
        return ""
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _build_track_url(entry: dict[str, Any]) -> str:
    """Build a canonical watch URL from a flat playlist entry."""
    webpage_url = entry.get("webpage_url") or entry.get("url")
    video_id = entry.get("id")
    if isinstance(webpage_url, str) and webpage_url.startswith("http"):
        return webpage_url
    if isinstance(video_id, str) and video_id:
        return f"https://www.youtube.com/watch?v={video_id}"
    return ""


def fetch_playlist_info(url: str, output_dir: str | Path | None = None) -> dict[str, Any]:
    """Inspect a YouTube playlist or video URL without downloading media."""
    url = (url or "").strip()
    if not url:
        raise ValueError("URL cannot be empty.")

    base_out = Path(output_dir).expanduser().resolve() if output_dir else DEFAULT_OUTPUT_DIR
    ydl_opts: dict[str, Any] = {
        "extract_flat": "in_playlist",
        "quiet": True,
        "no_warnings": True,
        "ignoreerrors": True,
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)

    if not info:
        raise RuntimeError("Could not extract metadata for this URL.")

    entries = info.get("entries")
    is_playlist = entries is not None

    if is_playlist:
        title = info.get("title") or "YouTube Playlist"
        uploader = info.get("uploader") or info.get("channel") or ""
        raw_entries = list(entries)
    else:
        title = info.get("title") or "YouTube Audio"
        uploader = info.get("uploader") or info.get("channel") or ""
        raw_entries = [info]

    folder_name = sanitize_filename(title, fallback="YouTube Playlist" if is_playlist else "YouTube Audio")
    target_dir = base_out / folder_name
    archive_ids = read_archive_ids(target_dir / "download_archive.txt")

    tracks: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_entries, start=1):
        if not isinstance(entry, dict):
            continue
        vid = entry.get("id") or ""
        track_title = entry.get("title") or f"Track {idx}"
        track_url = _build_track_url(entry)
        if not track_url:
            continue
        unavailable = track_title in ("[Deleted video]", "[Private video]")
        already_downloaded = bool(vid and f"youtube {vid}" in archive_ids)
        tracks.append(
            {
                "index": idx,
                "id": vid,
                "title": track_title,
                "url": track_url,
                "duration": entry.get("duration"),
                "duration_text": _format_duration(entry.get("duration")),
                "already_downloaded": already_downloaded,
                "unavailable": unavailable,
            }
        )

    return {
        "title": title,
        "uploader": uploader,
        "is_playlist": is_playlist,
        "url": url,
        "target_dir": str(target_dir),
        "tracks": tracks,
    }


class PlaylistDownloadJob:
    """Manages an asynchronous playlist-to-MP3 download with SSE event broadcasting."""

    def __init__(
        self,
        url: str,
        bitrate: str = "128",
        output_dir: str | Path | None = None,
        selected_indices: list[int] | None = None,
        embed_thumbnail: bool = False,
        playlist_info: dict[str, Any] | None = None,
        job_id: str | None = None,
    ) -> None:
        self.job_id = job_id or uuid.uuid4().hex[:12]
        self.url = url.strip()
        self.bitrate = str(bitrate) if str(bitrate) in VALID_BITRATES else "128"
        self.output_dir = str(Path(output_dir).expanduser().resolve() if output_dir else DEFAULT_OUTPUT_DIR)
        self.selected_indices = set(int(i) for i in selected_indices) if selected_indices else None
        self.embed_thumbnail = bool(embed_thumbnail)
        self.playlist_info = playlist_info

        self.cancel_event = threading.Event()
        self._lock = threading.Lock()
        self._subscribers: list[queue.Queue[dict[str, Any]]] = []

        self.status = "idle"
        self.playlist_title = ""
        self.target_dir = ""
        self.total = 0
        self.completed = 0
        self.skipped = 0
        self.failed = 0
        self.current_track: dict[str, Any] | None = None
        self.tracks_status: dict[int, dict[str, Any]] = {}
        self.output_files: list[str] = []
        self.logs: list[str] = []
        self.error_message = ""

    def subscribe(self) -> queue.Queue[dict[str, Any]]:
        """Register a subscriber queue for SSE updates."""
        q: queue.Queue[dict[str, Any]] = queue.Queue()
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[dict[str, Any]]) -> None:
        """Remove a subscriber queue."""
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def _emit(self, event_type: str, payload: dict[str, Any] | None = None) -> None:
        event = {"type": event_type, "job_id": self.job_id, **(payload or {})}
        with self._lock:
            subscribers = list(self._subscribers)
        for q in subscribers:
            q.put(event)

    def _log(self, message: str) -> None:
        timestamp = time.strftime("%H:%M:%S")
        line = f"[{timestamp}] {message}"
        with self._lock:
            self.logs.append(line)
            if len(self.logs) > 500:
                self.logs = self.logs[-500:]
        self._emit("log", {"line": line})

    def _set_track_status(self, index: int, status: str, **extra: Any) -> None:
        with self._lock:
            entry = self.tracks_status.setdefault(index, {"index": index})
            entry["status"] = status
            entry.update(extra)
        self._emit("track_status", {"index": index, "status": status, **extra})

    def snapshot(self) -> dict[str, Any]:
        """Return a thread-safe snapshot of the current job state."""
        with self._lock:
            return {
                "job_id": self.job_id,
                "status": self.status,
                "url": self.url,
                "bitrate": self.bitrate,
                "playlist_title": self.playlist_title,
                "target_dir": self.target_dir,
                "total": self.total,
                "completed": self.completed,
                "skipped": self.skipped,
                "failed": self.failed,
                "current_track": dict(self.current_track) if self.current_track else None,
                "tracks_status": {str(k): dict(v) for k, v in self.tracks_status.items()},
                "output_files": list(self.output_files),
                "logs": list(self.logs),
                "error_message": self.error_message,
            }

    def cancel(self) -> None:
        """Request cancellation of the running job."""
        self.cancel_event.set()
        self._log("Cancellation requested by user...")

    def run(self) -> None:
        """Execute the playlist download synchronously (call in a background thread)."""
        with self._lock:
            self.status = "running"
        self._emit("job_started", {"snapshot": self.snapshot()})

        try:
            info = self.playlist_info or fetch_playlist_info(self.url, self.output_dir)
            tracks = info.get("tracks", [])
            if self.selected_indices is not None:
                tracks = [t for t in tracks if t["index"] in self.selected_indices]

            target_dir = Path(info["target_dir"])
            target_dir.mkdir(parents=True, exist_ok=True)
            archive_path = target_dir / "download_archive.txt"

            with self._lock:
                self.playlist_title = info.get("title", "YouTube Playlist")
                self.target_dir = str(target_dir)
                self.total = len(tracks)
                for t in tracks:
                    self.tracks_status[t["index"]] = {
                        "index": t["index"],
                        "title": t["title"],
                        "status": "queued",
                        "percent": 0.0,
                    }

            self._log(
                f"Starting download: '{self.playlist_title}' ({self.total} track(s), {self.bitrate} kbps MP3) -> {target_dir}"
            )
            self._emit("job_plan", {"snapshot": self.snapshot()})

            is_playlist = bool(info.get("is_playlist", True))
            index_width = max(3, len(str(max((t["index"] for t in tracks), default=1))))

            for pos, track in enumerate(tracks, start=1):
                if self.cancel_event.is_set():
                    break

                idx = track["index"]
                vid = track.get("id", "")
                title = track.get("title", f"Track {idx}")
                track_url = track["url"]

                if track.get("unavailable"):
                    with self._lock:
                        self.failed += 1
                    self._set_track_status(idx, "failed", error="Video unavailable or private")
                    self._log(f"[{pos}/{self.total}] Failed (unavailable): {title}")
                    continue

                archive_ids = read_archive_ids(archive_path)
                if vid and f"youtube {vid}" in archive_ids:
                    with self._lock:
                        self.skipped += 1
                    self._set_track_status(idx, "skipped", percent=100.0)
                    self._log(f"[{pos}/{self.total}] Skipped (already in archive): {title}")
                    self._emit("job_progress", {"snapshot": self.snapshot()})
                    continue

                with self._lock:
                    self.current_track = {
                        "index": idx,
                        "position": pos,
                        "title": title,
                        "percent": 0.0,
                        "speed": "",
                        "eta": "",
                        "phase": "downloading",
                    }
                self._set_track_status(idx, "downloading", percent=0.0)
                self._emit("job_progress", {"snapshot": self.snapshot()})
                self._log(f"[{pos}/{self.total}] Downloading: {title}")

                try:
                    out_name = self._download_single_track(
                        track_url=track_url,
                        track_index=idx,
                        index_width=index_width,
                        is_playlist=is_playlist,
                        target_dir=target_dir,
                        archive_path=archive_path,
                    )
                    with self._lock:
                        self.completed += 1
                        if out_name and out_name not in self.output_files:
                            self.output_files.append(out_name)
                    self._set_track_status(idx, "done", percent=100.0, filename=out_name)
                    self._log(f"[{pos}/{self.total}] Done ({self.bitrate}k MP3): {title}")
                except CancelledError:
                    self._set_track_status(idx, "cancelled")
                    break
                except Exception as exc:
                    with self._lock:
                        self.failed += 1
                    err_text = str(exc).splitlines()[0] if str(exc) else "Unknown error"
                    self._set_track_status(idx, "failed", error=err_text)
                    self._log(f"[{pos}/{self.total}] Error on '{title}': {err_text}")

                self._emit("job_progress", {"snapshot": self.snapshot()})

                # Polite pause between tracks on large playlists
                if pos < self.total and self.cancel_event.wait(0.5):
                    break

            with self._lock:
                self.current_track = None
                if self.cancel_event.is_set():
                    self.status = "cancelled"
                else:
                    self.status = "done"

            snap = self.snapshot()
            if snap["status"] == "cancelled":
                self._log(
                    f"Cancelled. Downloaded: {snap['completed']}, Skipped: {snap['skipped']}, Failed: {snap['failed']}."
                )
                self._emit("job_cancelled", {"snapshot": snap})
            else:
                self._log(
                    f"Finished! Downloaded: {snap['completed']}, Skipped: {snap['skipped']}, Failed: {snap['failed']}."
                )
                self._emit("job_done", {"snapshot": snap})

        except Exception as exc:
            with self._lock:
                self.status = "error"
                self.current_track = None
                self.error_message = str(exc)
            self._log(f"Fatal error: {exc}")
            self._emit("job_error", {"snapshot": self.snapshot(), "error": str(exc)})

    def _download_single_track(
        self,
        track_url: str,
        track_index: int,
        index_width: int,
        is_playlist: bool,
        target_dir: Path,
        archive_path: Path,
    ) -> str:
        if self.cancel_event.is_set():
            raise CancelledError()

        prefix = f"{track_index:0{index_width}d} - " if is_playlist else ""
        outtmpl = str(target_dir / f"{prefix}%(title)s.%(ext)s")
        captured_filepath: list[str] = []

        postprocessors: list[dict[str, Any]] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": self.bitrate,
            },
            {"key": "FFmpegMetadata"},
        ]
        if self.embed_thumbnail:
            postprocessors.append({"key": "EmbedThumbnail"})

        def progress_hook(d: dict[str, Any]) -> None:
            if self.cancel_event.is_set():
                raise CancelledError()
            status = d.get("status")
            if status == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                downloaded = d.get("downloaded_bytes") or 0
                pct = round((downloaded / total) * 100, 1) if total else 0.0
                speed = d.get("_speed_str") or ""
                eta = d.get("_eta_str") or ""
                with self._lock:
                    if self.current_track:
                        self.current_track.update(
                            {
                                "percent": pct,
                                "speed": speed.strip(),
                                "eta": eta.strip(),
                                "phase": "downloading",
                            }
                        )
                self._emit(
                    "track_progress",
                    {
                        "index": track_index,
                        "percent": pct,
                        "speed": speed.strip(),
                        "eta": eta.strip(),
                        "phase": "downloading",
                    },
                )
            elif status == "finished":
                with self._lock:
                    if self.current_track:
                        self.current_track.update(
                            {"percent": 100.0, "phase": "converting", "speed": "", "eta": ""}
                        )
                self._set_track_status(track_index, "converting", percent=100.0)

        def postprocessor_hook(d: dict[str, Any]) -> None:
            if self.cancel_event.is_set():
                raise CancelledError()
            if d.get("status") == "started":
                with self._lock:
                    if self.current_track:
                        self.current_track["phase"] = "converting"
                self._set_track_status(track_index, "converting", percent=100.0)
            elif d.get("status") == "finished":
                fp = (d.get("info_dict") or {}).get("filepath")
                if fp:
                    captured_filepath.append(str(fp))

        ydl_opts: dict[str, Any] = {
            "format": "bestaudio/best",
            "outtmpl": outtmpl,
            "noplaylist": True,
            "postprocessors": postprocessors,
            "writethumbnail": self.embed_thumbnail,
            "download_archive": str(archive_path),
            "retries": 3,
            "fragment_retries": 3,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "windowsfilenames": True,
            "progress_hooks": [progress_hook],
            "postprocessor_hooks": [postprocessor_hook],
        }

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([track_url])

        if captured_filepath:
            p = Path(captured_filepath[-1])
            if p.is_file():
                return p.name
            mp3_cand = p.with_suffix(".mp3")
            if mp3_cand.is_file():
                return mp3_cand.name
        return ""


class SingleMediaDownloadJob:
    """Downloads a single YouTube, Instagram, or TikTok item (MP3/WAV/MP4/B-Roll + optional trim)."""

    def __init__(
        self,
        url: str,
        mode: str = "audio",
        audio_format: str = "mp3",
        bitrate: str = "128",
        video_quality: str = "1080",
        start_time: str | None = None,
        end_time: str | None = None,
        output_dir: str | Path | None = None,
        embed_thumbnail: bool = False,
        job_id: str | None = None,
    ) -> None:
        self.job_id = job_id or uuid.uuid4().hex[:12]
        self.url = (url or "").strip()
        self.mode = mode if mode in ("audio", "video", "broll") else "audio"
        self.audio_format = audio_format if audio_format in ("mp3", "wav") else "mp3"
        self.bitrate = str(bitrate) if str(bitrate) in VALID_BITRATES else "128"
        self.video_quality = str(video_quality) if str(video_quality) in ("best", "1080", "720", "480", "360") else "1080"
        self.start_time = (start_time or "").strip()
        self.end_time = (end_time or "").strip()
        self.output_dir = str(Path(output_dir).expanduser().resolve() if output_dir else DEFAULT_OUTPUT_DIR)
        self.embed_thumbnail = bool(embed_thumbnail)

        self.cancel_event = threading.Event()
        self._lock = threading.Lock()
        self._subscribers: list[queue.Queue[dict[str, Any]]] = []

        self.status = "idle"
        self.playlist_title = ""
        self.target_dir = str(Path(self.output_dir) / "Single Downloads")
        self.total = 1
        self.completed = 0
        self.skipped = 0
        self.failed = 0
        self.current_track: dict[str, Any] | None = None
        self.tracks_status: dict[int, dict[str, Any]] = {}
        self.output_files: list[str] = []
        self.logs: list[str] = []
        self.error_message = ""

    def subscribe(self) -> queue.Queue[dict[str, Any]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue()
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[dict[str, Any]]) -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def _emit(self, event_type: str, payload: dict[str, Any] | None = None) -> None:
        event = {"type": event_type, "job_id": self.job_id, **(payload or {})}
        with self._lock:
            subscribers = list(self._subscribers)
        for q in subscribers:
            q.put(event)

    def _log(self, message: str) -> None:
        timestamp = time.strftime("%H:%M:%S")
        line = f"[{timestamp}] {message}"
        with self._lock:
            self.logs.append(line)
            if len(self.logs) > 300:
                self.logs = self.logs[-300:]
        self._emit("log", {"line": line})

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "job_id": self.job_id,
                "status": self.status,
                "url": self.url,
                "mode": self.mode,
                "audio_format": self.audio_format,
                "bitrate": self.bitrate,
                "video_quality": self.video_quality,
                "playlist_title": self.playlist_title,
                "target_dir": self.target_dir,
                "total": self.total,
                "completed": self.completed,
                "skipped": self.skipped,
                "failed": self.failed,
                "current_track": dict(self.current_track) if self.current_track else None,
                "tracks_status": {str(k): dict(v) for k, v in self.tracks_status.items()},
                "output_files": list(self.output_files),
                "logs": list(self.logs),
                "error_message": self.error_message,
            }

    def cancel(self) -> None:
        self.cancel_event.set()
        self._log("Cancellation requested by user...")

    def run(self) -> None:
        with self._lock:
            self.status = "running"
        self._emit("job_started", {"snapshot": self.snapshot()})

        try:
            target_dir = Path(self.target_dir)
            target_dir.mkdir(parents=True, exist_ok=True)

            start_s = parse_time_to_seconds(self.start_time)
            end_s = parse_time_to_seconds(self.end_time)
            if start_s is not None and end_s is not None and end_s <= start_s:
                raise ValueError("End time must be greater than start time.")

            platform = detect_platform(self.url).upper()
            self._log(f"Preparing {platform} {self.mode} download -> {target_dir}")
            if start_s is not None or end_s is not None:
                self._log(
                    f"Clip trim active: {start_s if start_s is not None else 0:.1f}s -> "
                    f"{f'{end_s:.1f}s' if end_s is not None else 'end'}"
                )

            with self._lock:
                self.current_track = {
                    "index": 1,
                    "position": 1,
                    "title": self.url,
                    "percent": 0.0,
                    "speed": "",
                    "eta": "",
                    "phase": "downloading",
                }
            self._emit("job_progress", {"snapshot": self.snapshot()})

            captured_files: list[str] = []
            before_files = {p.name: p.stat().st_mtime for p in target_dir.iterdir() if p.is_file()}

            def progress_hook(d: dict[str, Any]) -> None:
                if self.cancel_event.is_set():
                    raise CancelledError()
                status = d.get("status")
                info_dict = d.get("info_dict") or {}
                title = info_dict.get("title") or self.url
                if status == "downloading":
                    total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                    downloaded = d.get("downloaded_bytes") or 0
                    pct = round((downloaded / total) * 100, 1) if total else 0.0
                    speed = (d.get("_speed_str") or "").strip()
                    eta = (d.get("_eta_str") or "").strip()
                    with self._lock:
                        self.playlist_title = title
                        if self.current_track:
                            self.current_track.update(
                                {"title": title, "percent": pct, "speed": speed, "eta": eta, "phase": "downloading"}
                            )
                    self._emit(
                        "track_progress",
                        {"index": 1, "percent": pct, "speed": speed, "eta": eta, "phase": "downloading"},
                    )
                elif status == "finished":
                    fn = d.get("filename")
                    if fn:
                        captured_files.append(str(fn))
                    with self._lock:
                        self.playlist_title = title
                        if self.current_track:
                            self.current_track.update(
                                {"title": title, "percent": 100.0, "phase": "converting", "speed": "", "eta": ""}
                            )
                    self._emit("track_progress", {"index": 1, "percent": 100.0, "phase": "converting"})

            def postprocessor_hook(d: dict[str, Any]) -> None:
                if self.cancel_event.is_set():
                    raise CancelledError()
                if d.get("status") == "started":
                    with self._lock:
                        if self.current_track:
                            self.current_track["phase"] = "converting"
                    self._emit("track_progress", {"index": 1, "percent": 100.0, "phase": "converting"})
                elif d.get("status") == "finished":
                    fp = (d.get("info_dict") or {}).get("filepath")
                    if fp:
                        captured_files.append(str(fp))

            postprocessors: list[dict[str, Any]] = []
            ydl_opts: dict[str, Any] = {
                "outtmpl": str(target_dir / "%(title)s.%(ext)s"),
                "noplaylist": True,
                "retries": 3,
                "fragment_retries": 3,
                "quiet": True,
                "no_warnings": True,
                "noprogress": True,
                "windowsfilenames": True,
                "progress_hooks": [progress_hook],
                "postprocessor_hooks": [postprocessor_hook],
            }

            if start_s is not None or end_s is not None:
                ydl_opts["download_ranges"] = yt_dlp.utils.download_range_func(
                    None, [(start_s or 0.0, end_s if end_s is not None else float("inf"))]
                )
                ydl_opts["force_keyframes_at_cuts"] = True

            if self.mode == "audio":
                ydl_opts["format"] = "bestaudio/best"
                pp_audio: dict[str, Any] = {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": self.audio_format,
                }
                if self.audio_format == "mp3":
                    pp_audio["preferredquality"] = self.bitrate
                postprocessors.append(pp_audio)
                postprocessors.append({"key": "FFmpegMetadata"})
                if self.embed_thumbnail and self.audio_format == "mp3":
                    ydl_opts["writethumbnail"] = True
                    postprocessors.append({"key": "EmbedThumbnail"})
            else:
                q = self.video_quality
                if q == "best":
                    fmt = (
                        "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best[ext=mp4]/best"
                        if self.mode == "video"
                        else "bestvideo[ext=mp4]/bestvideo/best[ext=mp4]/best"
                    )
                else:
                    fmt = (
                        f"bestvideo[height<={q}][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<={q}]+bestaudio/best[height<={q}]/best"
                        if self.mode == "video"
                        else f"bestvideo[height<={q}][ext=mp4]/bestvideo[height<={q}]/best[height<={q}]/best"
                    )
                ydl_opts["format"] = fmt
                ydl_opts["merge_output_format"] = "mp4"
                postprocessors.append({"key": "FFmpegMetadata"})

            ydl_opts["postprocessors"] = postprocessors

            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(self.url, download=True)
                if info and not self.playlist_title:
                    with self._lock:
                        self.playlist_title = info.get("title") or self.url

            # Resolve final output file
            resolved_file: Path | None = None
            for cand in reversed(captured_files):
                p = Path(cand)
                if p.is_file():
                    resolved_file = p
                    break
                if self.mode == "audio":
                    alt = p.with_suffix(f".{self.audio_format}")
                    if alt.is_file():
                        resolved_file = alt
                        break
                else:
                    alt = p.with_suffix(".mp4")
                    if alt.is_file():
                        resolved_file = alt
                        break

            if resolved_file is None:
                changed = [
                    p
                    for p in target_dir.iterdir()
                    if p.is_file() and (p.name not in before_files or p.stat().st_mtime > before_files[p.name])
                ]
                if changed:
                    resolved_file = max(changed, key=lambda p: p.stat().st_mtime)

            # For Muted B-Roll mode, strip any audio track cleanly via ffmpeg
            if self.mode == "broll" and resolved_file and resolved_file.is_file():
                muted_tmp = resolved_file.with_name(f"{resolved_file.stem}.muted_tmp{resolved_file.suffix}")
                run_kwargs: dict[str, Any] = {
                    "check": True,
                    "stdout": subprocess.DEVNULL,
                    "stderr": subprocess.DEVNULL,
                }
                if sys.platform.startswith("win"):
                    run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                subprocess.run(
                    ["ffmpeg", "-y", "-i", str(resolved_file), "-c:v", "copy", "-an", str(muted_tmp)],
                    **run_kwargs,
                )
                os.replace(str(muted_tmp), str(resolved_file))
                self._log("Stripped audio track for silent B-Roll.")

            with self._lock:
                self.completed = 1
                self.current_track = None
                self.status = "done"
                if resolved_file and resolved_file.is_file():
                    self.output_files = [resolved_file.name]

            self._log(
                f"Done! Saved: {self.output_files[0] if self.output_files else self.playlist_title}"
            )
            self._emit("job_done", {"snapshot": self.snapshot()})

        except CancelledError:
            with self._lock:
                self.status = "cancelled"
                self.current_track = None
            self._log("Download cancelled.")
            self._emit("job_cancelled", {"snapshot": self.snapshot()})
        except Exception as exc:
            with self._lock:
                self.status = "error"
                self.failed = 1
                self.current_track = None
                self.error_message = str(exc)
            self._log(f"Error: {exc}")
            self._emit("job_error", {"snapshot": self.snapshot(), "error": str(exc)})


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for downloading a YouTube playlist or video as 128k MP3."""
    parser = argparse.ArgumentParser(
        description="Download a YouTube playlist or video as MP3 audio (128 kbps default)."
    )
    parser.add_argument("url", help="YouTube playlist or video URL")
    parser.add_argument(
        "--bitrate",
        choices=VALID_BITRATES,
        default="128",
        help="Target MP3 bitrate in kbps (default: 128)",
    )
    parser.add_argument(
        "--out",
        default=str(DEFAULT_OUTPUT_DIR),
        help=f"Base output directory (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument("--start", type=int, default=1, help="Start playlist index (1-based)")
    parser.add_argument("--end", type=int, default=None, help="End playlist index (1-based, inclusive)")
    parser.add_argument(
        "--thumbnail",
        action="store_true",
        help="Embed video thumbnail as MP3 cover art",
    )

    args = parser.parse_args(argv)

    print(f"Inspecting URL: {args.url}")
    info = fetch_playlist_info(args.url, args.out)
    tracks = info["tracks"]
    if not tracks:
        print("No downloadable tracks found.")
        return 1

    start_idx = max(1, args.start)
    end_idx = args.end if args.end is not None else max(t["index"] for t in tracks)
    selected = [t["index"] for t in tracks if start_idx <= t["index"] <= end_idx]

    print(
        f"Playlist: {info['title']} | Total tracks: {len(tracks)} | Selected: {len(selected)} | Bitrate: {args.bitrate}k MP3"
    )
    print(f"Saving to: {info['target_dir']}")

    job = PlaylistDownloadJob(
        url=args.url,
        bitrate=args.bitrate,
        output_dir=args.out,
        selected_indices=selected,
        embed_thumbnail=args.thumbnail,
        playlist_info=info,
    )
    q = job.subscribe()

    def print_events() -> None:
        while True:
            ev = q.get()
            etype = ev.get("type")
            if etype == "log":
                print(ev["line"], flush=True)
            elif etype in ("job_done", "job_cancelled", "job_error"):
                break

    printer = threading.Thread(target=print_events, daemon=True)
    printer.start()

    try:
        job.run()
    except KeyboardInterrupt:
        job.cancel()

    printer.join(timeout=2.0)
    snap = job.snapshot()
    return 0 if snap["status"] == "done" and snap["failed"] == 0 else (0 if snap["completed"] > 0 or snap["skipped"] > 0 else 1)


if __name__ == "__main__":
    sys.exit(main())
