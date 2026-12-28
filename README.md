# ⚡ Beta Downloader

**Send a public media link → get the available file in Telegram.**

An original Python project with a Telegram Bot and an authenticated FastAPI media-resolution API in a single Railway service.

[![Python](https://img.shields.io/badge/Python-3.12-blue)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/API-FastAPI-009688)](https://fastapi.tiangolo.com/)
[![Railway](https://img.shields.io/badge/Deploy-Railway-6B46C1)](https://railway.com/)
[![Updates](https://img.shields.io/badge/Telegram-Updates-2CA5E0)](https://t.me/betabot_hub)
[![Support](https://img.shields.io/badge/Telegram-Support-2CA5E0)](https://t.me/betabot_support)

## What it does

- Accepts Instagram, Facebook, TikTok, Pinterest and Picsart public HTTPS post links.
- Resolves publicly available progressive video files, available photos and up to 10 supported items from a media collection.
- Sends actual Telegram video/photo/document uploads with the available original caption, not just a link.
- Video actions: **Make MP3** (FFmpeg) and **Recognize track** (optional AudD credential).
- Requires membership in both Beta channels before downloads or audio actions.
- Both join channels can be changed in environment variables. They default to:
  - [@betabot_hub](https://t.me/betabot_hub)
  - [@betabot_support](https://t.me/betabot_support)
- No YouTube; no login, private access bypass or session/cookie collection.
- API requires an `X-API-Key` header. Telegram users do not need that key.
- Bounded concurrency, file sizes, redirects, network destinations and processing times. Temporary files are automatically removed.

Only download or convert media you own or have permission to use. The recognition button sends a short audio sample to AudD when enabled.

## Quick start: Railway

1. Unzip the source. On GitHub create a **new empty repo** (suggested name `BetaDownloader`). Upload everything from inside the ZIP to the repo root, including `.github`, `.env.example`, `Dockerfile`, and `railway.toml`. Do not upload a real `.env`.
2. Create a Telegram bot with [@BotFather](https://t.me/BotFather). Keep its token private.
3. Add the bot as an **administrator** in both Update and Support channels. Telegram membership verification for other users requires this.
4. Open [Railway](https://railway.com/), create a project, choose **Deploy from GitHub repo**, and select your new repo.
5. Under the service's **Variables**, set these:

| Variable | Value |
|---|---|
| `BOT_TOKEN` | Your private BotFather token |
| `API_KEY` | Random secret string, at least 24 characters |
| `OWNER_ID` | Your Telegram numeric ID (optional; /id returns it) |
| `LOGGER_ID` | Owner's numeric Telegram ID for activity DMs (optional; owner must first message the bot) |
| `UPDATE_CHANNEL` | `@betabot_hub` |
| `SUPPORT_CHANNEL` | `@betabot_support` |
| `AUDD_API_TOKEN` | Optional AudD recognition API token |
| `MAX_FILE_MB` | `45` (default) |
| `MAX_CONCURRENT_JOBS` | `3` (default) |

Generate an API key locally, for example:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

6. Deploy. Railway uses the included Dockerfile to install Python, FFmpeg and dependencies. Its injected `PORT` is automatically used, so don't set a custom port unless necessary. Keep exactly **one replica** because Telegram polling accepts a single consumer.
7. In Networking, generate a public domain for the service. Visit `https://YOUR-DOMAIN/health` and `https://YOUR-DOMAIN/docs`.
8. Open your bot in Telegram and send `/start`. Join both channels, verify membership, then send a public link that you own or have permission to download.

The health endpoint reports API availability, not media-provider success. The `bot` field is `disabled`, `connecting` or `polling`. If a bot token is already used by another poller or webhook, stop the old deployment or use a new token. Don't run two instances with the same token. If a webhook is configured, clear it in a controlled migration before starting polling.

## API

Set the secret in your terminal or deployment system, not in a publicly shared URL.

```bash
export BETA_API_KEY='your-secret-key'
export BETA_API_BASE='https://YOUR-DOMAIN'
curl -G "$BETA_API_BASE/api/download" \
  -H "X-API-Key: $BETA_API_KEY" \
  --data-urlencode 'url=https://www.instagram.com/reel/YOUR_PUBLIC_POST/'
```

POST also works:

```bash
curl "$BETA_API_BASE/api/download" \
  -H "X-API-Key: $BETA_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://www.instagram.com/reel/YOUR_PUBLIC_POST/"}'
```

Illustrative response (not a live result):

```json
{
  "success": true,
  "platform": "instagram",
  "items": [
    {
      "url": "https://video.cdninstagram.com/example.mp4",
      "type": "video",
      "ext": "mp4",
      "quality": "720p",
      "height": 720,
      "headers": {"Referer": "https://www.instagram.com/"},
      "preview_only": false,
      "title": "Example post",
      "caption": "Example caption",
      "thumbnail": null
    }
  ]
}
```

The API returns resolved direct media URLs, not hosted permanent copies; these URLs may expire or require the returned non-secret HTTP headers. A result with `preview_only: true` is an available public image preview, **not necessarily the original media**. API requests are limited to 30/minute across the shared API key. This lightweight project uses one service process; it does not implement a multi-tenant key database or subscription billing.

| Status | Meaning |
|---|---|
| 400 | Unsupported or invalid URL |
| 401 | Missing or invalid key |
| 422 | Media inaccessible, restricted, unavailable or unsupported |
| 429 | Busy or rate limited |
| 504 | Timeout |

## Telegram commands

| Command | Purpose |
|---|---|
| `/start` | Membership verification and welcome |
| `/lang` | Choose English or Hindi for the main bot messages |
| `/help` | Usage and platform limits |
| `/privacy` | Activity logging and voluntary media sharing |
| `/id` | Your own Telegram numeric ID |
| `/stats` | Current job count (configured owner only) |

After verification send the URL directly. For a video, the bot adds two inline buttons plus Update and Support. MP3 conversion uses the fetched video file; track recognition needs `AUDD_API_TOKEN` from [AudD](https://audd.io/). Audio actions expire in 30 minutes; resend the post after a restart or expiration.

Optional DM activity logger sends action type, Telegram ID and outcome in batches to `LOGGER_ID`. No message text, source links, credentials or raw callback data are forwarded. A recipient can optionally share a delivered file with the owner by selecting Share with owner and confirming; automatic media forwarding is disabled. The bot discloses this logging and sharing to users. Logs, language preferences and the bounded action queues are in memory and reset when the service restarts.

Result messages show the connected platform and public creator name when the extractor supplies it. Unavailable creator details are not guessed. Telegram command suggestions are registered on startup.

## Platform coverage and limitations

| Platform | Resolution route |
|---|---|
| Instagram | yt-dlp for supported public video and collection entries; public preview fallback |
| Facebook | yt-dlp for supported public video; public preview fallback |
| TikTok | yt-dlp for supported public video; public preview fallback |
| Pinterest | yt-dlp, public direct MP4 metadata for the requested pin; silent progressive video when available; clearly marked image preview fallback |
| Picsart | public Open Graph preview fallback, or supported direct extractor result |

- Real-world support depends on platform changes, public access, CDN hostnames and Railway's outgoing IP. This cannot download private media merely from a link. Login-only stories, deleted posts, geo-restricted media, DRM, streaming-only manifests, separate audio/video tracks and unsupported carousel items may fail. Picsart may provide only a preview image.
- Direct progressive files are supported; bot uploads are capped at 45 MiB by default. API may return a candidate with unknown size but actual bot download enforces its byte limit.
- Music identification is optional and relies on an external API. Failed matches and usage charges are possible.
- The local test suite checks URL restrictions, membership, API authentication, response normalization, mocked Telegram messaging, rate limiting and actual FFmpeg conversion. It is not evidence of successful downloads from all live platforms.
- No credentials or live Railway/GitHub deployment are included.

## Local / VPS

```bash
sudo apt-get update && sudo apt-get install -y ffmpeg python3-venv
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
nano .env
set -a
source .env
set +a
python -m beta.main
```

For API-only use, leave `BOT_TOKEN` empty. Set a valid API key either way. The default port is 8000.

```bash
python -m unittest discover -s tests -v
```

## Project layout

```text
BetaDownloader/
├── beta/
│   ├── __init__.py
│   ├── config.py
│   ├── main.py       # API and service lifecycle
│   ├── bot.py        # Telegram handling and channel verification
│   ├── media.py      # Public media resolution, upload preparation and conversion
│   └── security.py   # URL validation + restricted HTTPS proxy
├── tests/
│   └── test_beta.py
├── .github/workflows/test.yml
├── .env.example
├── .gitignore
├── .dockerignore
├── Dockerfile
├── railway.toml
├── requirements.txt
└── README.md
```

## Operational safety

The service uses a loopback CONNECT proxy restricted to known social-platform domains and public IPs, revalidates HTTP redirects, rejects unsupported protocols, does not accept user-supplied cookies or proxy settings and never logs bot token/API key deliberately. For production, add independent outbound network rules blocking private/metadata destinations, use a reverse proxy with request limits, rotate secrets, set budget alerts and monitor provider failures. The in-process limits are not a complete distributed abuse prevention system.

**Updates:** [Beta Bot Hub](https://t.me/betabot_hub) • **Support:** [Beta Bot Support](https://t.me/betabot_support)
