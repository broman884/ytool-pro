# EditKit Studio — Creator & Video Editor Toolkit

An all-in-one local and web-deployable toolkit built for video editors who source music, B-roll, comments, thumbnails, and transcripts from **YouTube, Instagram, and TikTok**.

## Tools Included
1. **Multi-Platform Downloader (YouTube, Instagram, TikTok)**
   - Audio: **MP3 (128k default, 192k, 256k, 320k)** or **WAV (uncompressed)**.
   - Video: **MP4 (Best, 1080p, 720p, 480p, 360p)** or **Muted B-Roll MP4** (strips audio automatically for editing timelines).
   - **Clip Trimmer**: Download only a slice (`Start` / `End`, e.g., `0:15` to `0:45`).
   - Direct browser download links (**Save to Device**) when hosted online.
2. **Batch Playlist to 128k MP3**
   - Built for large playlists (like NCS music). Fast flat inspection, track search/filter, selective checkboxes, and automatic resume via `download_archive.txt`.
3. **Media Viewer & HD Thumbnail Grabber**
   - Inspect YouTube/Instagram/TikTok links: embedded preview, view/like/comment stats, available resolutions, tags, full description, and 1-click HD thumbnail downloads.
4. **Comment Search & Explorer**
   - Fetch up to 500 comments (Top or Newest), search by keyword or `@author`, filter **Timestamps Only**, copy quotes, and export `.txt` or `.json`.
5. **Transcript & SRT Subtitle Extractor**
   - Load YouTube manual or auto-generated captions, search spoken words with timestamps, and download `.SRT` (ready for Premiere Pro, DaVinci Resolve, CapCut) or `.TXT`.

## Run Locally (Windows)
Double-click `start.bat` or run:

```powershell
cd yt-playlist-mp3
python server.py
```

Open `http://127.0.0.1:8765`.

## CLI Usage (Playlist to 128k MP3)

```powershell
cd yt-playlist-mp3
python downloader.py "https://www.youtube.com/playlist?list=YOUR_PLAYLIST_ID"
```

## Deploy Publicly (Docker / Cloud Platforms)
The repository includes a `Dockerfile`, `requirements.txt`, `/robots.txt`, `/sitemap.xml`, and `PORT` environment variable support (for Render, Railway, Fly.io, or a VPS):

```bash
docker build -t editkit-studio .
docker run -p 8765:8765 editkit-studio
```
