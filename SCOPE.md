# Clip Machine: product & technical scope

_As of December 14, 2026._

## 1. Verdict

Yes, this is buildable, and the core is built (see §5, MVP). There are two changes to the original idea.
Without them the operation would get banned or never earn money.

1. **Accounts are created by a human and connected to the app. The app does not sign them up.**
   Every platform forbids automated signups, and automatically created accounts are exactly what their spam
   systems look for. Creating a page takes about 10 minutes by hand. After that the app manages everything: who each
   page clips, its daily posting cap, OAuth tokens, and the posting queue. Give each page **its own angle**
   (one streamer, or one sub-niche) rather than posting the same clip to several look-alike pages. Duplicates get suppressed,
   and pages with a distinct angle grow faster.
2. **Clip only what you have the rights to clip, and add something original.**
   - The money in clipping today comes from **paid clipping campaigns**: creators pay clippers per view through
     Content Rewards / Whop. Median rate is **about $1.00–$1.35 per 1,000 views**, the best open campaigns pay about $3/1k,
     and the platform takes a 10% fee.
     A campaign is also written permission to clip that creator.
   - **On Oct 1, 2026, YouTube changed Shorts recommendations to cut reach for re-uploaded content from other
     creators.** Commentary, analysis or storytelling on top of a clip is still treated as original. So every clip gets an
     AI-written *context line* and hook, and you review them before anything is posted.
   - The app enforces this: a clip can only be published if its creator is marked
     `campaign`, `permission`, `own` or `public_domain`.

## 2. Niche recommendation

**Launch niche: Live streamers (IRL / Just Chatting on Kick, Twitch and YouTube Live) who run paid clipping campaigns.
Post to TikTok and Instagram Reels first, and YouTube Shorts second.**

Why this one:
- **Most raw material.** Streamers produce 4–8 hours of new content per day, so the feed never runs dry.
- **The creators pay you** (campaign CPM) and grant permission, so the money and the rights come from the same place.
- **Our automation advantages are biggest here.** These are Twitch's crowd-made clips, YouTube's "most replayed" curve, loudness spikes,
  and going live → VOD → clip automatically. Most clippers do this by hand.
- Clipping guides for 2026 consistently rank live streamers (IRL / Just Chatting) as the top clipping niche.

**Second niche (add once the pipeline is proven): Money & business podcasts.** These have less competition, more evergreen
clips, an audience that pays better for brand deals, and platform captions that make transcripts free.

**Avoid:** sports league highlights and music-heavy content (heavy Content ID), and any creator without a campaign or permission.

How to choose *within* the niche each week: open the Content Rewards campaign board and rank campaigns by
`CPM × budget remaining`. Prefer campaigns with no application step. Put the top 3–5 creators on the watchlist with their
CPM and rules, and the feed and clip picker do the rest.

Rough economics: 1M views a month on a $1.35/1k campaign is about **$1,215 a month after the fee**, per campaign. Each
campaign is a shrinking budget, so keep 3–5 running at once.

## 3. Platform API realities (what "publish in one click" means per platform)

| Platform | Direct API publishing | Catch | MVP path |
|---|---|---|---|
| YouTube Shorts | Data API `videos.insert` (built) | Unverified Google projects upload **private-only** until Google's API audit passes. Default quota is 10k units/day, and each upload costs ~1,600 units | Connect via OAuth, submit the audit early |
| TikTok | Content Posting API (Direct Post) | **Unaudited apps can only post privately**, to ≤5 users/24h. About 15 posts/day per account. The audit rejects apps missing the required consent/preview UI | Export package → post from phone; later an audited aggregator or our own audit |
| Instagram Reels | Graph API content publishing | Needs a Business/Creator account linked to a Facebook Page, plus Meta app review. Limit is 50–100 API posts/24h (sources differ; check the live doc) | Export package; later the Graph API or an aggregator |

**Fastest route to true one-click on all three:** plug in an aggregator that has already passed TikTok's and Meta's audits
(Upload-Post, Ayrshare, bundle.social, or a self-hosted Postiz). The `Publisher` interface already supports this as a
roughly 50-line adapter once you pick one.

## 4. Architecture

```
            ┌──────────── Discovery (every 30 min) ─────────────┐
 Watchlist ─┤ YouTube RSS (free) + videos.list (live/viewers)   │
 (creators, │ Twitch Helix: live now, recent VODs, top clips    │──► Source feed (live / VOD / upload)
  rights,   │ YouTube keyword live search (on demand)           │
  CPM)      └───────────────────────────────────────────────────┘
                                   │ Analyze (worker)
                                   ▼
  metadata + "most replayed" heatmap (yt-dlp)
  transcript: platform captions (free) ─or─ audio-only download → Whisper
  signals: heatmap peaks, loudness spikes, Twitch crowd clips
  Claude: picks self-contained clips → start/end, hook, title, context line, caption, tags, score
                                   │
                                   ▼
  HUMAN REVIEW (dashboard): preview at timestamp, trim, edit hook → Approve (1 click)
                                   │ Render (worker)
                                   ▼
  download ONLY that section → ffmpeg 9:16 (blur / crop / facecam-stack) + word-by-word
  captions + hook banner + loudness normalisation (-14 LUFS)
                                   │ Publish (worker, daily caps, scheduling)
                                   ▼
  YouTube API upload │ export package (TikTok/IG) │ [aggregator adapter] → Post log (URL, views)
```

Stack: Python 3.11+, FastAPI + Jinja (server-rendered, no frontend build), SQLite (Postgres-ready through SQLModel),
an in-process job queue (no Redis), yt-dlp, ffmpeg/libass, Claude (`claude-opus-5-5`, structured JSON output,
server-side refusal fallback), optional faster-whisper.

## 5. Feature scope

### MVP: built in this repo
- [x] Niches with a **playbook** (what performs), keywords and hashtags, plus 3 presets (streamers, money podcasts, gaming)
- [x] Creator **watchlist** with rights status, campaign URL, CPM, campaign rules, default layout, facecam rectangle
- [x] Our **accounts** per niche: platform, angle, dedicated creator, publisher, daily cap, YouTube OAuth connect
- [x] **Auto-discovery** on a timer: YouTube uploads/streams (RSS + API), Twitch live-now / VODs / **crowd-made clips as ready candidates**
- [x] **"Find live now"** keyword search per niche (YouTube)
- [x] Paste any YouTube / Twitch / Kick URL (or a local file) → analyze
- [x] Live streams wait automatically and get analyzed once the VOD exists
- [x] **AI clip picker** (Claude): long streams split into parallel 45-minute windows, cuts snapped to words, overlap dedupe, boosts from audience signals
- [x] Review page: inline YouTube/Twitch preview at the exact timestamp, edit times/hook/title/caption/layout, Approve / Reject / **Approve top 3**
- [x] **Renderer**: 1080×1920, 3 layouts, word-by-word highlighted captions, hook banner, −14 LUFS audio, thumbnail
- [x] Downloads only the clip's section (no 8-hour downloads)
- [x] **Publish queue**: pick pages and publish now or schedule; daily caps per account; rights gate; credit line
- [x] Posts log: export packages to download, paste the live URL, track views (for campaign submissions)
- [x] Job queue with retries and crash recovery; jobs page; CLI
- [x] Tests: units, end-to-end render/export, rights gate, web pages

### Phase 2: next (in priority order)
1. ~~**Real-time live clipping**~~ **built**: rolling recorder, Twitch chat-spike + loudness detection, "Clip that" buttons, priority lane, browser alerts. Next for live: Kick chat (Pusher websocket) and YouTube live chat as extra spike sources, and viewer-made Twitch clips as live triggers.
2. **Aggregator publisher** (TikTok + IG one-click), or our own TikTok/Meta app audits.
3. **Kick discovery** via the Kick public API (Kick URLs already work for analysis).
4. **Performance loop**: pull views per post (YouTube Analytics, aggregator stats), then feed the best clips back into the niche playbook as examples for the picker.
5. **Campaign tracker**: budget remaining, submission status and payouts per campaign, and an "earnings per hour of review" view.
6. Face-tracking auto-crop and automatic facecam detection.
7. Deployment: Docker image, Postgres, a GPU worker for Whisper, user logins for a small team.

### Built since the MVP
- Live clipping (recording, chat/loudness detection, Clip-that buttons, priority lane, alerts)
- Niche channel finder (YouTube + Twitch), dollar prices on every action, spend tracker and daily cap
- Carousel builder: fit check, AI slide plan, screenshot/quote + clip slides at 4:5, editor with preview, ZIP export
- Account setup page with Claude in Chrome prompts; YouTube 429 handling (caption ranking, local transcription, Deno)

### Built: direct publishing + mass clipping
- Connections page: YouTube (Google OAuth), Instagram + Facebook (one Facebook login → Pages + linked IG accounts), manual pages
- Instagram Reels (incl. trial reels), Instagram carousels (videos via resumable upload, images hosted as unpublished
  Page photos with a video fallback), Facebook Reels: Graph API v27.0, files uploaded straight from this computer
- Publish dialog (pages across niches, time presets, next free slot), bulk auto-schedule, posting-slot scheduler
- Autopilot per niche (analyze → approve ≥ score → render → schedule), Analyze-all / Approve-all, parallel workers

### Next
1. TikTok direct posting: an already-audited posting service (Upload-Post / Ayrshare / Postiz) or TikTok's inbox flow.
2. Pull views per post (Instagram insights, YouTube Analytics) → feed the best clips back into the niche playbook.
3. TikTok photo-mode export of carousels; music suggestions.

### Phase 3
Hook A/B variants per account, best-time scheduling from analytics, a multi-language caption pass, and an AI B-roll/zoom-punch editing layer.

## 6. Daily operating loop (about 30–45 minutes a day per niche)
1. Morning: check the campaign board and update the watchlist (CPM, rules, paused campaigns).
2. The dashboard has already discovered the overnight VODs and crowd clips. Hit **Analyze** on the best sources (or let auto-analysis run).
3. Review: about 1 minute per source. **Approve top 3**, then tweak hooks.
4. Publish queue: check the pages and press Publish. Post the export packages from your phone.
5. Paste live URLs into Posts, then submit them to the campaigns.

## 7. Running costs (rough)
- Claude clip picking: a 3-hour stream is about 40k transcript tokens, roughly **$0.20–0.30 per stream** analyzed at Opus 5.5 rates.
- Whisper: free locally (a GPU is recommended for Twitch/Kick VODs with no captions).
- YouTube / Twitch APIs: free within quota. An aggregator, if used, costs about $20–100/month.
- Hosting: one small VPS is enough for the app; add a GPU box only if you transcribe many VODs.
