"""Доменные модели данных.

Все слои (OPDS-клиент, умный поиск, группировка томов, UI) общаются только
через эти структуры. Они сериализуемы в dict/JSON, потому что кэш поиска и
FSM-состояние aiogram хранят именно словари.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Iterable

__all__ = [
    "SearchKind",
    "Author",
    "Book",
    "SeriesRef",
    "SearchOutcome",
    "IntentScores",
    "VolumeGroup",
    "DownloadPlan",
    "books_to_ids",
    "dedupe_books",
]


class SearchKind(str, Enum):
    """Что именно искал пользователь."""

    AUTHOR = "author"
    TITLE = "title"
    SERIES = "series"
    AMBIGUOUS = "ambiguous"
    UNKNOWN = "unknown"

    @property
    def label(self) -> str:
        return {
            SearchKind.AUTHOR: "автор",
            SearchKind.TITLE: "название книги",
            SearchKind.SERIES: "серия",
            SearchKind.AMBIGUOUS: "неоднозначный запрос",
            SearchKind.UNKNOWN: "ничего не найдено",
        }[self]


@dataclass(slots=True)
class Author:
    """Автор из OPDS-фида (id = числовой id на Флибусте)."""

    id: int | None
    name: str
    books_count: int | None = None
    cover_url: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Author":
        return cls(
            id=data.get("id"),
            name=data.get("name", ""),
            books_count=data.get("books_count"),
            cover_url=data.get("cover_url"),
        )


@dataclass(slots=True)
class Book:
    """Книга (конкретный файл на Флибусте).

    ``id`` — это id книги в URL ``/b/<id>``; он же ключ кэша и callbacks.
    """

    id: int
    title: str
    authors: list[str] = field(default_factory=list)
    author_ids: list[int] = field(default_factory=list)
    series_id: int | None = None
    series_name: str | None = None
    series_number: int | None = None
    year: str | None = None
    lang: str | None = None
    size_kb: int | None = None
    downloads: int | None = None
    annotation: str = ""
    genres: list[str] = field(default_factory=list)
    cover_url: str | None = None
    filename: str | None = None
    has_fb2: bool = False
    has_epub: bool = False
    # True, если форматы реально прочитаны со страницы автора/серии/книги.
    # У результатов /booksearch форматы неизвестны, и «нет fb2» было бы враньём.
    formats_known: bool = False

    # --- удобные свойства ---

    @property
    def authors_line(self) -> str:
        return ", ".join(self.authors) if self.authors else "автор неизвестен"

    @property
    def only_other_formats(self) -> bool:
        """Книга есть на Флибусте, но fb2/epub у неё нет (только djvu/pdf)."""
        return self.formats_known and not self.has_fb2 and not self.has_epub

    @property
    def uid(self) -> str:
        """Строковый ключ для callback_data (Telegram ограничивает 64 байтами)."""
        return str(self.id)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Book":
        known = {f for f in cls.__slots__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass(slots=True)
class SeriesRef:
    """Серия и её книги (уже упорядоченные по номеру в серии)."""

    id: int | None
    name: str
    books: list[Book] = field(default_factory=list)
    author: str | None = None

    @property
    def count(self) -> int:
        return len(self.books)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "author": self.author,
            "books": [b.to_dict() for b in self.books],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SeriesRef":
        return cls(
            id=data.get("id"),
            name=data.get("name", ""),
            author=data.get("author"),
            books=[Book.from_dict(b) for b in data.get("books", [])],
        )


@dataclass(slots=True)
class IntentScores:
    """Диагностика классификатора: почему выбран именно такой тип запроса."""

    author: float = 0.0
    title: float = 0.0
    series: float = 0.0
    notes: list[str] = field(default_factory=list)

    @property
    def best(self) -> SearchKind:
        mapping = {
            SearchKind.AUTHOR: self.author,
            SearchKind.TITLE: self.title,
            SearchKind.SERIES: self.series,
        }
        kind, score = max(mapping.items(), key=lambda kv: kv[1])
        return kind if score > 0 else SearchKind.UNKNOWN

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class SearchOutcome:
    """Результат умного поиска, готовый к показу в UI."""

    kind: SearchKind
    query: str
    authors: list[Author] = field(default_factory=list)
    books: list[Book] = field(default_factory=list)
    series: list[SeriesRef] = field(default_factory=list)
    scores: IntentScores = field(default_factory=IntentScores)
    # Альтернативные трактовки запроса — предлагаются кнопками при неоднозначности.
    alternatives: list[SearchKind] = field(default_factory=list)
    # Текст-пояснение «Понял так: …».
    explanation: str = ""
    from_cache: bool = False

    @property
    def total_books(self) -> int:
        if self.series:
            return sum(s.count for s in self.series)
        return len(self.books)

    def all_books(self) -> list[Book]:
        """Плоский список книг без дублей (по id)."""
        seen: dict[int, Book] = {}
        for book in self.books:
            seen.setdefault(book.id, book)
        for series in self.series:
            for book in series.books:
                seen.setdefault(book.id, book)
        return list(seen.values())

    def ordered_books(self) -> list[Book]:
        """Книги в порядке показа: сначала серии, затем внесерийные.

        Для автора это ровно тот порядок, в котором ``author_books`` отдаёт
        список (сортировка по серии и номеру тома), поэтому страницы
        пагинации не перемешиваются.
        """
        seen: dict[int, Book] = {}
        for series in self.series:
            for book in series.books:
                seen.setdefault(book.id, book)
        for book in self.books:
            seen.setdefault(book.id, book)
        return list(seen.values())

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "query": self.query,
            "authors": [a.to_dict() for a in self.authors],
            "books": [b.to_dict() for b in self.books],
            "series": [s.to_dict() for s in self.series],
            "scores": self.scores.to_dict(),
            "alternatives": [k.value for k in self.alternatives],
            "explanation": self.explanation,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SearchOutcome":
        return cls(
            kind=SearchKind(data.get("kind", "unknown")),
            query=data.get("query", ""),
            authors=[Author.from_dict(a) for a in data.get("authors", [])],
            books=[Book.from_dict(b) for b in data.get("books", [])],
            series=[SeriesRef.from_dict(s) for s in data.get("series", [])],
            scores=IntentScores(**data.get("scores", {})),
            alternatives=[SearchKind(k) for k in data.get("alternatives", [])],
            explanation=data.get("explanation", ""),
        )


@dataclass(slots=True)
class VolumeGroup:
    """Группа файлов, относящихся к одной книге (например, «Том 1» + «Том 2»).

    ``base_title`` — «Осколки клана» без маркера тома. Если том один,
    ``is_multivolume`` = False и группа ведёт себя как обычная книга.
    """

    key: str
    base_title: str
    books: list[Book] = field(default_factory=list)
    authors: list[str] = field(default_factory=list)
    series_name: str | None = None
    series_number: int | None = None
    # В группе есть два файла с одинаковым номером тома: это не «тома», а
    # разные издания одной книги («Том 1» и «Том I»).
    has_duplicate_volumes: bool = False

    @property
    def is_multivolume(self) -> bool:
        return len(self.books) > 1

    @property
    def display_title(self) -> str:
        if not self.is_multivolume:
            return self.books[0].title if self.books else self.base_title
        from bot.utils.text import plural_ru

        count = len(self.books)
        if self.has_duplicate_volumes:
            # «Война и мир» в трёх изданиях — это файлы, а не десять томов.
            return (
                f"{self.base_title} ({count} "
                f"{plural_ru(count, 'файл', 'файла', 'файлов')})"
            )
        return f"{self.base_title} ({count} {plural_ru(count, 'том', 'тома', 'томов')})"

    @property
    def volume_numbers(self) -> list[int]:
        return [b.series_number or 0 for b in self.books]

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "base_title": self.base_title,
            "authors": self.authors,
            "series_name": self.series_name,
            "series_number": self.series_number,
            "books": [b.to_dict() for b in self.books],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "VolumeGroup":
        return cls(
            key=data["key"],
            base_title=data["base_title"],
            authors=data.get("authors", []),
            series_name=data.get("series_name"),
            series_number=data.get("series_number"),
            books=[Book.from_dict(b) for b in data.get("books", [])],
        )


class DownloadMode(str, Enum):
    """Как именно собирать выбранное."""

    SEPARATE = "separate"   # каждый файл — отдельный epub
    MERGE = "merge"         # всё в один epub
    MERGE_VOLUMES = "merge_volumes"  # тома внутри книги — вместе, книги — отдельно


@dataclass(slots=True)
class DownloadPlan:
    """Один конкретный epub к отправке."""

    title: str
    authors: list[str]
    book_ids: list[int]
    filename: str = ""
    series: str | None = None
    volume_labels: list[str] = field(default_factory=list)
    # Какие книги попали в файл: «1-5» (номера томов) или «1-30» (подряд).
    # Пусто у одиночной книги: её номер уже в названии.
    books_range: str = ""

    @property
    def is_merged(self) -> bool:
        return len(self.book_ids) > 1


def books_to_ids(books: Iterable[Book]) -> list[int]:
    return [b.id for b in books]


def dedupe_books(books: Iterable[Book]) -> list[Book]:
    """Убирает повторы одного и того же файла-двойника.

    На Флибусте одну и ту же книгу регулярно заливают дважды: строки в списке
    выглядят идентично, и пользователь не понимает, чем «1» отличается от
    «2». Ключ — название + авторы + серия + номер тома: разные книги, тома и
    издания остаются, точные двойники схлопываются в первый по порядку.
    """
    from bot.utils.text import normalize

    seen: set[tuple[str, str, str, int]] = set()
    result: list[Book] = []
    for book in books:
        key = (
            normalize(book.title),
            normalize(" ".join(book.authors)),
            normalize(book.series_name or ""),
            book.series_number if book.series_number is not None else -1,
        )
        if key in seen:
            continue
        seen.add(key)
        result.append(book)
    return result
