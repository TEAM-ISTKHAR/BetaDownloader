import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Config:
    bot_token: str = ""
    api_key: str = ""
    update_channel: str = "@betabot_hub"
    support_channel: str = "@betabot_support"
    owner_id: int = 0
    logger_id: int = 0
    audd_token: str = ""
    max_mb: int = 45
    worker_count: int = 3

    @classmethod
    def from_env(cls):
        c = cls(
            bot_token=os.getenv("BOT_TOKEN", "").strip(),
            api_key=os.getenv("API_KEY", "").strip(),
            update_channel=os.getenv("UPDATE_CHANNEL", "@betabot_hub").strip(),
            support_channel=os.getenv("SUPPORT_CHANNEL", "@betabot_support").strip(),
            owner_id=int(os.getenv("OWNER_ID", "0")),
            logger_id=int(os.getenv("LOGGER_ID", "0")),
            audd_token=os.getenv("AUDD_API_TOKEN", "").strip(),
            max_mb=int(os.getenv("MAX_FILE_MB", "45")),
            worker_count=int(os.getenv("MAX_CONCURRENT_JOBS", "3")),
        )
        if len(c.api_key) < 24:
            raise RuntimeError("Set API_KEY to a random secret of at least 24 characters.")
        if not 1 <= c.max_mb <= 45 or not 1 <= c.worker_count <= 8:
            raise RuntimeError("MAX_FILE_MB must be 1–45 and MAX_CONCURRENT_JOBS 1–8.")
        for ch in (c.update_channel, c.support_channel):
            if not ch.startswith("@") or not ch[1:].replace("_", "").isalnum():
                raise RuntimeError("Use public @channel usernames for both join channels.")
        return c

    @property
    def channels(self):
        return list(dict.fromkeys((self.update_channel, self.support_channel)))
