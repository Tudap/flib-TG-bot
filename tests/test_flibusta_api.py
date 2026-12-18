"""Тесты HTTP-слоя: перебор зеркал и общий поиск одним запросом."""

from __future__ import annotations

import httpx
import pytest

from bot.config import Settings
from bot.flibusta.flibusta_api import FlibustaAPI, FlibustaError


class _Response:
    def __init__(self, status_code: int = 200, text: str = "", headers=None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}


class _FakeClient:
    """Мини-клиент httpx: записывает URL и отдаёт заранее заданный ответ."""

    def __init__(self, handler):
        self._handler = handler
        self.urls: list[str] = []

    async def get(self, url: str, *, timeout=None):
        self.urls.append(url)
        result = self._handler(url)
        if isinstance(result, BaseException):
            raise result
        return result


def _settings(**overrides) -> Settings:
    values = {
        "BOT_TOKEN": "test",
        "FLIBUSTA_BASE_URL": "https://down.example",
        "FLIBUSTA_MIRRORS": ["https://up.example"],
        # В тестах не ждём паузы между запросами.
        "RATE_LIMIT_INTERVAL": 0.0,
        "REQUEST_RETRIES": 2,
        "REQUEST_TIMEOUT": 1.0,
    }
    values.update(overrides)
    return Settings(**values)


def _api(handler, **overrides) -> FlibustaAPI:
    api = FlibustaAPI(_settings(**overrides))
    api._client = _FakeClient(handler)  # type: ignore[assignment]
    return api


@pytest.mark.asyncio
async def test_get_fails_over_to_mirror_and_remembers_it():
    api = _api(
        lambda url: (
            httpx.ConnectTimeout("timed out")
            if url.startswith("https://down.example")
            else _Response(text="ok")
        )
    )

    html = await api._get("booksearch?ask=x")

    assert html == "ok"
    assert api._active_mirror == "https://up.example"
    assert api._client.urls == [
        "https://down.example/booksearch?ask=x",
        "https://up.example/booksearch?ask=x",
    ]

    # Следующий запрос идёт сразу на рабочее зеркало, даже не пробуя упавшее.
    api._client.urls.clear()
    assert await api._get("a/1") == "ok"
    assert api._client.urls == ["https://up.example/a/1"]


@pytest.mark.asyncio
async def test_get_raises_when_all_mirrors_are_unreachable():
    api = _api(lambda url: httpx.ConnectTimeout("timed out"))

    with pytest.raises(FlibustaError) as excinfo:
        await api._get("booksearch?ask=x")

    message = str(excinfo.value)
    assert "ни с одного зеркала" in message
    assert "down.example" in message and "up.example" in message


@pytest.mark.asyncio
async def test_read_timeout_retries_slow_mirror_after_trying_dead_one():
    """Таймаут чтения — не повод бросать зеркало: под нагрузкой сайт отвечает
    с задержкой, и повторный запрос обычно проходит. А мёртвое зеркало
    (ConnectTimeout) пробуем один раз и идём дальше."""
    attempts = {"slow": 0}

    def handler(url: str):
        if url.startswith("https://down.example"):
            return httpx.ConnectTimeout("dead")
        attempts["slow"] += 1
        if attempts["slow"] == 1:
            return httpx.ReadTimeout("slow")
        return _Response(text="ok")

    api = _api(
        handler,
        FLIBUSTA_BASE_URL="https://up.example",
        FLIBUSTA_MIRRORS=["https://down.example"],
    )

    assert await api._get("a/1") == "ok"
    assert api._client.urls == [
        "https://up.example/a/1",
        "https://down.example/a/1",
        "https://up.example/a/1",
    ]
    assert api._active_mirror == "https://up.example"
    assert not api._mirror_is_down("https://up.example")


@pytest.mark.asyncio
async def test_read_timeout_only_marks_mirror_down_after_all_rounds():
    api = _api(
        lambda url: httpx.ReadTimeout("slow"),
        FLIBUSTA_BASE_URL="https://up.example",
        FLIBUSTA_MIRRORS=[],
        REQUEST_RETRIES=2,
    )

    with pytest.raises(FlibustaError):
        await api._get("a/1")

    # Два раунда — два обращения к одному зеркалу, и только потом cooldown.
    assert len(api._client.urls) == 2
    assert api._mirror_is_down("https://up.example")


@pytest.mark.asyncio
async def test_http_5xx_tries_next_mirror_after_primary_exhausted():
    api = _api(
        lambda url: (
            _Response(status_code=502)
            if url.startswith("https://down.example")
            else _Response(text="ok")
        ),
        REQUEST_RETRIES=1,
    )

    assert await api._get("booksearch?ask=x") == "ok"

    assert api._client.urls == [
        "https://down.example/booksearch?ask=x",
        "https://up.example/booksearch?ask=x",
    ]
    assert api._active_mirror == "https://up.example"


SEARCH_HTML = """
<h3> Найденные писатели (1 - 1 из 1):</h3>
<ul><li><a href="/a/1">Иван Валерьевич <b>Оченков</b></a> (38 книг)</li></ul>
<h3> Найденные серии (1 - 1 из 1):</h3>
<ul><li><a href="/s/5">Воздушные фрегаты</a> (5 книг)</li></ul>
<h3> Найденные книги (1 - 1 из 1):</h3>
<ul><li><a href="/b/7"><b>Оченков</b> и точка</a> - <a href="/a/1">Иван Валерьевич Оченков</a></li></ul>
"""


@pytest.mark.asyncio
async def test_search_all_parses_three_sections_from_one_request():
    api = _api(lambda url: _Response(text=SEARCH_HTML))

    result = await api.search_all("Оченков", authors_limit=20, series_limit=8, books_limit=10)

    # Один HTTP-запрос на весь поиск, без cha/chs/chb.
    assert len(api._client.urls) == 1
    assert "cha=" not in api._client.urls[0]
    assert "chs=" not in api._client.urls[0]
    assert "chb=" not in api._client.urls[0]

    assert [h.author.name for h in result.authors] == ["Иван Валерьевич Оченков"]
    assert [h.name for h in result.series] == ["Воздушные фрегаты"]
    assert [book.title for book in result.books] == ["Оченков и точка"]
