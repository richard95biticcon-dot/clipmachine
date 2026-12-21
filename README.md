# ✂ Clip Machine

Find moments in streams and long videos, cut them into vertical clips with captions, review them, and publish to your
pages in a few clicks. Strategy, niche choice and the roadmap are in [SCOPE.md](SCOPE.md).

## Quick start on Windows (easiest)

1. In PowerShell: `winget install Python.Python.3.13`, `winget install Gyan.FFmpeg`, `winget install Git.Git`, then close and reopen PowerShell.
2. `git clone -b claude/live-clipping https://github.com/richard95biticcon-dot/clipmachine.git` and open the `clipmachine` folder.
3. Double-click **setup.bat**: it installs everything and opens `.env` in Notepad; paste your Claude key after `ANTHROPIC_API_KEY=` and save
   (later, every key and option can be changed in the app under **⚙ Settings**).
4. Double-click **start.bat**: the dashboard opens at http://127.0.0.1:8000. Stop it with Ctrl+C in that window.
5. Later, **update.bat** pulls the newest version.

## Quick start (any OS)

You need **Python 3.11+**, **git** and **ffmpeg**:
- Windows: install Python from python.org (tick "Add to PATH"), then `winget install Gyan.FFmpeg` and `winget install Git.Git`
- Mac: `brew install python ffmpeg git`
- Linux: `sudo apt install python3-venv ffmpeg git`

```bash
git clone https://github.com/richard95biticcon-dot/clipmachine.git && cd clipmachine
```

```bash
python3 -m venv .venv && . .venv/bin/activate
```
(Windows PowerShell: `python -m venv .venv` then `.venv\Scripts\Activate.ps1`)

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
| `pip install faster-whisper` | transcripts for videos with no captions (Twitch/Kick VODs, **live clips**) | uses a local model; a GPU is recommended for long VODs |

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

## Carousels (screenshots + clips, for Instagram)

1. Videos with a list or a story get a **📚 carousel-friendly** badge in suggestions and the source feed (free check: list-style
   titles like "7 money rules", chapters, long interviews).
2. On a video page click **📚 Make carousel** (one AI call over the transcript, about $0.15 per hour of video).
   The AI plans: a cover (hook headline on a strong frame), 4–8 slides mixing **screenshot + quote** (the speaker's exact words)
   and **captioned clips** (3–60 s), and a closing follow/save slide, plus the post caption. It also scores how well the video fits.
3. Preview the slides side by side (4:5, 1080×1350, as Instagram crops every slide to the first one's shape). Edit any
   headline, quote, timestamp or slide type, reorder with ◀ ▶, add or delete slides, set your @handle and accent color.
   Re-rendering is free (it runs on your computer).
4. **⬇ Export for Instagram** gives a ZIP: `01_cover.jpg`, `02_quote.jpg`, `03_clip.mp4`, … and `caption.txt`. In Instagram:
   + → Post → multi-select → pick the files in number order → add music (optional) → paste the caption.

## Connecting your pages (Connections)

- **YouTube**: Connect a YouTube channel → Google sign-in → Shorts upload directly
  (needs `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET`; uploads stay private until Google's API audit passes).
- **Instagram + Facebook**: Connect with Facebook → one login finds every Page you manage and the Instagram
  professional account linked to each → tick the ones to add. Reels, carousels and Facebook Reels then post directly.
  One-time setup: create an app at developers.facebook.com/apps (Instagram API with Facebook Login), add the redirect URI
  `{CM_BASE_URL}/oauth/meta/callback`, put `META_APP_ID` / `META_APP_SECRET` in `.env`. Development mode is enough for
  your own Pages.
- **TikTok**: Connect TikTok → TikTok sign-in → clips upload by themselves. One-time setup: create a **Desktop** app at
  developers.tiktok.com with **Login Kit** + **Content Posting API** + **Display API** (scopes `user.info.basic`,
  `video.upload`, and optionally `user.info.profile` + `video.list` for your @handle and view counts), redirect URI
  `{CM_BASE_URL}/oauth/tiktok/callback`, submit it for review, then put `TIKTOK_CLIENT_KEY` / `TIKTOK_CLIENT_SECRET`
  in Settings. To try it before approval, use the app's **Sandbox** keys with your account added as a target user.
  Two modes (`CM_TIKTOK_MODE`):
  - `inbox` (default, works right away): each clip lands in the TikTok app as a draft. TikTok notifies you; tap it,
    paste the caption (sent to your phone too, and a Copy button on the Posts page) and Post. Public, one tap per clip.
    TikTok allows 5 waiting drafts per account per day. Once you post, the next view refresh links the post and
    tracks its views.
  - `direct`: posts straight to the profile, no tap. TikTok keeps these **private until your app passes TikTok's
    audit** (add `video.publish` + Direct Post to the app); after it passes, set `CM_TIKTOK_PRIVACY=PUBLIC_TO_EVERYONE`.
- **Anything else**: added as "download & post": the app prepares the video and caption, you post it.

Every page has a niche, a posts-per-day limit, an on/off switch and a **Test** button (checks the login and posting
permission with the platform, posts nothing).

**Run hands-free (Windows)**: ⚙ Settings → **Start with Windows** → Turn on. Clip Machine then starts minimized when
you log in, and keeps the PC from sleeping while it runs (`CM_KEEP_AWAKE=0` to allow sleep), so autopilot and
scheduled posts keep going.

## Who can we clip? (rights)

Every creator (or single video) has a rights label. Only these can be posted: **campaign** (they pay clippers, e.g.
Content Rewards / Whop), **permission** (they said yes), **own**, **public domain**, **Creative Commons** (free with
credit). **unverified** = not confirmed yet, can't be posted; **blocked** = never clipped. Found automatically (free):

- **Creative Commons videos**: YouTube says when an uploader licensed a video CC BY. Those videos are marked 🆓 and can
  be posted; the credit line (name + link + "CC BY") is added for you. **🆓 Free-to-clip videos** on the niche page
  searches only such videos.
- **What creators say**: **🔎 Who allows clipping?** (also weekly during discovery) reads each creator's channel
  description and recent video descriptions (YouTube) or bio (Twitch) for "feel free to clip", clipping-program and
  Content Rewards / Whop links (🟢) or "no reuploads" (🔴), and shows the exact quote. One click confirms
  (✓ permission / ✓ campaign / Block). It never grants rights by itself: a misread sentence could get your page struck.

**📋 Campaign rules**: paste a campaign's rules into the creator (niche page). The app reads what it can check:
length ("15-60s", "under 1 minute"), tags ("tag @kai", "#kaiclips") and platforms ("TikTok only"). The AI picks
clips within the length, required tags are added to every caption, autopilot skips pages the campaign doesn't pay
for, and a post that would break a rule is stopped with the reason (so you never post for nothing).

**Staggered copies**: the same clip goes out on different pages at least `CM_STAGGER_HOURS` (default 2) apart, so
platforms don't see a burst of identical uploads.

**🛡 Takedown guard**: every view refresh (3-hourly) also checks that your posts are still up. A YouTube video that
disappears (twice in a row), is rejected, or is blocked in some countries (a Content ID claim), or an Instagram post
that no longer exists, is flagged on the dashboard and sent to your phone. That creator is paused (no autopilot
analyses or posts) and their queued posts are held until you click **Resume** or **Block**.

## Publishing

- **🚀 Publish…** on a clip (Publish queue) or a carousel opens a dialog: tick the pages (any niche; pages that
  aren't connected are greyed out) and pick **Now / In 1 hour / Tonight 7 PM / Tomorrow 12 PM / each page's next
  free slot / a custom time**. Instagram clips can go out as a **trial reel** (shown to non-followers first).
- **⚡ Auto-schedule all ready clips** spreads every unposted clip across the pages you pick, using each page's free
  slots between 9 AM and 11 PM (`CM_POST_WINDOW`) within its daily limit.
- Meta limits: Instagram 100 API posts per 24 h (a carousel counts once), Facebook Reels 30 per 24 h and 3–90 s each.

## Autopilot (mass clipping)

Per niche: analyze new videos from creators marked campaign / permission / own (up to N a day, never past the daily
AI cap), auto-approve clips scoring at or above your threshold (max per video), render them, and optionally schedule
them to the niche's direct-posting pages through the day. Also: **Analyze all new** (with total price) on the niche
page and **Approve all ≥ score** on a video page. Two analyses/renders run in parallel (`CM_WORKERS=2`).

## Quality and speed features

- **Smart auto-crop** (layout `auto`, the default): finds the speaker's face in ~12 frames (OpenCV, free, on your
  computer) and centers the vertical crop on them; two people far apart or no face → blurred-background layout.
- **Tighten pauses** (jump cuts): cuts dead air between sentences, captions follow. Per niche (Niche playbook) or per clip.
- **Fast mode for long videos**: a 3–8 h stream without captions only gets its hottest ~40 minutes transcribed
  (loud moments, YouTube most-replayed, Twitch viewer clips) instead of all of it.
- **⚙ Settings page**: every key and option from `.env`, edited in the app (restart to apply).
- **📈 Results**: views refresh every 3 hours (YouTube, Instagram), estimated campaign earnings per post and per month.
- **💾 Cleanup**: old downloads, audio and renders of posted clips are deleted after `CM_KEEP_DAYS` days.
- **⚠ Repeat detection**: a suggestion whose words match a clip you already made in the niche (re-uploads, the
  same story told twice) is marked "possible repeat"; autopilot skips it.
- **✨ New hooks** (~$0.01–0.04 per clip): AI writes 3 fresh hooks with different angles; they become the clip's A/B
  hooks. A/B results remember the exact hook each post used, so editing hooks later doesn't scramble them.
- **Keyboard review** on a video page: `J`/`K` next/previous clip, `P` preview, `A` approve, `X` reject, `E` edit,
  `H` new hooks.
- **🧠 What's working** (dashboard + each niche, free): once 8 clips have view numbers, compares median views by AI
  score, posting time, clip length, caption style, platform and jump cuts, and suggests an auto-approve score
  (one click to use it).
- **⬇ CSV export** (Posts and Campaigns pages): every post with link, views, est. earnings, submitted and paid, for
  Excel / Google Sheets.
- **🌐 Pages in other languages**: on Connections set a page's language (Spanish, Portuguese, French, German...).
  Clips posted there get translated captions, hook, title and caption (the voice stays original). Claude translates
  each clip once per language (~$0.01–0.05), cached; the Publish queue shows the versions and can make them ahead.
- **📱 Use it from your phone** (same Wi-Fi): Settings → "Use from your phone": turn it on, set an app password,
  restart. The Settings page then shows the address to open on your phone (e.g. `http://192.168.1.20:8000`).
  Without a password the app only answers this computer. Windows may ask to allow Python through the firewall:
  allow it for **Private** networks only.

## Live clipping

Clip moments *while the stream is still live*, minutes after they happen.

1. Watchlist → creator → tick **🔴 live clipping** (only creators with `campaign` / `permission` / `own` rights).
2. Keep the app running. Every 2 minutes it checks who is live (Twitch, Kick, YouTube, no API keys needed)
   and records up to `CM_LIVE_MAX_STREAMS` streams (default 3) into a rolling 30-minute buffer.
3. Moments are caught automatically:
   - **Twitch chat spikes**: chat suddenly much faster than normal, hype words, people typing "clip it" (free, no key)
   - **loud moments**: audio far above the stream's normal level (all platforms)
   - **you**: the ✂ *Clip last 30s / 60s / 90s* buttons on the **🔴 Live** page
4. Each moment is cut from the buffer, trimmed to the best 10–60s by Claude (with faster-whisper installed, otherwise
   kept as a raw cut you trim on the review page), rendered at top priority, and lands in the publish queue
   marked **● LIVE**. Turn on **🔔 Enable alerts** on the Live page for a browser notification when a clip is ready.

Resources: about 0.5–1.5 GB of disk per hour of 720p stream (the buffer is pruned to 30 min; captured moments are kept
in `data/work/live`). A normal laptop or small VPS handles ~3 streams; transcription is faster with a GPU.

## CLI

```bash
python -m clipmachine serve --port 8000          # dashboard + worker + live watcher
python -m clipmachine serve --no-worker          # run the worker in another process:
python -m clipmachine worker
python -m clipmachine live                       # live watcher alone (with serve --no-live)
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
  live/            live watcher: rolling recorder, Twitch chat reader, spike/loudness detectors
  pipeline.py      analyze → render → publish steps
  worker.py        SQLite job queue, retries, discovery timer
  web/             FastAPI dashboard
tests/             pytest (unit + end-to-end render/export)
```

## Tests

```bash
pip install -r requirements-dev.txt && pytest -q
```
