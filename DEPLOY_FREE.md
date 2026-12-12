# Hosting ytool Pro Free on the Internet (No Ads, No Bank Card Needed)

**ytool Pro** runs Python + `yt-dlp` + `ffmpeg`, so it needs a container/server host rather than static-only hosting (GitHub Pages / Netlify static cannot run `ffmpeg` or `yt-dlp`).

## About `.org` Domains
- A top-level **`.org` domain** (like `ytool.org`) is never free—every registrar charges ~$10–15/year and requires a bank card or payment method.
- **Free right now (no card required):**
  1. **Hugging Face Spaces (Docker)** gives you a free HTTPS URL (`https://huggingface.co/spaces/<username>/ytool-pro`) with 16 GB RAM, `ffmpeg` support, and **no credit card required**.
  2. **Render** (`render.yaml` included) gives you a free HTTPS URL (`https://ytool-pro.onrender.com`) on the Free tier.
  3. **Free `.eu.org` domain**: Once you have a live URL/DNS, you can request a free `yourname.eu.org` domain at `nic.eu.org` without a card (approval can take a few days to a couple of weeks).
  - When you get your bank account later, you can buy a custom `.org` domain and point its DNS to your hosted server, and flip on your ad-supported Free version.

---

## Option 1 — Hugging Face Spaces (Recommended Free Host, No Card)

1. Create a free account at <https://huggingface.co>.
2. Click **New Space** → name it `ytool-pro` → select **Docker** (Blank template) → **Public** → **Create Space**.
3. Upload these files from `yt-playlist-mp3/` into the Space (via **Files → Add file → Upload files** or `git push`):
   - `Dockerfile`
   - `requirements.txt`
   - `server.py`
   - `downloader.py`
   - `tools.py`
   - `index.html`
   - `README.md`
4. Add a `README.md` YAML frontmatter block at the top of the Space's `README.md` (Hugging Face Spaces requires `app_port: 7860` and `sdk: docker`):
   ```yaml
   ---
   title: ytool Pro
   emoji: 🏖️
   colorFrom: blue
   colorTo: yellow
   sdk: docker
   app_port: 7860
   ---
   ```
   (`Dockerfile` already defaults to `PORT=7860`, `PUBLIC_MODE=1`, and `YTOOL_EDITION=pro`.)
5. Optional: in Space **Settings → Variables**, set `SITE_URL` to your direct Space embed URL (e.g., `https://<username>-ytool-pro.hf.space`).

---

## Option 2 — Render (1-Click Blueprint via `render.yaml`)

1. Push the `yt-playlist-mp3/` folder to a GitHub repository.
2. Sign in to <https://render.com> → **New → Blueprint** → select your repo (it reads `render.yaml` automatically).
3. Once deployed, set `SITE_URL` in Render **Environment** to `https://your-service.onrender.com` so `/robots.txt` and `/sitemap.xml` emit your exact canonical URL.

---

## Submitting to Google Search (SEO)

**ytool Pro** already includes:
- `/robots.txt` & `/sitemap.xml`
- `/favicon.svg` & `/manifest.webmanifest`
- SEO `<title>`, `<meta name="description">`, Open Graph, Twitter Card, `WebApplication` + `FAQPage` JSON-LD structured data

To get indexed on Google:
1. Open **Google Search Console** (<https://search.google.com/search-console>).
2. Add your live URL (`https://...`) and verify ownership via HTML tag or DNS.
3. Under **Sitemaps**, submit `sitemap.xml`.
