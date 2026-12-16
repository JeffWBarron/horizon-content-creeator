# Horizon Content Engine

Turns Horizon Studio gameplay into short-form posts for TikTok, Instagram Reels, YouTube Shorts and X, sends
each one to a person for approval, schedules it, and learns from engagement which hours, hashtags and edits work.

Drop a recording into a folder. The engine finds the best moments, cuts vertical clips with burned-in captions,
a hook and an animated end card, writes platform-specific copy with Claude, picks free slots in your content
calendar and posts a review link to Discord or Slack. One tap on **Approve** schedules it in Postiz (or Mixpost).

```mermaid
flowchart LR
  A[Gameplay recording<br>data/inbox/game/] --> B[faster-whisper<br>transcript]
  B --> C[Highlight scoring<br>audio, cuts, speech, markers]
  C --> D[Claude copy<br>hook, captions, hashtags]
  D --> E[FFmpeg render<br>+ HyperFrames end card]
  E --> F[Planner<br>calendar + learned hours]
  F --> G{Review link<br>in chat}
  G -- approve --> H[Postiz / Mixpost]
  H --> I[TikTok · Reels · Shorts · X]
  I -. instaloader .-> J[Analytics]
  J -. best hours, hashtags .-> F
  K[Playwright<br>world pages] -. key art, visit counts .-> E
  N[n8n] -. schedules, chat, webhooks .-> A
```

## What each tool does here

| Tool | Role |
|---|---|
| [FFmpeg](https://github.com/FFmpeg/FFmpeg) | Probing, audio/scene analysis, reframing to 9:16 / 1:1 / 16:9, captions (libass), loudness normalisation, thumbnails |
| [faster-whisper](https://github.com/SYSTRAN/faster-whisper) | Word-level transcripts for captions, for "what was said" in highlight scoring, and as Scribe-format transcripts for video-use |
| [HyperFrames](https://github.com/heygen-com/hyperframes) | Animated end cards (HTML + GSAP rendered to video), cached per game, CTA and format; the FFmpeg end card is the fallback |
| [Playwright](https://github.com/microsoft/playwright) | Snapshots each world page daily (title, visit/favorite counts, og:image key art), page captures for shotcraft, the Mixpost login, screen recordings |
| [Postiz](https://github.com/gitroomhq/postiz-app) | Default publisher: public API upload + scheduled post per channel, with each network's required settings |
| [Mixpost](https://github.com/inovector/mixpost) | Alternative publisher (Lite: Facebook Pages, X, Mastodon), driven through its own UI endpoints |
| [instaloader](https://github.com/instaloader/instaloader) | Engagement for your Instagram account and peer accounts, the input for best hours, hashtags and the reav kit |
| [n8n](https://github.com/n8n-io/n8n) | The clock and the glue: inbox scans, approval messages, a footage-by-link webhook, daily data pulls, the weekly report |
| [video-use](https://github.com/browser-use/video-use) | Agent studio: transcript-driven cuts of longer films from your footage |
| [OpenMontage](https://github.com/OpenMontageInc/OpenMontage) | Agent studio: full productions (Cinematic trailers, Hybrid footage + graphics, Clip Factory...) |
| [video-shotcraft](https://github.com/Vincentwei1021/video-shotcraft) | Agent studio: Remotion launch films built from captured pages and screenshots |
| [reav](https://github.com/kunchenguid/reav) | Agent studio: measures what your best posts do (hook timing, cut rhythm, captions, loudness) and writes it into `config/style.yaml` |

Two lanes share one inbox. The **automated lane** cuts short clips on its own. The **agent studio** prepares a kit
(footage, transcripts, draft edit, brand, key art, and a ready-to-paste prompt) for Claude Code with one of the
skills above; the finished film goes into `data/inbox/<game>/hero/`, where the engine reformats it for every
platform without re-cutting and queues it for approval like any other post.

## Quick start (local)

Needs Python 3.11+, FFmpeg with libass, and optionally Node 22+ for HyperFrames.

```bash
pip install -e "engine[all,dev]"
```

```bash
playwright install chromium
```

```bash
hce doctor
```

`doctor` checks every tool, creates `data/inbox/<game>/` folders and says what is missing. Then edit
`config/games.yaml` (your 24 published worlds are there: add each world URL, and a tagline where one is
missing; `doctor` lists what is left)
and try it on synthetic footage:

```bash
scripts/make_demo_footage.sh data/inbox/cauldron-academy/demo.mp4
```

```bash
HCE_PUBLISHER=none hce scan-inbox --quiet 0
```

```bash
hce posts
```

Renders land in `data/output/<date>/<game>/`. With `publisher: none` nothing leaves your machine.

Claude writes the copy when credentials are present (`ant auth login`, or set `ANTHROPIC_API_KEY`); until then
the engine uses templates built from your hooks and taglines. Requests use `claude-opus-5-5` with server-side
refusal fallbacks enabled (`fallbacks: "default"`), so a declined request is retried on a fallback model instead
of failing; a refusal or any API error still falls back to templates, so posting never stalls.

## Full stack with Docker

```bash
cp .env.example .env
```

Fill in `HCE_API_TOKEN`, `CHAT_WEBHOOK_URL`, `ANTHROPIC_API_KEY`, and for Postiz `POSTIZ_JWT_SECRET`, then:

```bash
docker compose --profile postiz up -d --build
```

1. **Postiz** at http://localhost:4007: create your account, connect TikTok, Instagram, YouTube and X (each
   needs its app keys in `.env`, see docs.postiz.com/providers), then Settings → Public API → copy the key into
   `POSTIZ_API_KEY` and `docker compose up -d engine`. `docker compose exec engine hce channels` should list them.
2. **n8n** at http://localhost:5678: create the owner account, then import and switch on the workflows:

   ```bash
   docker compose exec n8n n8n import:workflow --separate --input=/workflows
   ```

   ```bash
   docker compose exec n8n n8n update:workflow --all --active=true
   ```

   ```bash
   docker compose restart n8n
   ```

3. Drop footage into `./data/inbox/<game_id>/`. Within 15 minutes clips are rendered; within 5 more a review
   message arrives in chat.

Reviewers open links on `HCE_PUBLIC_BASE_URL`, so set it to an address their phones can reach (a LAN IP,
or an HTTPS domain or tunnel in front of port 8787). Review links are signed per post; everything else on the
API needs the `X-HCE-Token` header.

For Mixpost instead: `docker compose --profile mixpost up -d`, create the admin user, connect accounts, set
`HCE_PUBLISHER=mixpost`, `MIXPOST_EMAIL` and `MIXPOST_PASSWORD`.

## Day to day

| You want to | Do this |
|---|---|
| Post gameplay highlights | Drop recordings in `data/inbox/<game>/` |
| Post a different kind of clip | Use a pillar folder: `data/inbox/<game>/challenge/`, `devlog/`, `update/`, `community/` |
| Force a moment into the cut | Next to `raid.mp4` put `raid.markers.txt` with lines like `1:23 boss kill` |
| Send footage from Drive, Dropbox, a form | POST `{"game_id": "...", "url": "..."}` to n8n's `/webhook/hce-ingest` |
| Approve | Tap the review link in chat, or `hce approve 12 13` |
| Retry a failed post | `hce approve <id>` (or `POST /posts/<id>/publish`) |
| See what works | Weekly report in chat on Mondays, or `hce report` |

Posts never go out unapproved unless you set `approval_required: false`. Slots come from
`config/calendar.yaml`; once Instagram data exists, the hours that beat your median by 15%+ are added as extra
slots automatically.

## Agent studio

```bash
hce kit video-use -g cauldron-academy -s session1.mp4 -s session2.mp4 --seconds 30
```

```bash
hce kit openmontage -g hungry-little-hens --pipeline trailer -r https://youtube.com/shorts/REFERENCE
```

```bash
hce kit shotcraft -g cauldron-academy --url https://your-studio-site.example
```

```bash
hce kit hyperframes -g cauldron-academy --goal "Season 2 update announcement"
```

```bash
hce kit reav -g cauldron-academy
```

Each command prints a folder and a prompt. Open the folder in Claude Code with that skill installed
(install commands are in each kit's `BRIEF.md`) and paste the prompt.

- **video-use** gets the footage laid out the way it expects, faster-whisper transcripts already in
  `edit/transcripts/` (so no ElevenLabs call is needed when there is speech), a draft `edl.json` that opens on the
  strongest moment, and a `project.md` session note.
- **OpenMontage** gets the pipeline choice (`trailer` → Cinematic, `hybrid`, `clips` → Clip Factory, `animation`,
  `demo`), your footage and key art, the platform profile, and a cost cap with every approval gate on.
- **video-shotcraft** gets Playwright captures of the world page and any URLs you add, plus copy; it renders
  1920×1080 and the engine makes the vertical versions.
- **HyperFrames** gets brand tokens, key art and the engine's own end-card composition as a working example.
- **reav** gets your top Instagram posts by engagement (from `hce ig-sync`) and your latest renders. It writes
  `style.proposed.yaml`; `hce style import <file>` validates it (each value has a safe range), backs up the
  current style and applies it to every render from then on.

## Configuration

| File | What it holds |
|---|---|
| `config/engine.yaml` | Brand (colours, font, logo, voice, default CTA), render presets, platforms (limits, preset, Postiz/Mixpost ids, per-network settings), transcription, publisher |
| `config/games.yaml` | One entry per world: id, name, short name for hooks, world URL, tagline, hooks, keywords to listen for, hashtags, CTA, key art |
| `config/calendar.yaml` | Timezone, posting slots per platform, minimum gap, content pillars and their platforms and clip lengths |
| `config/style.yaml` | Editing rules: hook length, cold open, end card, caption chunking and position, clip length, loudness |
| `.env` | Secrets and per-deployment overrides (`HCE_*`, `POSTIZ_*`, `MIXPOST_*`, `ANTHROPIC_API_KEY`) |

## HTTP API

| Route | Purpose |
|---|---|
| `GET /health` | Status, games, enabled platforms |
| `POST /ingest` | `{game_id, path or url, pillar?, platforms?, clips?, callback_url?}` → job |
| `POST /inbox/scan` | Process the inbox → job |
| `GET /jobs/{id}` | Job status and result |
| `GET /posts?status=` | Posts with review links |
| `POST /posts/notify` | Pending posts not announced yet (each returned once) |
| `POST /posts/{id}/approve` · `/reject` · `/publish` | Decide or retry |
| `GET /review/{id}?sig=` | Phone-friendly review page with the video |
| `POST /capture/worlds` · `/analytics/instagram/sync` | Daily data → job |
| `GET /analytics/report?format=markdown` | Weekly report |
| `POST /kits` | Build a production kit → job |
| `GET /channels` | Channels the publisher can post to |

## Limits to know about

- **TikTok**: until TikTok audits your Postiz app, posts can only be `SELF_ONLY` (private). Set
  `platforms.tiktok.settings.privacy_level: SELF_ONLY` until then, or use `publish_mode: draft` and post from the app.
- **Instagram via Postiz** needs a Business or Creator account linked to a Facebook Page (or Instagram's standalone login).
- **Mixpost Lite** only connects Facebook Pages, X and Mastodon; Instagram, TikTok and YouTube need Mixpost Pro or Postiz.
- **instaloader** reads public data. Keep `request_delay_seconds` at 2 or more, use a dedicated account for the
  session file, and expect Instagram to rate-limit heavy use; their terms restrict automated access.
- **faster-whisper** downloads its model from Hugging Face on first use (`small` is ~500 MB; the Docker volume
  `whisper-models` keeps it). CPU transcription of a 10-minute recording takes a few minutes.
- **HyperFrames** needs Node 22+ and Chromium; without them end cards are rendered by FFmpeg.
- The agent studio tools bring their own costs and keys: video-use transcribes with ElevenLabs when no transcript
  exists, OpenMontage can call paid image/video generators (the kit caps the budget and asks first).
- Render only footage and music you have the rights to post.

## Tests

```bash
cd engine && python -m pytest -q
```

The suite renders real clips from synthetic footage, runs Postiz against a mocked API and Mixpost against a fake
server through a real headless Chromium, drives the whole ingest → review → approve → publish flow through the
HTTP API, and checks the n8n workflow wiring.
