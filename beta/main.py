import asyncio
import hmac
import logging
import os
import time
from collections import deque
from contextlib import asynccontextmanager
from fastapi import FastAPI, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field
from .bot import DownloaderBot
from .config import Config
from .media import MediaService, MediaError
from .security import SafeProxy, PLATFORMS, check_url

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


async def metadata_probe(service, url):
    """Optional operator-provided public URL check. Metadata only; no media download."""
    log = logging.getLogger("beta.probe")
    try:
        platform = check_url(url)
        result = await service.extract(url)
        kinds = ", ".join(f"{item.get('type', 'unknown')}:{item.get('transport', 'direct')}" for item in result["items"])
        log.info("Public metadata probe %s: %s", platform, kinds)
    except (MediaError, ValueError, TimeoutError) as exc:
        log.warning("Public metadata probe unavailable (%s)", type(exc).__name__)
    except Exception as exc:
        log.warning("Public metadata probe failed (%s)", type(exc).__name__)


def create_app(config=None, media_override=None, bot_override=None):
    @asynccontextmanager
    async def lifespan(app):
        cfg = config or Config.from_env()
        app.state.cfg = cfg
        proxy = SafeProxy()
        service = media_override or MediaService(await proxy.start(), cfg)
        app.state.media = service
        app.state.calls = deque()
        app.state.inflight = 0
        bot = bot_override or (DownloaderBot(cfg, service) if cfg.bot_token else None)
        task = asyncio.create_task(bot.run()) if bot else None
        probe_url = os.getenv("BETA_METADATA_PROBE_URL", "").strip()
        probe_task = asyncio.create_task(metadata_probe(service, probe_url)) if probe_url else None
        app.state.bot = bot
        try:
            yield
        finally:
            if probe_task:
                probe_task.cancel()
                await asyncio.gather(probe_task, return_exceptions=True)
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await bot.tg.close()
            await service.close()
            await proxy.close()

    app = FastAPI(title="Beta Downloader API", version="1.0.0", lifespan=lifespan,
                  description="Public, permitted media only. No YouTube or private access bypass.")

    @app.get("/")
    async def home():
        return {"name": "Beta Downloader", "docs": "/docs", "health": "/health",
                "platforms": list(PLATFORMS)}

    @app.get("/health")
    async def health(request: Request):
        bot = request.app.state.bot
        return {"status": "ok", "bot": "disabled" if bot is None else
                ("polling" if bot.last_success and time.monotonic() - bot.last_success < 90 else "connecting")}

    class Input(BaseModel):
        url: str = Field(min_length=12, max_length=4096)

    async def handle(request, url, provided):
        state = request.app.state
        if not provided or not hmac.compare_digest(provided.encode(), state.cfg.api_key.encode()):
            raise HTTPException(401, "Invalid or missing X-API-Key")
        try:
            check_url(url)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        now = time.monotonic()
        while state.calls and state.calls[0] < now - 60:
            state.calls.popleft()
        if len(state.calls) >= 30 or state.inflight >= state.cfg.worker_count * 2:
            raise HTTPException(429, "Busy or rate limited. Retry later.", headers={"Retry-After": "10"})
        state.calls.append(now)
        state.inflight += 1
        try:
            return await state.media.extract(url)
        except MediaError as exc:
            raise HTTPException(422, str(exc)) from None
        except TimeoutError:
            raise HTTPException(504, "Extractor timed out") from None
        finally:
            state.inflight -= 1

    @app.get("/api/download")
    async def get_download(request: Request, url: str = Query(min_length=12, max_length=4096),
                           x_api_key: str | None = Header(default=None)):
        return await handle(request, url, x_api_key)

    @app.post("/api/download")
    async def post_download(request: Request, body: Input, x_api_key: str | None = Header(default=None)):
        return await handle(request, body.url, x_api_key)

    return app


app = create_app()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")), access_log=False)
