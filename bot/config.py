"""Конфигурация приложения (12-factor: всё из переменных окружения).

Значения по умолчанию подобраны так, чтобы бот запускался локально без .env
(кроме BOT_TOKEN) и был готов к docker-деплою.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Annotated

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

__all__ = ["Settings", "get_settings"]


class Settings(BaseSettings):
    """Настройки бота. Читаются из окружения и/или .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- Telegram ---
    bot_token: SecretStr = Field(default=SecretStr(""), alias="BOT_TOKEN")
    # NoDecode: список приходит из окружения строкой «1,2,3», а не JSON, и
    # разбирается валидатором _split_csv ниже. Без NoDecode pydantic-settings
    # сначала пытается вызвать json.loads на значении и падает ещё до валидатора.
    admin_ids: Annotated[list[int], NoDecode] = Field(
        default_factory=list, alias="ADMIN_IDS"
    )

    # --- Флибуста ---
    # Основное зеркало: с него идут поиск (/booksearch) и страницы /a /s /b.
    flibusta_base_url: str = Field("https://flibusta.is", alias="FLIBUSTA_BASE_URL")
    # Запасные зеркала для поиска и страниц. flibusta.site — полноценное
    # зеркало с той же разметкой, что и flibusta.is; flibusta.club осталась
    # на старой разметке и умеет искать только авторов, поэтому в список по
    # умолчанию не входит (её можно добавить вручную, но поиск книг и серий
    # на ней работать не будет).
    flibusta_mirrors: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["https://flibusta.site"],
        alias="FLIBUSTA_MIRRORS",
    )
    # Флибуста болезненно относится к нагрузке: держим паузу между запросами.
    rate_limit_interval: float = Field(2.0, alias="RATE_LIMIT_INTERVAL")
    # Хост для скачивания файлов (fb2). Отдельно от flibusta_base_url: раздача
    # файлов исторически живёт на flibusta.site, а поиск — на flibusta.is.
    flibusta_download_host: str = Field(
        "https://flibusta.site", alias="FLIBUSTA_DOWNLOAD_HOST"
    )
    request_timeout: float = Field(30.0, alias="REQUEST_TIMEOUT")
    download_timeout: float = Field(120.0, alias="DOWNLOAD_TIMEOUT")
    request_retries: int = Field(3, alias="REQUEST_RETRIES")
    # Флибуста отдаёт 429 всем User-Agent, в которых есть «bot» (проверено:
    # FlibustaBooksBot/1.0 и даже «Chrome … MyBot/1.0» получают 429, а тот же
    # Chrome без «bot» — 200). Поэтому UA должен выглядеть как браузерный.
    user_agent: str = Field(
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0 Safari/537.36",
        alias="USER_AGENT",
    )
    proxy: str | None = Field(None, alias="PROXY_URL")

    # --- Ограничения ---
    max_epub_mb: int = Field(50, alias="MAX_EPUB_MB")
    # Сколько книг максимум держим в одной выборке (защита от «автора с 5000
    # книг»); список листается страницами, поэтому значение с запасом.
    max_books_per_request: int = Field(1000, alias="MAX_BOOKS_PER_REQUEST")
    # Сколько книг на одной странице списка (кнопки «◀ 1/30 ▶»).
    books_per_page: int = Field(30, alias="BOOKS_PER_PAGE")
    max_merge_books: int = Field(30, alias="MAX_MERGE_BOOKS")
    max_search_pages: int = Field(3, alias="MAX_SEARCH_PAGES")

    # --- Кэш ---
    cache_ttl: int = Field(900, alias="CACHE_TTL")
    cache_max_entries: int = Field(512, alias="CACHE_MAX_ENTRIES")

    # --- Прочее ---
    log_level: str = Field("INFO", alias="LOG_LEVEL")
    log_json: bool = Field(False, alias="LOG_JSON")
    tmp_dir: Path = Field(Path("/tmp/books-bot"), alias="TMP_DIR")
    concurrency: int = Field(4, alias="CONCURRENCY")

    @field_validator("flibusta_mirrors", "admin_ids", mode="before")
    @classmethod
    def _split_csv(cls, value: object) -> object:
        """Разрешает задавать списки как "a,b,c" или JSON-массив."""
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return []
            if raw.startswith("["):
                import json

                return json.loads(raw)
            return [part.strip() for part in raw.split(",") if part.strip()]
        return value

    @field_validator("flibusta_base_url")
    @classmethod
    def _strip_slash(cls, value: str) -> str:
        return value.rstrip("/")

    @property
    def max_epub_bytes(self) -> int:
        return self.max_epub_mb * 1024 * 1024

    def all_mirrors(self) -> list[str]:
        """Основное зеркало + запасные, без дублей, в порядке приоритета."""
        ordered = [self.flibusta_base_url, *self.flibusta_mirrors]
        seen: set[str] = set()
        result: list[str] = []
        for url in ordered:
            url = url.rstrip("/")
            if url and url not in seen:
                seen.add(url)
                result.append(url)
        return result


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Синглтон настроек (кэшируется на процесс)."""
    return Settings()  # type: ignore[call-arg]
