# ✂ Clip Machine

Find moments in streams and long videos, cut them into vertical clips with captions, review them, and publish to your
pages in a few clicks. Strategy, niche choice and the roadmap are in [SCOPE.md](SCOPE.md).

## Quick start

Requires Python 3.11+ and ffmpeg with libass (`apt install ffmpeg` / `brew install ffmpeg`).

```bash
python3 -m venv .venv && . .venv/bin/activate
```

```bash
pip install -r requirements.txt
```

```bash
cp .env.example .env    # then fill in the keys you have
```

```bash
python -m clipmachine serve    # http://127.0.0.1:8000
```

The Claude credential is the only required setting: `ant auth login` once on the machine, or set `ANTHROPIC_API_KEY` in `.env`.
Without the optional keys, discovery falls back to YouTube RSS. Pasting URLs, analysis, rendering and export packages all work.

| Setting | What it unlocks | Where to get it |
|---|---|---|
| `YOUTUBE_API_KEY` | live status, viewer counts, "Find live now" | Google Cloud → enable YouTube Data API v3 → API key |
| `TWITCH_CLIENT_ID/SECRET` | Twitch live-now, VODs, crowd-made clips | dev.twitch.tv → Register your application |
| `client_secret.json` | one-click YouTube uploads | Google Cloud → OAuth client (Web), redirect `{CM_BASE_URL}/oauth/google/callback` |
| `pip install faster-whisper` | transcripts for videos with no captions (Twitch/Kick VODs) | uses a local model; a GPU is recommended |

## Using it

1. **Niches → New niche** from a preset (e.g. *Streamers – IRL & Just Chatting*), then tune its playbook.
2. **Watchlist**: add the creators you are allowed to clip. Set rights to `campaign` / `permission` / `own`, plus the campaign
   CPM and rules (the rules are passed to the AI). For streamers, set the facecam rectangle to use the `stack` layout.
3. **Our accounts**: create each page by hand on TikTok / Instagram / YouTube, then add it here with its angle.
   YouTube accounts can use `youtube_api` → **Connect YouTube**.
4. **Discover now** (or wait for the 30-minute timer), or paste a URL. Hit **Analyze** on a source.
5. On the source page: **Preview** each suggestion at its timestamp, edit the hook, then **Approve & render** (or **Approve top 3**).
6. **Publish queue**: tick the pages, then **Publish**. YouTube uploads directly. TikTok/IG get an export package on **Posts**
   (download the video + caption, post it, paste the live URL back for campaign submission).

## CLI

```bash
python -m clipmachine serve --port 8000          # dashboard + worker
python -m clipmachine serve --no-worker          # run the worker in another process:
python -m clipmachine worker
python -m clipmachine discover [--niche 1]       # one discovery pass, prints a report
python -m clipmachine analyze 12                 # analyze source 12 now
python -m clipmachine render 34                  # render clip 34 now
```

## Layout

```
clipmachine/
  config.py        settings from env/.env
  db.py            data model (Niche, Creator, Account, Source, Clip, Post, Job)
  discovery/       YouTube (RSS + Data API) and Twitch (Helix) watchers
  ingest.py        yt-dlp: metadata, heatmap, captions, audio, section downloads
  transcript.py    caption parsing, Whisper fallback, timestamp helpers
  signals.py       most-replayed peaks, loudness spikes
  highlights.py    Claude clip picker (structured output, windows, snapping, dedupe)
  render.py        ffmpeg 9:16 layouts + word-by-word ASS captions
  publish/         manual export, YouTube API (add aggregators here)
  pipeline.py      analyze → render → publish steps
  worker.py        SQLite job queue, retries, discovery timer
  web/             FastAPI dashboard
tests/             pytest (unit + end-to-end render/export)
```

## Tests

```bash
pip install -r requirements-dev.txt && pytest -q
```
