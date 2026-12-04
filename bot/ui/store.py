"""In-memory хранилище выбранных книг между callback'ами.

Telegram ограничивает ``callback_data`` 64 байтами, поэтому туда нельзя
положить список id книг. Вместо этого мы кладём выбранные книги в словарь с
коротким токеном, а в callback передаём только токен и режим скачивания.

Токен описывает **экран целиком**: список книг, заголовок, размер страницы и
текущую страницу. Этого достаточно, чтобы по кнопке «▶» перерисовать
следующую страницу, не повторяя поиск.

Реализация — один словарь + монотонный счётчик + TTL-прореживание при записи.
Потокобезопасность не нужна: aiogram обрабатывает апдейты в одном event loop.
"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, field
from math import ceil

from bot.models import Book, SearchKind

__all__ = ["Selection", "SelectionStore"]

# Сколько секунд живёт невостребованная выборка.
_TTL = 60 * 60

# Размер страницы по умолчанию (совпадает с formatting.DEFAULT_PAGE_SIZE).
_DEFAULT_PAGE_SIZE = 30


@dataclass(slots=True)
class Selection:
    """Выбранные книги + контекст, откуда они взялись, + текущая страница."""

    books: list[Book] = field(default_factory=list)
    kind: SearchKind = SearchKind.UNKNOWN
    title: str = ""
    series: str | None = None
    # Заголовок экрана (сырой текст: рендер сам экранирует HTML).
    header: str = ""
    page: int = 1
    page_size: int = _DEFAULT_PAGE_SIZE
    # Название серии, по которой сейчас отфильтрован список (None — все книги).
    series_filter: str | None = None
    created_at: float = field(default_factory=time.monotonic)

    def series_names(self) -> list[str]:
        """Серии выборки в порядке появления — по индексу работает фильтр."""
        seen: list[str] = []
        for book in self.books:
            name = book.series_name
            if name and name not in seen:
                seen.append(name)
        return seen

    def visible_books(self) -> list[Book]:
        """Книги с учётом фильтра по серии — ровно то, что видит пользователь."""
        if not self.series_filter:
            return list(self.books)
        return [book for book in self.books if book.series_name == self.series_filter]

    def total_pages(self) -> int:
        return max(1, ceil(len(self.visible_books()) / max(1, self.page_size)))

    def page_books(self) -> list[Book]:
        """Книги текущей страницы — ровно то, что видит пользователь."""
        books = self.visible_books()
        size = max(1, self.page_size)
        start = (max(1, self.page) - 1) * size
        return books[start : start + size]

    def expired(self, now: float) -> bool:
        return now - self.created_at > _TTL


class SelectionStore:
    """Хранилище «токен → Selection» с авто-очисткой просроченных записей."""

    def __init__(self, *, max_entries: int = 2000, ttl: float = _TTL) -> None:
        self._data: dict[str, Selection] = {}
        self._max = max_entries
        self._ttl = ttl

    def put(self, selection: Selection) -> str:
        """Кладёт выборку и возвращает токен для callback."""
        self._evict()
        token = secrets.token_urlsafe(9)  # ~12 символов, влезает в callback
        self._data[token] = selection
        return token

    def get(self, token: str) -> Selection | None:
        selection = self._data.get(token)
        if selection is None:
            return None
        if selection.expired(time.monotonic()):
            self._data.pop(token, None)
            return None
        return selection

    def _evict(self) -> None:
        now = time.monotonic()
        expired = [t for t, s in self._data.items() if now - s.created_at > self._ttl]
        for token in expired:
            self._data.pop(token, None)
        while len(self._data) >= self._max:
            # Удаляем самую старую запись (по времени создания).
            oldest = min(self._data, key=lambda t: self._data[t].created_at)
            self._data.pop(oldest, None)

    def __len__(self) -> int:
        return len(self._data)
