import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()

@dataclass
class Config:
    bot_token: str = os.getenv("BOT_TOKEN", "")
    allowed_agent_ids: set[int] = None  # type: ignore
    database_path: str = os.getenv("DATABASE_PATH", "./data/support_bot.db")
    # Дополнительно: список имён пользователей агентов (без @)
    allowed_agent_usernames: set[str] = None  # type: ignore

    # Вебхуки
    use_webhook: bool = os.getenv("USE_WEBHOOK", "false").lower() in {"1", "true", "yes"}
    webhook_url: str = os.getenv("WEBHOOK_URL", "")  # например https://example.com/bot/<secret>
    webhook_path: str = os.getenv("WEBHOOK_PATH", "/webhook")  # путь на сервере, если webhook_url не задан целиком
    webhook_secret: str = os.getenv("WEBHOOK_SECRET", "")
    web_host: str = os.getenv("WEB_HOST", "0.0.0.0")
    web_port: int = int(os.getenv("WEB_PORT", "8080"))

    def __post_init__(self):
        ids = os.getenv("ALLOWED_AGENT_IDS", "").strip()
        if ids:
            self.allowed_agent_ids = {int(x) for x in ids.split(",") if x.strip().isdigit() or (x.strip().startswith('-') and x.strip()[1:].isdigit())}
        else:
            self.allowed_agent_ids = set()
        # Имена агентов
        names = os.getenv("ALLOWED_AGENT_USERNAMES", "").strip()
        if names:
            self.allowed_agent_usernames = {x.strip().lstrip('@').lower() for x in names.split(",") if x.strip()}
        else:
            self.allowed_agent_usernames = set()

config = Config()
