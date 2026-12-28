import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from fastapi.testclient import TestClient

from beta.bot import DownloaderBot, get_link, is_member
from beta.config import Config
from beta.main import create_app
from beta.media import MediaError, MediaService, normalize, OpenGraph, pinterest_video, parse_hls, extract_audio, run_process
from beta.security import check_url, public_ip, SafeProxy

KEY = "local-test-secret-012345678901234"
CFG = Config(api_key=KEY)
URL = "https://www.instagram.com/reel/example/"
VIDEO = {"type": "video", "ext": "mp4", "url": "https://video.cdninstagram.com/clip.mp4", "headers": {}, "caption": "A test video", "preview_only": False}


class FakeMedia:
    def __init__(self):
        self.extract = AsyncMock(return_value={"success": True, "platform": "instagram", "items": [VIDEO.copy()]})
        self.close = AsyncMock()
        self.download = AsyncMock(side_effect=self.write)

    async def write(self, item, path):
        path.write_bytes(b"test fixture")


class FakeTG:
    def __init__(self, membership=True):
        self.membership = membership
        self.sent, self.uploaded, self.methods = [], [], []

    async def call(self, method, params):
        self.methods.append((method, params))
        if method == "getChatMember":
            return {"status": "member" if self.membership else "left"}
        return True

    async def send(self, chat, text, keyboard=None):
        self.sent.append((chat, text, keyboard))
        return {"message_id": 12}

    async def upload(self, chat, path, kind, caption, keyboard=None):
        self.uploaded.append((chat, kind, caption, keyboard))
        return {"message_id": 13}


class SecurityTests(unittest.TestCase):
    def test_platforms(self):
        for url, platform in [(URL, "instagram"), ("https://fb.watch/test", "facebook"),
                              ("https://vm.tiktok.com/test", "tiktok"), ("https://pin.it/test", "pinterest"),
                              ("https://picsart.com/i/example", "picsart")]:
            self.assertEqual(check_url(url), platform)

    def test_rejects(self):
        for url in ["https://youtube.com/watch?v=123", "http://instagram.com/", "https://instagram.com.evil.com/",
                    "https://instagram.com@127.0.0.1/", "https://instagram.com:123/", "https://127.0.0.1/",
                    "https://instagram.com\\@evil.com/", "https://instagram.com/\n"]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                check_url(url)

    def test_ip(self):
        for ip in ["127.0.0.1", "169.254.169.254", "192.168.1.1", "10.0.0.1", "100.64.0.1",
                   "::1", "::ffff:127.0.0.1", "224.0.0.1"]:
            self.assertFalse(public_ip(ip))
        self.assertTrue(public_ip("8.8.8.8"))

    def test_parser(self):
        self.assertEqual(get_link("Look " + URL), URL)
        self.assertFalse(is_member({"status": "left"}))
        self.assertTrue(is_member({"status": "restricted", "is_member": True}))


class MediaTests(unittest.TestCase):
    def test_public_hls_video_is_preferred_over_photo(self):
        items = normalize({"formats": [
            {"ext": "jpg", "url": "https://i.pinimg.com/a.jpg"},
            {"ext": "mp4", "url": "https://v.pinimg.com/a.m3u8", "protocol": "m3u8_native", "vcodec": "h264", "acodec": "aac"}]}, 1024**2, "pinterest")
        self.assertEqual(items[0]["type"], "video")
        self.assertEqual(items[0]["transport"], "hls")

    def test_hls_playlist_security_and_variants(self):
        base = "https://v.pinimg.com/master.m3u8"
        result = parse_hls('#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",URI="audio.m3u8",DEFAULT=YES\n#EXT-X-STREAM-INF:BANDWIDTH=1200000,RESOLUTION=1280x720,AUDIO="a"\nvideo.m3u8\n', base)
        self.assertEqual(result, {"variant": "https://v.pinimg.com/video.m3u8", "audio": "https://v.pinimg.com/audio.m3u8"})
        result = parse_hls('#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\n#EXTINF:2,\na.m4s\n#EXT-X-ENDLIST\n', base)
        self.assertEqual(result["parts"], ["https://v.pinimg.com/init.mp4", "https://v.pinimg.com/a.m4s"])
        for body in ['#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="key"\na.ts\n#EXT-X-ENDLIST', '#EXTM3U\na.ts', '#EXTM3U\nhttps://127.0.0.1/a.ts\n#EXT-X-ENDLIST']:
            with self.assertRaises(MediaError):
                parse_hls(body, base)
    def test_pinterest_direct_video_and_creator(self):
        page = OpenGraph()
        data = {"other": {"id": "222", "videos": {"video_list": {"V": {"url": "https://v.pinimg.com/other.mp4"}}}},
                "pin": {"id": "12345", "pinner": {"full_name": "Example creator"}, "videos": {"video_list": {
                    "V": {"url": "https://v.pinimg.com/public.mp4", "height": 720}}}}}
        page.feed('<link rel="canonical" href="https://www.pinterest.com/pin/12345/"><script type="application/json">' + json.dumps(data) + '</script>')
        item, seen = pinterest_video(page, "https://pin.it/example", 1024**2)
        self.assertTrue(seen)
        self.assertEqual(item["url"], "https://v.pinimg.com/public.mp4")
        self.assertEqual(item["creator"], "Example creator")
        self.assertIsNone(pinterest_video(page, "https://www.pinterest.com/pin/999/", 1024**2)[0])

    def test_pinterest_silent_video_is_not_image(self):
        items = normalize({"uploader": "Creator", "formats": [
            {"ext": "jpg", "url": "https://i.pinimg.com/a.jpg"},
            {"ext": "mp4", "url": "https://v.pinimg.com/a.mp4", "vcodec": "h264", "acodec": "none"}]}, 1024**2, "pinterest")
        self.assertEqual(items[0]["type"], "video")
        self.assertFalse(items[0]["audio_available"])
        self.assertEqual(items[0]["creator"], "Creator")
    def test_normalize(self):
        info = {"title": "Caption", "entries": [
            {"formats": [{"ext": "mp4", "url": VIDEO["url"], "vcodec": "h264", "acodec": "aac", "height": 720},
                         {"ext": "mp4", "url": "https://example.com/file", "height": 1080},
                         {"ext": "mp4", "url": VIDEO["url"]+"?drm=1", "has_drm": True}]},
            {"ext": "jpg", "url": "https://i.pinimg.com/a.jpg"}]}
        items = normalize(info, 1024**2)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["height"], 720)
        self.assertEqual(items[1]["type"], "image")

    def test_no_audio_only_or_hls(self):
        self.assertEqual(normalize({"formats": [{"ext": "mp4", "url": VIDEO["url"], "acodec": "none"},
                        {"ext": "mp4", "url": VIDEO["url"], "protocol": "m3u8_native"}]}, 1024), [])

    def test_headers(self):
        info = {"ext": "mp4", "url": VIDEO["url"], "http_headers": {"Cookie": "secret", "Referer": URL}}
        self.assertEqual(normalize(info, 100000)[0]["headers"], {"Referer": URL})

    def test_og_parser(self):
        p = OpenGraph()
        p.feed('<meta property="og:image" content="https://i.pinimg.com/a.jpg">')
        self.assertEqual(p.meta["og:image"], "https://i.pinimg.com/a.jpg")


class APITests(unittest.TestCase):
    def test_api(self):
        media = FakeMedia()
        with TestClient(create_app(CFG, media)) as client:
            self.assertEqual(client.get("/health").json()["status"], "ok")
            self.assertEqual(client.get("/api/download", params={"url": URL}).status_code, 401)
            hdr = {"X-API-Key": KEY}
            self.assertEqual(client.get("/api/download", params={"url": "https://youtube.com/watch?v=1"}, headers=hdr).status_code, 400)
            self.assertEqual(client.get("/api/download", params={"url": URL}, headers=hdr).json()["platform"], "instagram")
            self.assertEqual(client.post("/api/download", json={"url": URL}, headers=hdr).status_code, 200)
            media.extract.side_effect = MediaError("Unavailable")
            self.assertEqual(client.post("/api/download", json={"url": URL}, headers=hdr).status_code, 422)

    def test_rate_limit(self):
        with TestClient(create_app(CFG, FakeMedia())) as client:
            for _ in range(30):
                self.assertEqual(client.post("/api/download", json={"url": URL}, headers={"X-API-Key": KEY}).status_code, 200)
            self.assertEqual(client.get("/api/download", params={"url": URL}, headers={"X-API-Key": KEY}).status_code, 429)


class BotTests(unittest.IsolatedAsyncioTestCase):
    async def test_group_logger_does_not_disclose_user_id(self):
        tg = FakeTG()
        bot = DownloaderBot(Config(api_key=KEY, logger_id=-1001234567890), FakeMedia(), tg)
        bot.audit("Download requested: pinterest", 1234567)
        await bot.flush_audit()
        self.assertEqual(tg.sent[-1][0], -1001234567890)
        self.assertIn("pinterest", tg.sent[-1][1])
        self.assertNotIn("1234567", tg.sent[-1][1])

    async def test_hls_remux_with_local_fixture(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            segment = path / "video.ts"
            target = path / "video.mp4"
            await run_process("ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=blue:s=160x90:d=1", "-c:v", "libx264", "-f", "mpegts", str(segment))
            service = MediaService("http://127.0.0.1:9", CFG)
            async def get(url, **kwargs):
                if url.endswith(".m3u8"):
                    return (b"#EXTM3U\n#EXTINF:1,\nvideo.ts\n#EXT-X-ENDLIST\n", url)
                return segment.read_bytes()
            service._get = get
            try:
                await service.download({"url": "https://v.pinimg.com/video.m3u8", "transport": "hls", "headers": {}, "type": "video"}, target)
                self.assertGreater(target.stat().st_size, 500)
            finally:
                await service.close()
    @staticmethod
    def update(text):
        return {"message": {"chat": {"type": "private", "id": 100}, "from": {"id": 100}, "text": text}}

    async def test_personal_welcome_and_language(self):
        tg = FakeTG()
        bot = DownloaderBot(CFG, FakeMedia(), tg)
        update = self.update("/start")
        update["message"]["from"]["first_name"] = "Alex"
        await bot.handle(update)
        self.assertIn("Alex", tg.sent[-1][1])
        await bot.handle({"callback_query": {"id": "1", "data": "lang:hi", "from": {"id": 100}, "message": {"chat": {"type": "private", "id": 100}}}})
        await bot.handle(update)
        self.assertIn("नमस्ते Alex", tg.sent[-1][1])

    async def test_media_shared_only_after_confirmation(self):
        tg, media = FakeTG(True), FakeMedia()
        bot = DownloaderBot(Config(api_key=KEY, logger_id=123), media, tg)
        await bot.handle(self.update(URL))
        self.assertEqual(len(tg.uploaded), 1)
        self.assertIn("Connected", tg.uploaded[0][2])
        key = tg.uploaded[0][3]["inline_keyboard"][-1][0]["callback_data"]
        self.assertTrue(key.startswith("share:"))
        self.assertFalse(any(m == "copyMessage" for m, _ in tg.methods))
        def click(data, user=100):
            return {"callback_query": {"id": "2", "data": data, "from": {"id": user}, "message": {"chat": {"type": "private", "id": user}}}}
        await bot.handle(click(key))
        self.assertFalse(any(m == "copyMessage" for m, _ in tg.methods))
        confirm = tg.sent[-1][2]["inline_keyboard"][0][0]["callback_data"]
        await bot.handle(click(confirm, 101))
        self.assertFalse(any(m == "copyMessage" for m, _ in tg.methods))
        await bot.handle(click(confirm))
        copies = [p for m, p in tg.methods if m == "copyMessage"]
        self.assertEqual(len(copies), 1)
        self.assertEqual(copies[0]["chat_id"], 123)

    async def test_owner_dm_activity_metadata(self):
        tg, media = FakeTG(True), FakeMedia()
        bot = DownloaderBot(Config(api_key=KEY, owner_id=123, logger_id=123), media, tg)
        await bot.handle(self.update(URL))
        await bot.flush_audit()
        chat, contents, _ = tg.sent[-1]
        self.assertEqual(chat, 123)
        self.assertIn("ID: 100", contents)
        self.assertIn("Download requested: instagram", contents)
        self.assertIn("Download sent: 1 items", contents)
        self.assertNotIn(URL, contents)
        self.assertNotIn(VIDEO["caption"], contents)
        await bot.handle(self.update("my private text"))
        await bot.flush_audit()
        self.assertNotIn("my private text", tg.sent[-1][1])

    async def test_logger_disabled_by_default(self):
        bot = DownloaderBot(CFG, FakeMedia(), FakeTG())
        await bot.handle(self.update("/start"))
        self.assertTrue(bot.audit_queue.empty())

    async def test_require_both_channels(self):
        tg, media = FakeTG(False), FakeMedia()
        bot = DownloaderBot(CFG, media, tg)
        await bot.handle(self.update(URL))
        media.extract.assert_not_awaited()
        self.assertIn("Verify membership", tg.sent[-1][2]["inline_keyboard"][1][0]["text"])
        self.assertEqual([p["chat_id"] for m, p in tg.methods if m == "getChatMember"], CFG.channels)
        tg.membership = True
        await bot.handle({"callback_query": {"id": "1", "data": "join", "from": {"id": 100},
                                              "message": {"chat": {"type": "private", "id": 100}}}})
        media.extract.assert_awaited_once_with(URL)
        self.assertEqual(tg.uploaded[0][1], "video")
        self.assertIn("mp3:", tg.uploaded[0][3]["inline_keyboard"][0][0]["callback_data"])

    async def test_check_fails_closed(self):
        tg, media = FakeTG(True), FakeMedia()
        tg.call = AsyncMock(side_effect=RuntimeError("network"))
        bot = DownloaderBot(CFG, media, tg)
        await bot.handle(self.update(URL))
        media.extract.assert_not_awaited()
        self.assertIn("could not be checked", tg.sent[-1][1])

    async def test_audio_callback_is_bound_to_user(self):
        tg, media = FakeTG(True), FakeMedia()
        bot = DownloaderBot(CFG, media, tg)
        await bot.handle(self.update(URL))
        data = tg.uploaded[0][3]["inline_keyboard"][0][0]["callback_data"]
        await bot.handle({"callback_query": {"id": "1", "data": data, "from": {"id": 101},
                                             "message": {"chat": {"type": "private", "id": 101}}}})
        self.assertIn("expired", tg.sent[-1][1])
        self.assertEqual(media.download.await_count, 1)

    async def test_proxy_denies_other_hosts(self):
        proxy = SafeProxy()
        address = await proxy.start()
        try:
            r, w = await asyncio.open_connection("127.0.0.1", int(address.rsplit(":", 1)[1]))
            w.write(b"CONNECT 169.254.169.254:443 HTTP/1.1\r\n\r\n")
            await w.drain()
            self.assertIn(b"403", await r.read(1024))
            w.close()
            await w.wait_closed()
        finally:
            await proxy.close()

    async def test_ffmpeg_audio(self):
        with tempfile.TemporaryDirectory() as f:
            source, target = Path(f)/"test.wav", Path(f)/"test.mp3"
            await run_process("ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                              "-i", "anullsrc=r=44100:cl=mono", "-t", "1", str(source))
            await extract_audio(source, target)
            self.assertGreater(target.stat().st_size, 100)
