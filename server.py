"""Local & deployable web server for EditKit Studio (YouTube, Instagram, TikTok creator tools)."""

from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import mimetypes
import os
from pathlib import Path
import queue
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse
import urllib.request
import webbrowser
import zipfile

from downloader import (
    DEFAULT_OUTPUT_DIR,
    PlaylistDownloadJob,
    SingleMediaDownloadJob,
    fetch_playlist_info,
)
from tools import fetch_comments, fetch_subtitles, inspect_media

BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
BASE_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
INDEX_PATH = BUNDLE_DIR / "index.html"
EDITION_PATH = BUNDLE_DIR / "edition.json"

if getattr(sys, "frozen", False):
    os.environ["PATH"] = f"{BUNDLE_DIR}{os.pathsep}{os.environ.get('PATH', '')}"


PUBLIC_MODE = os.environ.get("PUBLIC_MODE", "").strip().lower() in ("1", "true", "yes")
SITE_URL = os.environ.get("SITE_URL", "").strip().rstrip("/")

FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16" shape-rendering="crispEdges">'
    '<rect width="16" height="16" fill="#29b6f6"/>'
    '<rect y="9" width="16" height="3" fill="#179fb0"/>'
    '<rect y="12" width="16" height="4" fill="#ffd9a0"/>'
    '<rect x="3" y="2" width="10" height="10" fill="#fbbf24"/>'
    '<rect x="6" y="4" width="1" height="6" fill="#083344"/>'
    '<rect x="7" y="5" width="2" height="4" fill="#083344"/>'
    '<rect x="9" y="6" width="2" height="2" fill="#083344"/>'
    "</svg>"
).encode("utf-8")


def _load_edition_config() -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "edition": "pro" if PUBLIC_MODE else "free",
        "show_donate_banner": False if PUBLIC_MODE else True,
        "donate_message": "donate 1 doller for me to buy a good laptop in this godforsaken economy\U0001f622",
        "donate_url": "",
        "pro_url": "",
    }
    if EDITION_PATH.is_file():
        try:
            loaded = json.loads(EDITION_PATH.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                cfg.update(loaded)
        except (OSError, json.JSONDecodeError):
            pass
    env_edition = (os.environ.get("YTOOL_EDITION") or "").strip().lower()
    if env_edition in ("free", "pro"):
        cfg["edition"] = env_edition
        cfg["show_donate_banner"] = env_edition == "free"
    if PUBLIC_MODE and env_edition != "free":
        cfg["edition"] = "pro"
        cfg["show_donate_banner"] = False
    return cfg


EDITION_CONFIG = _load_edition_config()

JOBS_LOCK = threading.Lock()
JOBS: dict[str, PlaylistDownloadJob | SingleMediaDownloadJob] = {}
INSPECT_CACHE_LOCK = threading.Lock()
INSPECT_CACHE: dict[tuple[str, str], dict[str, Any]] = {}

ALLOWED_IMAGE_SUFFIXES = (
    "i.ytimg.com",
    "img.youtube.com",
    "yt3.ggpht.com",
    ".cdninstagram.com",
    ".fbcdn.net",
    ".tiktokcdn.com",
    ".tiktokcdn-us.com",
    ".tiktokcdn-eu.com",
    ".muscdn.com",
)


def _get_job(job_id: str) -> PlaylistDownloadJob | SingleMediaDownloadJob | None:
    with JOBS_LOCK:
        return JOBS.get(job_id)


def _is_allowed_image_host(hostname: str) -> bool:
    host = (hostname or "").lower().strip(".")
    if not host:
        return False
    for suffix in ALLOWED_IMAGE_SUFFIXES:
        if suffix.startswith("."):
            if host.endswith(suffix) or host == suffix.lstrip("."):
                return True
        elif host == suffix:
            return True
    return False


class AppHandler(BaseHTTPRequestHandler):
    """HTTP + SSE request handler for EditKit Studio."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def _send_bytes(self, status: int, content_type: str, data: bytes, extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, status: int, data: dict[str, Any]) -> None:
        body = json.dumps(data).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/" or path == "/index.html":
            if not INDEX_PATH.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "index.html not found")
                return
            self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", INDEX_PATH.read_bytes())
            return

        if path == "/health":
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "app": "ytool",
                    "tier": EDITION_CONFIG.get("edition", "pro"),
                    "public_mode": PUBLIC_MODE,
                },
            )
            return

        if path == "/favicon.svg":
            self._send_bytes(HTTPStatus.OK, "image/svg+xml; charset=utf-8", FAVICON_SVG)
            return

        if path == "/manifest.webmanifest":
            manifest = {
                "name": "ytool Pro — Creator & Video Editor Toolkit",
                "short_name": "ytool Pro",
                "start_url": "/",
                "display": "standalone",
                "background_color": "#29b6f6",
                "theme_color": "#29b6f6",
                "icons": [{"src": "/favicon.svg", "sizes": "any", "type": "image/svg+xml"}],
            }
            self._send_bytes(
                HTTPStatus.OK,
                "application/manifest+json; charset=utf-8",
                json.dumps(manifest).encode("utf-8"),
            )
            return

        if path == "/robots.txt":
            base_url = SITE_URL
            if not base_url:
                host = self.headers.get("Host") or "127.0.0.1:8765"
                scheme = self.headers.get("X-Forwarded-Proto") or "http"
                base_url = f"{scheme}://{host}"
            robots = f"User-agent: *\nAllow: /\nSitemap: {base_url}/sitemap.xml\n".encode("utf-8")
            self._send_bytes(HTTPStatus.OK, "text/plain; charset=utf-8", robots)
            return

        if path == "/sitemap.xml":
            base_url = SITE_URL
            if not base_url:
                host = self.headers.get("Host") or "127.0.0.1:8765"
                scheme = self.headers.get("X-Forwarded-Proto") or "http"
                base_url = f"{scheme}://{host}"
            sitemap = (
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
                f"  <url><loc>{base_url}/</loc><changefreq>weekly</changefreq><priority>1.0</priority></url>\n"
                "</urlset>\n"
            ).encode("utf-8")
            self._send_bytes(HTTPStatus.OK, "application/xml; charset=utf-8", sitemap)
            return

        if path == "/api/config":
            self._send_json(
                HTTPStatus.OK,
                {
                    "default_output_dir": str(DEFAULT_OUTPUT_DIR),
                    "default_bitrate": "128",
                    "public_mode": PUBLIC_MODE,
                    "tier": EDITION_CONFIG.get("edition", "pro"),
                    "ads_enabled": False,
                    "edition": EDITION_CONFIG.get("edition", "pro"),
                    "show_donate_banner": bool(EDITION_CONFIG.get("show_donate_banner", False)),
                    "donate_message": str(EDITION_CONFIG.get("donate_message", "")),
                    "donate_url": str(EDITION_CONFIG.get("donate_url", "")),
                    "pro_url": str(EDITION_CONFIG.get("pro_url", "")),
                },
            )
            return

        if path.startswith("/api/status/"):
            job_id = path[len("/api/status/") :].strip("/")
            job = _get_job(job_id)
            if not job:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Job not found"})
                return
            self._send_json(HTTPStatus.OK, job.snapshot())
            return

        if path.startswith("/api/events/"):
            job_id = path[len("/api/events/") :].strip("/")
            job = _get_job(job_id)
            if not job:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Job not found"})
                return
            self._handle_sse(job)
            return

        if path.startswith("/api/file/"):
            self._handle_file_download(path)
            return

        if path.startswith("/api/download-zip/"):
            self._handle_zip_download(path)
            return

        if path == "/api/thumbnail-proxy":
            self._handle_thumbnail_proxy(parsed.query)
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def _handle_file_download(self, path: str) -> None:
        rest = path[len("/api/file/") :].lstrip("/")
        if "/" not in rest:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid file path"})
            return
        job_id, raw_name = rest.split("/", 1)
        filename = unquote(raw_name)
        if not filename or Path(filename).name != filename or filename in (".", ".."):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid filename"})
            return

        job = _get_job(job_id)
        if not job or not job.target_dir:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Job or folder not found"})
            return

        base_dir = Path(job.target_dir).resolve()
        file_path = (base_dir / filename).resolve()
        if file_path.parent != base_dir or not file_path.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "File not found"})
            return

        mime_type, _ = mimetypes.guess_type(str(file_path))
        if not mime_type:
            mime_type = "application/octet-stream"

        size = file_path.stat().st_size
        ascii_fallback = filename.encode("ascii", "ignore").decode("ascii") or "download"
        utf8_name = quote(filename)
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mime_type)
        self.send_header("Content-Length", str(size))
        self.send_header(
            "Content-Disposition",
            f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{utf8_name}',
        )
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

        try:
            with file_path.open("rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def _handle_zip_download(self, path: str) -> None:
        job_id = path[len("/api/download-zip/") :].strip("/")
        job = _get_job(job_id)
        if not job or not job.target_dir:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Job or folder not found"})
            return

        base_dir = Path(job.target_dir).resolve()
        snap = job.snapshot()
        files = snap.get("output_files") or []
        if not files:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "No output files ready for zip"})
            return

        buf = io.BytesIO()
        added = 0
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
            for fn in files:
                if not fn or Path(fn).name != fn or fn in (".", ".."):
                    continue
                fp = (base_dir / fn).resolve()
                if fp.parent == base_dir and fp.is_file():
                    zf.write(fp, arcname=fn)
                    added += 1

        if added == 0:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "No valid output files found"})
            return

        zip_bytes = buf.getvalue()
        self._send_bytes(
            HTTPStatus.OK,
            "application/zip",
            zip_bytes,
            {"Content-Disposition": 'attachment; filename="ytool-playlist.zip"'},
        )

    def _handle_thumbnail_proxy(self, query_str: str) -> None:
        params = parse_qs(query_str)
        target_url = (params.get("url") or [""])[0].strip()
        parsed = urlparse(target_url)
        if parsed.scheme != "https" or not _is_allowed_image_host(parsed.hostname or ""):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Unsupported or disallowed image host"})
            return

        try:
            req = urllib.request.Request(target_url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = resp.read()
                ctype = resp.headers.get("Content-Type") or "image/jpeg"
            ext = "webp" if "webp" in ctype else ("png" if "png" in ctype else "jpg")
            self._send_bytes(
                HTTPStatus.OK,
                ctype,
                data,
                {"Content-Disposition": f'attachment; filename="thumbnail.{ext}"'},
            )
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_GATEWAY, {"error": str(exc)})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path

        try:
            body = self._read_json_body()
        except Exception:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON body"})
            return

        if path == "/api/inspect":
            url = (body.get("url") or "").strip()
            output_dir = (body.get("output_dir") or str(DEFAULT_OUTPUT_DIR)).strip()
            if not url:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Please provide a YouTube URL."})
                return
            try:
                info = fetch_playlist_info(url, output_dir)
                with INSPECT_CACHE_LOCK:
                    INSPECT_CACHE[(url, str(Path(output_dir).expanduser().resolve()))] = info
                self._send_json(HTTPStatus.OK, info)
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/api/start":
            url = (body.get("url") or "").strip()
            bitrate = str(body.get("bitrate") or "128")
            output_dir = (body.get("output_dir") or str(DEFAULT_OUTPUT_DIR)).strip()
            selected_indices = body.get("selected_indices")
            embed_thumbnail = bool(body.get("embed_thumbnail", False))

            if not url:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Please provide a YouTube URL."})
                return

            resolved_out = str(Path(output_dir).expanduser().resolve())
            with INSPECT_CACHE_LOCK:
                cached_info = INSPECT_CACHE.get((url, resolved_out))

            job = PlaylistDownloadJob(
                url=url,
                bitrate=bitrate,
                output_dir=resolved_out,
                selected_indices=selected_indices,
                embed_thumbnail=embed_thumbnail,
                playlist_info=cached_info,
            )
            with JOBS_LOCK:
                JOBS[job.job_id] = job

            threading.Thread(target=job.run, daemon=True).start()
            self._send_json(HTTPStatus.OK, {"job_id": job.job_id})
            return

        if path == "/api/download-single":
            url = (body.get("url") or "").strip()
            if not url:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Please provide a YouTube, Instagram, or TikTok URL."})
                return

            output_dir = (body.get("output_dir") or str(DEFAULT_OUTPUT_DIR)).strip()
            job = SingleMediaDownloadJob(
                url=url,
                mode=str(body.get("mode") or "audio"),
                audio_format=str(body.get("audio_format") or "mp3"),
                bitrate=str(body.get("bitrate") or "128"),
                video_quality=str(body.get("video_quality") or "1080"),
                start_time=body.get("start_time"),
                end_time=body.get("end_time"),
                output_dir=output_dir,
                embed_thumbnail=bool(body.get("embed_thumbnail", False)),
            )
            with JOBS_LOCK:
                JOBS[job.job_id] = job

            threading.Thread(target=job.run, daemon=True).start()
            self._send_json(HTTPStatus.OK, {"job_id": job.job_id})
            return

        if path == "/api/viewer":
            url = (body.get("url") or "").strip()
            if not url:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Please provide a media URL."})
                return
            try:
                self._send_json(HTTPStatus.OK, inspect_media(url))
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/api/comments":
            url = (body.get("url") or "").strip()
            if not url:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Please provide a video URL."})
                return
            try:
                data = fetch_comments(
                    url,
                    max_comments=body.get("max_comments", 200),
                    sort=body.get("sort", "top"),
                )
                self._send_json(HTTPStatus.OK, data)
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/api/subtitles":
            url = (body.get("url") or "").strip()
            if not url:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Please provide a video URL."})
                return
            try:
                data = fetch_subtitles(url, lang=str(body.get("lang") or "en"))
                self._send_json(HTTPStatus.OK, data)
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path.startswith("/api/cancel/"):
            job_id = path[len("/api/cancel/") :].strip("/")
            job = _get_job(job_id)
            if not job:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Job not found"})
                return
            job.cancel()
            self._send_json(HTTPStatus.OK, {"status": "cancelling"})
            return

        if path == "/api/open-folder":
            if PUBLIC_MODE:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Open Folder is only available in local mode."})
                return
            raw_path = (body.get("path") or str(DEFAULT_OUTPUT_DIR)).strip()
            folder = Path(raw_path).expanduser().resolve()
            try:
                folder.mkdir(parents=True, exist_ok=True)
                if sys.platform.startswith("win"):
                    os.startfile(str(folder))
                self._send_json(HTTPStatus.OK, {"opened": str(folder)})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown endpoint"})

    def _handle_sse(self, job: PlaylistDownloadJob | SingleMediaDownloadJob) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        q = job.subscribe()
        try:
            init_payload = json.dumps({"type": "snapshot", "snapshot": job.snapshot()})
            self.wfile.write(f"data: {init_payload}\n\n".encode("utf-8"))
            self.wfile.flush()

            snap = job.snapshot()
            if snap["status"] in ("done", "cancelled", "error"):
                return

            while True:
                try:
                    event = q.get(timeout=15.0)
                    payload = json.dumps(event)
                    self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    if event.get("type") in ("job_done", "job_cancelled", "job_error"):
                        break
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            job.unsubscribe(q)


def _start_public_cleanup_worker() -> None:
    """In PUBLIC_MODE, remove downloaded media files older than 60 minutes every 15 minutes."""
    if not PUBLIC_MODE:
        return

    def cleanup_loop() -> None:
        while True:
            time.sleep(900)
            cutoff = time.time() - 3600
            try:
                if not DEFAULT_OUTPUT_DIR.exists():
                    continue
                for p in DEFAULT_OUTPUT_DIR.rglob("*"):
                    if p.is_file():
                        try:
                            if p.stat().st_mtime < cutoff:
                                p.unlink(missing_ok=True)
                        except OSError:
                            pass
            except Exception:
                pass

    threading.Thread(target=cleanup_loop, daemon=True).start()


def run_server(host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True) -> None:
    """Start the EditKit Studio HTTP server."""
    _start_public_cleanup_worker()
    try:
        server = ThreadingHTTPServer((host, port), AppHandler)
    except OSError:
        server = ThreadingHTTPServer((host, 0), AppHandler)
    actual_port = server.server_address[1]
    url = f"http://{host}:{actual_port}"
    print("=" * 56)
    print(f"  ytool running at {url}")
    print(f"  Downloads folder: {DEFAULT_OUTPUT_DIR}")
    print("  Keep this window open while using ytool.")
    print("  Close this window (or press Ctrl+C) to stop.")
    print("=" * 56)

    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server...")
    finally:
        server.server_close()


def main(argv: list[str] | None = None) -> int:
    default_port = int(os.environ.get("PORT", "8765"))
    parser = argparse.ArgumentParser(description="Run EditKit Studio local/public web UI.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=default_port, help=f"Port to listen on (default: {default_port})")
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open the web browser")
    args = parser.parse_args(argv)

    run_server(host=args.host, port=args.port, open_browser=not args.no_browser)
    return 0


if __name__ == "__main__":
    sys.exit(main())
