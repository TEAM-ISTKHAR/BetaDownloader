"""Telegram polling bot: channel membership, actual media uploads and audio actions."""
import asyncio
import json
import logging
import re
import secrets
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
import httpx
from .media import MediaError, extract_audio
from .security import check_url, PLATFORMS

log = logging.getLogger(__name__)


class TelegramError(Exception):
    pass


class Telegram:
    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}/"
        self.http = httpx.AsyncClient(timeout=75, trust_env=False)

    async def close(self):
        await self.http.aclose()

    async def call(self, method, params=None, files=None):
        try:
            if files:
                r = await self.http.post(self.base + method, data=params or {}, files=files)
            else:
                r = await self.http.post(self.base + method, json=params or {})
            data = r.json()
        except (httpx.HTTPError, ValueError):
            raise TelegramError("Telegram connection failed") from None
        if not data.get("ok"):
            # Do not log request URL, bot token, or user content.
            raise TelegramError(f"Telegram rejected {method} ({data.get('error_code', 'unknown')})")
        return data.get("result")

    async def send(self, chat, text, keyboard=None):
        body = {"chat_id": chat, "text": text, "link_preview_options": {"is_disabled": True}}
        if keyboard:
            body["reply_markup"] = keyboard
        return await self.call("sendMessage", body)

    async def upload(self, chat, path, kind, caption, keyboard=None):
        method, field = {"video": ("sendVideo", "video"), "image": ("sendPhoto", "photo"),
                         "audio": ("sendAudio", "audio"), "document": ("sendDocument", "document")}[kind]
        body = {"chat_id": str(chat), "caption": caption}
        if kind == "video":
            body["supports_streaming"] = "true"
        if keyboard:
            body["reply_markup"] = json.dumps(keyboard)
        with path.open("rb") as f:
            return await self.call(method, body, {field: (path.name, f)})


def keyboard(rows):
    return {"inline_keyboard": rows}


def is_member(data):
    return data.get("status") in {"creator", "administrator", "member"} or (
        data.get("status") == "restricted" and data.get("is_member") is True)


def get_link(text):
    for match in re.finditer(r"https://[^\s<>]+", text):
        url = match.group().rstrip(".,);]>")
        try:
            check_url(url)
            return url
        except ValueError:
            continue
    raise ValueError("Send an Instagram, Facebook, TikTok, Pinterest or Picsart HTTPS link. YouTube is excluded.")


class DownloaderBot:
    def __init__(self, cfg, media, telegram=None):
        self.cfg, self.media = cfg, media
        self.tg = telegram or Telegram(cfg.bot_token)
        self.jobs = set()
        self.active_users = set()
        self.actions = {}
        self.next_allowed = {}
        self.pending = {}
        self.running = False
        self.last_success = 0.0
        self.audit_queue = asyncio.Queue(maxsize=128)
        self.audit_dropped = 0

    def audit(self, event, user=None):
        # Operational metadata only: never include user messages, URLs, media or secrets.
        if not self.cfg.logger_id:
            return
        stamp = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
        line = f"{stamp} | {event}" + (f" | ID: {user}" if user else "")
        try:
            self.audit_queue.put_nowait(line)
        except asyncio.QueueFull:
            self.audit_dropped += 1

    async def flush_audit(self):
        lines = [await self.audit_queue.get()]
        while len(lines) < 15 and not self.audit_queue.empty():
            lines.append(self.audit_queue.get_nowait())
        if self.audit_dropped:
            lines.append(f"Dropped {self.audit_dropped} events (queue full)")
            self.audit_dropped = 0
        try:
            await self.tg.send(self.cfg.logger_id, "📋 BETA ACTIVITY LOG\n\n" + "\n".join(lines))
        except TelegramError:
            log.warning("Owner DM logger unavailable; open the bot and send /start")

    async def audit_loop(self):
        while True:
            await self.flush_audit()
            # Batch bursts to avoid Telegram's per-chat flood limits.
            await asyncio.sleep(2)

    def links(self):
        return [{"text": "📢 Updates", "url": "https://t.me/" + self.cfg.update_channel[1:]},
                {"text": "💬 Support", "url": "https://t.me/" + self.cfg.support_channel[1:]}]

    def join_panel(self):
        return keyboard([self.links(), [{"text": "✅ Verify membership", "callback_data": "join"}]])

    def home_panel(self):
        return keyboard([self.links(), [{"text": "ℹ️ How to download", "callback_data": "help"}]])

    @staticmethod
    def help_text():
        return ("⚡ BETA DOWNLOADER\n\n"
                "1. Copy a public post or video link.\n"
                "2. Send it here in a private chat.\n"
                "3. Get the available video or photo with its caption.\n\n"
                "Instagram • Facebook • TikTok • Pinterest • Picsart\n"
                "Video actions: make an MP3 from media you have rights to use, or identify a track "
                "(if recognition is configured; a short audio sample is sent to AudD).\n\n"
                "Privacy: the bot owner receives limited activity logs (Telegram ID, action and outcome), not your messages, links or media.\n\n"
                "Only download content you own or have permission to download. "
                "Private/restricted posts and YouTube are not supported.")

    async def verify(self, user):
        results = await asyncio.gather(*(self.tg.call("getChatMember", {"chat_id": ch, "user_id": user})
                                         for ch in self.cfg.channels), return_exceptions=True)
        if any(isinstance(x, Exception) for x in results):
            return False, "⚠️ Membership could not be checked. Join both channels and verify again. Contact Support if this continues."
        if not all(is_member(x) for x in results):
            return False, "🔒 Join both Beta channels to unlock downloading, then tap Verify membership."
        return True, ""

    async def gate(self, chat, user):
        ok, msg = await self.verify(user)
        if not ok:
            self.audit("Membership check blocked", user)
            await self.tg.send(chat, msg + "\n\nActivity type and Telegram ID are logged; messages and media are not forwarded.", self.join_panel())
        return ok

    def cleanup(self):
        now = time.monotonic()
        self.actions = {k: v for k, v in self.actions.items() if v[0] > now}
        self.next_allowed = {k: v for k, v in self.next_allowed.items() if v > now}
        self.pending = {k: v for k, v in self.pending.items() if v[0] > now}
        while len(self.actions) > 1000:
            self.actions.pop(next(iter(self.actions)))
        while len(self.pending) > 1000:
            self.pending.pop(next(iter(self.pending)))

    async def handle(self, update):
        q = update.get("callback_query")
        msg = q.get("message") if q else update.get("message")
        actor = q.get("from") if q else (msg or {}).get("from")
        if not msg or not actor or msg.get("chat", {}).get("type") != "private":
            return
        chat, user = msg["chat"]["id"], actor["id"]
        self.cleanup()
        if q:
            try:
                await self.tg.call("answerCallbackQuery", {"callback_query_id": q["id"]})
            except TelegramError:
                pass
            data = q.get("data", "")
            event = {"join": "Verify membership", "help": "Help button"}.get(data)
            if not event:
                event = "MP3 requested" if data.startswith("mp3:") else "Track recognition requested" if data.startswith("identify:") else "Other button"
            self.audit(event, user)
            if not await self.gate(chat, user):
                return
            if data == "join":
                await self.tg.send(chat, "✅ Access unlocked! Send a public media link.", self.home_panel())
                pending = self.pending.pop(user, None)
                if pending and pending[1] == chat:
                    await self.download_request(chat, user, pending[2])
            elif data == "help":
                await self.tg.send(chat, self.help_text(), self.home_panel())
            elif data.startswith(("mp3:", "identify:")):
                action, key = data.split(":", 1)
                item = self.actions.get(key)
                if not item or item[1:3] != (user, chat):
                    self.audit("Audio action expired or denied", user)
                    await self.tg.send(chat, "This action expired. Send the link again.")
                    return
                if action == "identify" and not self.cfg.audd_token:
                    self.audit("Recognition not configured", user)
                    await self.tg.send(chat, "Track recognition isn't configured yet. Contact Support.", self.home_panel())
                    return
                await self.audio_request(chat, user, item[3], action)
            return
        text = (msg.get("text") or msg.get("caption") or "").strip()
        command = text.split(" ", 1)[0].split("@", 1)[0].lower()
        if command == "/id":
            self.audit("ID command", user)
            await self.tg.send(chat, f"Your Telegram ID: {user}")
            return
        if command == "/stats" and user == self.cfg.owner_id:
            self.audit("Owner stats", user)
            await self.tg.send(chat, f"Beta Downloader online\nActive jobs: {len(self.active_users)}\nAvailable audio actions: {len(self.actions)}")
            return
        try:
            url = get_link(text)
        except ValueError:
            url = None
        if url:
            self.audit(f"Download requested: {check_url(url)}", user)
            self.pending[user] = (time.monotonic() + 600, chat, url)
        elif command in {"/start", "/help"}:
            self.audit("Start" if command == "/start" else "Help", user)
        else:
            self.audit("Other input", user)
        if not await self.gate(chat, user):
            return
        self.pending.pop(user, None)
        if command in {"/start", "/help"} and not url:
            await self.tg.send(chat, self.help_text(), self.home_panel())
        elif url:
            await self.download_request(chat, user, url)
        else:
            await self.tg.send(chat, "📎 Send a supported public media link to get started.", self.home_panel())

    async def begin(self, chat, user):
        if user in self.active_users or time.monotonic() < self.next_allowed.get(user, 0):
            self.audit("Job rate limited", user)
            await self.tg.send(chat, "⏳ Please wait for the current job or try again in a few seconds.")
            return False
        if len(self.active_users) >= self.cfg.worker_count * 2:
            self.audit("Job queue busy", user)
            await self.tg.send(chat, "The downloader is busy. Please retry shortly.")
            return False
        self.active_users.add(user)
        self.next_allowed[user] = time.monotonic() + 5
        return True

    async def status(self, chat, text):
        m = await self.tg.send(chat, text)
        return m["message_id"]

    async def finish(self, chat, status):
        if status is not None:
            try:
                await self.tg.call("deleteMessage", {"chat_id": chat, "message_id": status})
            except TelegramError:
                pass

    async def download_request(self, chat, user, url):
        if not await self.begin(chat, user):
            return
        status = None
        try:
            status = await self.status(chat, "🔎 Finding public media…")
            result = await self.media.extract(url)
            sent = 0
            for i, item in enumerate(result["items"], 1):
                with tempfile.TemporaryDirectory(prefix="beta-") as folder:
                    path = Path(folder) / ("beta-media." + item["ext"])
                    try:
                        await self.media.download(item, path)
                        caption = (item.get("caption") or item.get("title") or "Downloaded media")[:450]
                        if item.get("preview_only"):
                            caption = "Image preview only (original unavailable)\n\n" + caption
                        caption += f"\n\n⚡ Beta Downloader • {result['platform'].title()}"
                        rows = [self.links()]
                        if item["type"] == "video":
                            key = secrets.token_urlsafe(9)
                            self.actions[key] = (time.monotonic() + 1800, user, chat, item)
                            actions = [{"text": "🎧 Make MP3", "callback_data": "mp3:" + key}]
                            actions.append({"text": "🔍 Recognize track", "callback_data": "identify:" + key})
                            rows.insert(0, actions)
                        kind = item["type"]
                        if (kind == "video" and item["ext"] != "mp4") or (
                            kind == "image" and path.stat().st_size > 9 * 1024**2):
                            kind = "document"
                        try:
                            await self.tg.upload(chat, path, kind, caption, keyboard(rows))
                        except TelegramError:
                            if kind == "document":
                                raise
                            await self.tg.upload(chat, path, "document", caption, keyboard(rows))
                        sent += 1
                    except (MediaError, TelegramError, httpx.HTTPError, TimeoutError, OSError):
                        continue
            if not sent:
                self.audit("Download failed", user)
                await self.tg.send(chat, "❌ Unable to send media. It may be too large, expired or restricted.", self.home_panel())
            elif sent < len(result["items"]):
                self.audit(f"Download partial: {sent} items", user)
                await self.tg.send(chat, f"Sent {sent}/{len(result['items'])} available items; remaining files could not be uploaded.")
            else:
                self.audit(f"Download sent: {sent} items", user)
        except (MediaError, ValueError, httpx.HTTPError, TimeoutError):
            self.audit("Download unavailable", user)
            await self.tg.send(chat, "❌ Media unavailable. The link may be private, blocked, too large or unsupported.", self.home_panel())
        finally:
            self.active_users.discard(user)
            await self.finish(chat, status)

    async def audio_request(self, chat, user, item, action):
        if not await self.begin(chat, user):
            return
        status = None
        try:
            status = await self.status(chat, "🎵 Preparing audio…")
            with tempfile.TemporaryDirectory(prefix="beta-audio-") as folder:
                source = Path(folder) / ("source." + item["ext"])
                target = Path(folder) / "Beta-Audio.mp3"
                await self.media.download(item, source)
                await extract_audio(source, target, snippet=(action == "identify"), max_bytes=self.media.max_bytes)
                if action == "mp3":
                    await self.tg.upload(chat, target, "audio", "🎧 Audio • Beta Downloader", self.home_panel())
                    self.audit("MP3 sent", user)
                else:
                    # Explicit user action; never forward the social URL, Telegram ID, or other user details.
                    async with httpx.AsyncClient(timeout=25, trust_env=False) as client:
                        with target.open("rb") as f:
                            response = await client.post("https://api.audd.io/", data={"api_token": self.cfg.audd_token},
                                                         files={"file": (target.name, f, "audio/mpeg")})
                        response.raise_for_status()
                        data = response.json()
                    result = data.get("result")
                    if isinstance(result, dict) and data.get("status") == "success":
                        self.audit("Track recognized", user)
                        await self.tg.send(chat, f"🎶 Track match\nTitle: {str(result.get('title') or 'Unknown')[:200]}\nArtist: {str(result.get('artist') or 'Unknown')[:200]}")
                    else:
                        self.audit("No track match", user)
                        await self.tg.send(chat, "No track match found, or recognition service unavailable.")
        except (MediaError, TelegramError, httpx.HTTPError, TimeoutError, ValueError, OSError):
            self.audit("Audio action failed", user)
            await self.tg.send(chat, "❌ Audio action failed. Try a fresh video link.", self.home_panel())
        finally:
            self.active_users.discard(user)
            await self.finish(chat, status)

    async def guarded_handle(self, update):
        try:
            await self.handle(update)
        except Exception as exc:
            log.warning("Telegram update failed (%s)", type(exc).__name__)

    async def run(self):
        offset = None
        self.running = True
        audit_task = asyncio.create_task(self.audit_loop()) if self.cfg.logger_id else None
        try:
            try:
                me = await self.tg.call("getMe")
                log.info("Telegram bot authenticated: @%s", me.get("username", "unknown"))
                self.audit("Bot started")
                for channel in self.cfg.channels:
                    try:
                        member = await self.tg.call("getChatMember", {"chat_id": channel, "user_id": me["id"]})
                        status = member.get("status")
                        log.info("Join channel %s: %s", channel, status)
                    except TelegramError:
                        log.warning("Join channel %s could not be verified; make bot an admin", channel)
            except TelegramError as exc:
                log.warning("Bot startup verification: %s", exc)
            while True:
                try:
                    updates = await self.tg.call("getUpdates", {"offset": offset, "timeout": 20, "limit": 20,
                                                                 "allowed_updates": ["message", "callback_query"]})
                    self.last_success = time.monotonic()
                    for update in updates:
                        if len(self.jobs) >= 32:
                            await asyncio.wait(self.jobs, return_when=asyncio.FIRST_COMPLETED)
                        task = asyncio.create_task(self.guarded_handle(update))
                        self.jobs.add(task)
                        task.add_done_callback(self.jobs.discard)
                        offset = update["update_id"] + 1
                except TelegramError as exc:
                    log.warning("%s; retrying polling", exc)
                    await asyncio.sleep(5)
        finally:
            self.running = False
            if audit_task:
                audit_task.cancel()
                await asyncio.gather(audit_task, return_exceptions=True)
            for task in tuple(self.jobs):
                task.cancel()
            await asyncio.gather(*self.jobs, return_exceptions=True)
