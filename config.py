"""Настройки навыка через pydantic-settings (.env)."""
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Каналы: "алиас:юзернейм" через запятую. Первый — канал по умолчанию.
    # Пример: CHANNELS=питер:piter360g,мэш:breakingmash,дуров:durov
    channels: str = ""
    tg_channel: str = ""               # legacy: одиночный канал (фолбэк, если CHANNELS пуст)

    cache_ttl_seconds: int = 300       # время жизни кэша одного канала
    answer_char_budget: int = 1000     # бюджет финального ответа Алисы (лимит платформы 1024)
    port: int = 8000
    http_timeout: float = 2.5          # таймаут запроса к t.me (лимит Алисы 3 сек)

    # Пагинация / глубина истории
    max_fetch_posts: int = 300         # сколько постов докачивать в фоне (потолок истории)
    max_pages: int = 40                # предохранитель на число страниц ?before=

    def channel_map(self) -> dict[str, str]:
        """alias(lower) -> username. Сохраняет порядок (первый = дефолт)."""
        result: dict[str, str] = {}
        for part in self.channels.split(","):
            part = part.strip()
            if not part:
                continue
            alias, _, uname = part.partition(":")
            uname = (uname or alias).strip().lstrip("@")
            alias = alias.strip().lower()
            if uname:
                result[alias] = uname
        if not result and self.tg_channel:
            result[self.tg_channel.strip().lower()] = self.tg_channel.strip().lstrip("@")
        return result

    def default_channel(self) -> str:
        m = self.channel_map()
        return next(iter(m.values())) if m else "durov"


settings = Settings()
