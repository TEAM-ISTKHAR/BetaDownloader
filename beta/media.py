"""Public media metadata and bounded media transfers."""
import asyncio
import json
import os
import sys
import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit
import httpx
from .security import check_url

MAX_ITEMS = 10
UA = "BetaDownloader/1.0 (public media client)"
VIDEO = {"mp4", "webm", "mov", "m4v", "mkv"}
IMAGE = {"jpg", "jpeg", "png", "webp", "gif"}
HLS_PROTOCOLS = {"m3u8", "m3u8_native"}


class MediaError(Exception):
    pass


async def run_process(*args, timeout=45, env=None):
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=env
    )
    try:
        # Bound extractor output as well as execution time.
        async with asyncio.timeout(timeout):
            output = bytearray()
            while chunk := await proc.stdout.read(65536):
                output.extend(chunk)
                if len(output) > 8 * 1024 * 1024:
                    raise MediaError("Response too large")
            code = await proc.wait()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if code:
        raise MediaError("Media is unavailable or requires access.")
    return bytes(output)


def safe_headers(entry):
    headers = entry.get("http_headers") or {}
    return {k: str(v)[:1024] for k, v in headers.items()
            if k.lower() in {"referer", "user-agent", "origin"} and not re.search(r"[\r\n]", str(v))}


def accepted_url(url):
    try:
        check_url(url, media=True)
        return True
    except ValueError:
        return False


def creator_name(*sources):
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in ("uploader", "channel", "creator", "author", "pinner", "owner", "uploader_id"):
            name = source.get(key)
            if isinstance(name, dict):
                name = name.get("full_name") or name.get("name") or name.get("username")
            if isinstance(name, str) and name.strip():
                return " ".join(name.split())[:120]
    return ""


def normalize(info, max_bytes, platform=None):
    """Prefer direct media; admit public, non-DRM HLS for supported video posts."""
    entries = info.get("entries")
    if entries is None:
        entries = [info]
    out = []
    for e in entries[:MAX_ITEMS]:
        if not isinstance(e, dict) or e.get("has_drm") or e.get("is_live"):
            continue
        choices = []
        for f in list(e.get("formats") or []) + [e]:
            ext = str(f.get("ext") or "").lower()
            protocol = f.get("protocol") or "https"
            source_url = f.get("url")
            hls = platform in {"pinterest", "instagram", "facebook", "tiktok"} and (protocol in HLS_PROTOCOLS or (
                isinstance(source_url, str) and urlsplit(source_url).path.lower().endswith(".m3u8")))
            if (protocol != "https" and not hls) or not accepted_url(f.get("url")) or f.get("has_drm"):
                continue
            if ext in VIDEO:
                if f.get("vcodec") == "none" or (f.get("acodec") == "none" and platform != "pinterest"):
                    continue
                kind = "video"
            elif ext in IMAGE:
                kind = "image"
            else:
                continue
            size = f.get("filesize") or f.get("filesize_approx")
            if isinstance(size, (int, float)) and size > max_bytes:
                continue
            choices.append({
                "url": f["url"], "type": kind, "ext": "mp4" if hls else ext,
                "transport": "hls" if hls else "direct",
                "quality": f.get("format_note") or f.get("resolution") or "original",
                "height": f.get("height") or 0,
                "headers": safe_headers({**e, "http_headers": {**(e.get("http_headers") or {}), **(f.get("http_headers") or {})}}),
                "preview_only": False,
                "audio_available": f.get("acodec") != "none" if kind == "video" else False,
            })
        if not choices:
            continue
        choices.sort(key=lambda x: (x["type"] == "video", x["audio_available"], x["transport"] == "direct", x["ext"] == "mp4", min(1080, x["height"])), reverse=True)
        item = choices[0]
        item["title"] = str(e.get("title") or info.get("title") or "")[:300]
        item["caption"] = str(e.get("description") or info.get("description") or item["title"])[:1000]
        item["thumbnail"] = e.get("thumbnail") if accepted_url(e.get("thumbnail")) else None
        item["creator"] = creator_name(e, info)
        if not any(i["url"] == item["url"] for i in out):
            out.append(item)
    return out


class OpenGraph(HTMLParser):
    def __init__(self):
        super().__init__()
        self.meta = {}
        self.canonical = ""
        self.scripts = []
        self._script = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "link" and a.get("rel", "").lower() == "canonical":
            self.canonical = a.get("href", "")
        if tag == "script" and (a.get("type") in {"application/json", "application/ld+json"} or a.get("id") in {"__PWS_DATA__", "__NEXT_DATA__"}):
            self._script = []
        if tag == "meta":
            name = a.get("property") or a.get("name")
            if name and a.get("content"):
                self.meta.setdefault(name.lower(), a["content"])

    def handle_data(self, data):
        if self._script is not None:
            self._script.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self._script is not None:
            try:
                self.scripts.append(json.loads("".join(self._script)))
            except (ValueError, RecursionError):
                pass
            self._script = None


def pinterest_video(page, url, max_bytes):
    """Find direct public MP4s for the requested pin, never unrelated recommended pins."""
    pin_id = None
    for candidate in (url, page.canonical, page.meta.get("og:url", "")):
        if accepted_url(candidate):
            match = re.search(r"/pin/(?:[^/]*--)?(\d+)(?:/|$)", urlsplit(candidate).path)
            if match:
                pin_id = match.group(1)
                break
    if not pin_id:
        return None, False
    stack = list(page.scripts)
    seen_video = False
    image_candidate = None
    for _ in range(30000):
        if not stack:
            break
        obj = stack.pop()
        if isinstance(obj, list):
            stack.extend(obj)
            continue
        if not isinstance(obj, dict):
            continue
        matching = str(obj.get("id") or obj.get("pin_id") or "") == pin_id
        if matching:
            videos = [obj.get(k) for k in ("videos", "video", "video_list", "videoList", "story_pin_data", "storyPinData") if obj.get(k)]
            video_nodes = list(videos)
            if obj.get("videos") or obj.get("video") or obj.get("video_list") or obj.get("videoList"):
                seen_video = True
            choices = []
            for _ in range(5000):
                if not video_nodes:
                    break
                entry = video_nodes.pop()
                if isinstance(entry, list):
                    video_nodes.extend(entry)
                if not isinstance(entry, dict):
                    continue
                if any(key in entry for key in ("video_list", "videoList", "video")):
                    seen_video = True
                video_nodes.extend(entry.values())
                link = entry.get("url") or entry.get("contentUrl") or entry.get("src")
                if not accepted_url(link) or not urlsplit(link).path.lower().endswith((".mp4", ".m3u8")):
                    continue
                try:
                    size = int(entry.get("filesize") or entry.get("size") or 0)
                    height = min(1080, int(entry.get("height") or 0))
                except (TypeError, ValueError):
                    continue
                if size > max_bytes:
                    continue
                direct = urlsplit(link).path.lower().endswith(".mp4")
                choices.append((direct, height, link))
            details = {"title": str(obj.get("title") or page.meta.get("og:title", ""))[:300],
                       "caption": str(obj.get("description") or page.meta.get("og:description", ""))[:1000],
                       "creator": creator_name(obj), "thumbnail": None, "headers": {"Referer": url}, "preview_only": False}
            if choices:
                direct, _, link = max(choices)
                return {**details, "url": link, "type": "video", "ext": "mp4", "quality": "original",
                        "transport": "direct" if direct else "hls", "audio_available": True}, True
            images = obj.get("images")
            if isinstance(images, dict) and isinstance(images.get("orig"), dict):
                link = images["orig"].get("url")
                ext = urlsplit(link).path.rsplit(".", 1)[-1].lower() if accepted_url(link) else ""
                if ext in IMAGE:
                    image_candidate = {**details, "url": link, "type": "image", "ext": ext, "quality": "original", "transport": "direct", "audio_available": False}
        stack.extend(obj.values())
    return (None if seen_video else image_candidate), seen_video


def hls_attributes(line):
    return {key: value.strip('"') for key, value in re.findall(r'([A-Z0-9-]+)=("[^"\r\n]*"|[^,\r\n]*)', line)}


def parse_hls(text, base):
    """Read only clear, finite public HLS. Return variants or validated segment URLs."""
    lines = [line.strip() for line in text.lstrip("\ufeff").splitlines() if line.strip()]
    if not lines or lines[0] != "#EXTM3U" or len(lines) > 3000:
        raise MediaError("Invalid public HLS playlist.")
    variants, segments, audio = [], [], {}
    init = None
    pending_variant = None
    for line in lines[1:]:
        if line.startswith(("#EXT-X-KEY:", "#EXT-X-SESSION-KEY:")):
            if hls_attributes(line).get("METHOD") != "NONE":
                raise MediaError("Encrypted or protected streams are not supported.")
        elif line.startswith("#EXT-X-BYTERANGE"):
            raise MediaError("Byte-range playlists are not supported.")
        elif line.startswith("#EXT-X-MEDIA:"):
            attrs = hls_attributes(line)
            if attrs.get("TYPE") == "AUDIO" and attrs.get("GROUP-ID") and attrs.get("URI"):
                group = attrs["GROUP-ID"]
                target = urljoin(base, attrs["URI"])
                if not accepted_url(target):
                    raise MediaError("Unsupported audio stream host.")
                if group not in audio or attrs.get("DEFAULT") == "YES":
                    audio[group] = target
        elif line.startswith("#EXT-X-STREAM-INF:"):
            pending_variant = hls_attributes(line)
        elif line.startswith("#EXT-X-MAP:"):
            attrs = hls_attributes(line)
            if attrs.get("BYTERANGE") or not attrs.get("URI"):
                raise MediaError("Unsupported stream initialization.")
            target = urljoin(base, attrs["URI"])
            if not accepted_url(target) or (init is not None and target != init):
                raise MediaError("Unsupported stream initialization.")
            init = target
        elif line.startswith("#EXT-X-DISCONTINUITY"):
            raise MediaError("Discontinuous playlists are not supported.")
        elif not line.startswith("#"):
            target = urljoin(base, line)
            if not accepted_url(target):
                raise MediaError("Unsupported stream host.")
            if pending_variant is not None:
                try:
                    bandwidth = int(pending_variant.get("BANDWIDTH", 0))
                    height = int(pending_variant.get("RESOLUTION", "0x0").split("x")[-1])
                except ValueError:
                    bandwidth, height = 0, 0
                variants.append((height, bandwidth, target, pending_variant.get("AUDIO")))
                pending_variant = None
            else:
                segments.append(target)
    if variants:
        # Prefer <=720p; cap bandwidth to fit the Telegram upload limit.
        variants.sort(key=lambda v: (v[0] <= 720, min(v[0], 720), -v[1]), reverse=True)
        height, bandwidth, uri, group = variants[0]
        return {"variant": uri, "audio": audio.get(group)}
    if "#EXT-X-ENDLIST" not in lines or not segments or len(segments) > 180:
        raise MediaError("Live, incomplete or oversized playlists are not supported.")
    return {"parts": ([init] if init else []) + segments}


class MediaService:
    def __init__(self, proxy, cfg):
        self.proxy = proxy
        self.max_bytes = cfg.max_mb * 1024**2
        self.slots = asyncio.Semaphore(cfg.worker_count)
        self.http = httpx.AsyncClient(proxy=proxy, trust_env=False, timeout=20, follow_redirects=False,
                                      headers={"User-Agent": UA})

    async def close(self):
        await self.http.aclose()

    async def _get(self, url, headers=None, max_bytes=2 * 1024**2, target=None, allowed_types=None, return_url=False):
        # Resolve and validate every redirect; actual DNS/IP enforcement is in SafeProxy.
        for _ in range(5):
            if not accepted_url(url):
                raise MediaError("Unsupported media host.")
            async with self.http.stream("GET", url, headers=headers or {}) as res:
                if res.is_redirect:
                    if not res.headers.get("location"):
                        raise MediaError("Invalid redirect.")
                    url = urljoin(url, res.headers["location"])
                    continue
                if res.status_code != 200:
                    raise MediaError("Public media is unavailable.")
                ctype = res.headers.get("content-type", "").split(";")[0].lower()
                if allowed_types and not any(ctype.startswith(t) for t in allowed_types):
                    raise MediaError("Not a downloadable media file.")
                try:
                    if int(res.headers.get("content-length", "0")) > max_bytes:
                        raise MediaError("File exceeds size limit.")
                except ValueError:
                    raise MediaError("Invalid file size.") from None
                size, buf = 0, bytearray()
                file = target.open("wb") if target else None
                try:
                    async for chunk in res.aiter_bytes(65536):
                        size += len(chunk)
                        if size > max_bytes:
                            raise MediaError("File exceeds size limit.")
                        if file:
                            file.write(chunk)
                        else:
                            buf.extend(chunk)
                finally:
                    if file:
                        file.close()
                if not size:
                    raise MediaError("Empty media.")
                return (bytes(buf), url) if return_url else bytes(buf)
        raise MediaError("Too many redirects.")

    async def og(self, url, platform, html=None):
        if html is None:
            html = await self._get(url, max_bytes=6*1024**2 if platform == "pinterest" else 2*1024**2, allowed_types=("text/html",))
        p = OpenGraph()
        p.feed(html.decode("utf-8", "replace"))
        m = p.meta
        video = m.get("og:video:secure_url") or m.get("og:video:url") or m.get("og:video")
        pic = m.get("og:image:secure_url") or m.get("og:image")
        pin_item, pin_video = pinterest_video(p, url, self.max_bytes) if platform == "pinterest" else (None, False)
        if pin_item and pin_item["type"] == "video":
            pin_item["thumbnail"] = pic if accepted_url(pic) else None
            return [pin_item]
        # Embedded players aren't direct video files. Image metadata is explicitly a preview.
        if accepted_url(video) and (m.get("og:video:type") == "video/mp4" or ".mp4" in video.split("?")[0]):
            link, kind, ext, preview = video, "video", "mp4", False
        elif accepted_url(video) and urlsplit(video).path.lower().endswith(".m3u8"):
            link, kind, ext, preview = video, "video", "mp4", False
        elif pin_video or m.get("og:type", "").startswith("video") or video:
            raise MediaError("This video is not available as a public MP4.")
        elif pin_item:
            pin_item["thumbnail"] = pic if accepted_url(pic) else None
            return [pin_item]
        elif platform == "pinterest":
            raise MediaError("Pinterest exposed a preview only, not a verified video or original photo.")
        elif accepted_url(pic) and platform in {"instagram", "pinterest", "picsart", "facebook", "tiktok"}:
            link, kind, ext, preview = pic, "image", "jpg", True
        else:
            raise MediaError("No publicly downloadable media found.")
        return [{"url": link, "type": kind, "ext": ext, "quality": "preview" if preview else "original",
                 "transport": "hls" if urlsplit(link).path.lower().endswith(".m3u8") else "direct",
                 "title": m.get("og:title", "")[:300], "caption": m.get("og:description", "")[:1000],
                 "creator": m.get("article:author", "")[:120] if not m.get("article:author", "").startswith("http") else "",
                 "audio_available": kind == "video",
                 "thumbnail": pic if accepted_url(pic) else None, "headers": {"Referer": url},
                 "preview_only": preview}]

    async def extract(self, url):
        platform = check_url(url)
        async with self.slots, asyncio.timeout(65):
            items = []
            html = None
            if platform == "pinterest" and urlsplit(url).hostname == "pin.it":
                try:
                    html, final_url = await self._get(url, max_bytes=6*1024**2, allowed_types=("text/html",), return_url=True)
                    if check_url(final_url) == "pinterest":
                        url = final_url
                except (MediaError, httpx.HTTPError, ValueError, TimeoutError):
                    pass
            try:
                # No login cookies or arbitrary config. Network traffic uses the restricted proxy.
                # The extractor has no access to the bot or API credentials via its environment.
                env = {k: v for k, v in os.environ.items() if k in {"PATH", "HOME", "LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR", "TMPDIR", "SYSTEMROOT"}}
                env.update({"HTTP_PROXY": self.proxy, "HTTPS_PROXY": self.proxy,
                       "ALL_PROXY": self.proxy, "NO_PROXY": "", "http_proxy": self.proxy,
                       "https_proxy": self.proxy, "all_proxy": self.proxy, "no_proxy": ""})
                raw = await run_process(
                    sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-plugin-dirs",
                    "--no-cache-dir", "--proxy", self.proxy, "--no-warnings", "--no-progress",
                    "--dump-single-json", "--skip-download", "--playlist-end", str(MAX_ITEMS),
                    "--socket-timeout", "10", "--retries", "0", "--extractor-retries", "0",
                    "--", url, timeout=40, env=env)
                items = normalize(json.loads(raw), self.max_bytes, platform=platform)
            except (MediaError, ValueError, OSError, TimeoutError):
                pass
            # An extractor may return a poster for a video pin. Inspect the public post
            # too, and replace the poster if real video metadata is available.
            if not items or (platform == "pinterest" and all(item["type"] == "image" for item in items)):
                try:
                    public_items = await self.og(url, platform, html=html)
                    if not items or platform == "pinterest" or any(item["type"] == "video" for item in public_items):
                        items = public_items
                except (MediaError, httpx.HTTPError, ValueError, TimeoutError) as exc:
                    if not items or platform == "pinterest":
                        raise MediaError("No verified downloadable video or original photo. The post may be restricted or the site may expose only a preview.") from exc
            return {"success": True, "platform": platform, "items": items}

    async def hls_parts(self, url, headers, depth=0):
        if depth > 2:
            raise MediaError("Too many nested playlists.")
        raw, final_url = await self._get(url, headers=headers, max_bytes=512*1024, return_url=True)
        data = parse_hls(raw.decode("utf-8", "replace"), final_url)
        if "parts" in data:
            return data["parts"], None
        main, nested_audio = await self.hls_parts(data["variant"], headers, depth+1)
        audio = nested_audio
        if data.get("audio"):
            audio, _ = await self.hls_parts(data["audio"], headers, depth+1)
        return main, audio

    async def download_hls(self, item, path):
        """Fetch bounded verified segments through the proxy; FFmpeg only sees local files."""
        main, audio = await self.hls_parts(item["url"], item["headers"])
        remaining = self.max_bytes
        video_path = path.with_name(path.stem + ".video-stream")
        audio_path = path.with_name(path.stem + ".audio-stream")
        try:
            for parts, dest in ((main, video_path), (audio, audio_path)):
                if not parts:
                    continue
                with dest.open("wb") as output:
                    for part in parts:
                        if remaining <= 0:
                            raise MediaError("Video exceeds Telegram file limit.")
                        blob = await self._get(part, headers=item["headers"], max_bytes=remaining,
                                               allowed_types=("video/", "audio/", "application/octet-stream", "application/mp4", "binary/octet-stream"))
                        output.write(blob)
                        remaining -= len(blob)
            args = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-protocol_whitelist", "file,pipe", "-i", str(video_path)]
            if audio:
                args += ["-protocol_whitelist", "file,pipe", "-i", str(audio_path), "-map", "0:v:0", "-map", "1:a:0"]
            else:
                args += ["-map", "0:v:0", "-map", "0:a:0?"]
            args += ["-c", "copy", "-movflags", "+faststart", "-y", str(path)]
            await run_process(*args, timeout=35)
            if not path.exists() or not 0 < path.stat().st_size <= self.max_bytes:
                raise MediaError("Video exceeds Telegram file limit or is unavailable.")
        finally:
            video_path.unlink(missing_ok=True)
            audio_path.unlink(missing_ok=True)

    async def download(self, item, path: Path):
        async with self.slots, asyncio.timeout(90):
            if item.get("transport") == "hls":
                await self.download_hls(item, path)
                return
            allowed = ("video/", "application/octet-stream") if item["type"] == "video" else ("image/", "application/octet-stream")
            await self._get(item["url"], headers=item["headers"], max_bytes=self.max_bytes,
                            target=path, allowed_types=allowed)


async def extract_audio(source, target, *, snippet=False, max_bytes=45*1024**2):
    args = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
            "-protocol_whitelist", "file,pipe", "-i", str(source), "-vn"]
    if snippet:
        args += ["-t", "12"]
    args += ["-c:a", "libmp3lame", "-b:a", "128k", "-fs", str(max_bytes), "-y", str(target)]
    await run_process(*args, timeout=45)
    if not target.exists() or not 0 < target.stat().st_size <= max_bytes:
        raise MediaError("No usable audio or audio exceeds the size limit.")
