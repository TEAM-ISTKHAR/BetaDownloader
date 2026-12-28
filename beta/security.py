"""Validate URLs and constrain untrusted media requests to public platform hosts."""
import asyncio
import ipaddress
import re
import socket
from urllib.parse import urlsplit

PLATFORMS = {
    "instagram": ("instagram.com",),
    "facebook": ("facebook.com", "fb.watch"),
    "tiktok": ("tiktok.com",),
    "pinterest": ("pinterest.com", "pin.it"),
    "picsart": ("picsart.com",),
}
CDNS = (
    "cdninstagram.com", "fbcdn.net", "fbsbx.com", "facebook.net",
    "tiktokcdn.com", "tiktokcdn-us.com", "tiktokcdn-eu.com", "tiktokv.com",
    "tiktokv.us", "byteoversea.com", "ibytedtos.com", "muscdn.com", "byteimg.com",
    "pinimg.com", "picsartcdn.com", "picsartphoto.com",
)
ALL_DOMAINS = tuple(d for ds in PLATFORMS.values() for d in ds) + CDNS


def matches(host, domains):
    return any(host == d or host.endswith("." + d) for d in domains)


def check_url(url, *, media=False):
    if not isinstance(url, str) or len(url) > 4096 or re.search(r"[\x00-\x20\\]", url):
        raise ValueError("Invalid URL")
    try:
        u = urlsplit(url)
        host = (u.hostname or "").lower().rstrip(".")
        if u.scheme != "https" or u.username or u.password or u.port not in (None, 443):
            raise ValueError
    except ValueError:
        raise ValueError("Use a public HTTPS link") from None
    for platform, domains in PLATFORMS.items():
        if matches(host, domains):
            return platform
    if media and matches(host, CDNS):
        return "media"
    raise ValueError("Unsupported website. YouTube is not supported.")


def public_ip(ip):
    a = ipaddress.ip_address(ip)
    return a.is_global and not a.is_multicast and not a.is_reserved and not getattr(a, "ipv4_mapped", None)


class SafeProxy:
    """Loopback HTTPS CONNECT proxy. DNS resolution is checked and pinned before connecting."""
    def __init__(self):
        self.server = None
        self.slots = asyncio.Semaphore(32)

    async def start(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0, limit=16384)
        return f"http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"

    async def close(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()

    async def handle(self, reader, writer):
        remote = None
        established = False
        try:
            async with asyncio.timeout(95), self.slots:
                line = (await reader.readuntil(b"\r\n\r\n")).split(b"\r\n", 1)[0].decode("ascii")
                method, target, _ = line.split()
                host, port = target.rsplit(":", 1)
                host = host.lower().rstrip(".")
                if method != "CONNECT" or port != "443" or not matches(host, ALL_DOMAINS):
                    raise ValueError("Denied host")
                loop = asyncio.get_running_loop()
                records = await asyncio.wait_for(loop.getaddrinfo(host, 443, type=socket.SOCK_STREAM), 8)
                ips = list(dict.fromkeys(r[4][0] for r in records))
                if not ips or not all(public_ip(ip) for ip in ips):
                    raise ValueError("Denied address")
                for ip in ips:
                    try:
                        upstream, remote = await asyncio.wait_for(asyncio.open_connection(ip, 443), 5)
                        break
                    except OSError:
                        continue
                else:
                    raise OSError("No endpoint")
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                established = True

                async def copy(src, dst):
                    while chunk := await asyncio.wait_for(src.read(65536), 30):
                        dst.write(chunk)
                        await dst.drain()

                tasks = [asyncio.create_task(copy(reader, remote)), asyncio.create_task(copy(upstream, writer))]
                try:
                    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        except (Exception, asyncio.CancelledError):
            if not established:
                try:
                    writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                    await writer.drain()
                except Exception:
                    pass
        finally:
            for w in (remote, writer):
                if w:
                    w.close()
                    try:
                        await w.wait_closed()
                    except Exception:
                        pass
