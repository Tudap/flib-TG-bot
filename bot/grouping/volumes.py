"""Группировка томов одной книги.

На Флибусте многотомники лежат отдельными файлами, и названия у них почти
одинаковые: «Осколки клана. Том 1», «Осколки клана. Том 2», … Задача модуля —
выделить «базовое» название (без маркера тома) и собрать файлы одной книги в
:class:`bot.models.VolumeGroup`.

Маркеры тома, которые мы распознаём
====================================

* «Том 1», «Том 2», «т. 3» (латиницей), «Том II» (римские цифры);
* «Книга 1», «кн. 2»;
* «Часть 1», «ч. 2»;
* хвост в скобках «(Том 1)», «(часть 2)», «(книга 3)».

Модуль не зависит от сети и SQLite — только от :mod:`bot.models` и
:mod:`bot.utils.text`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable

from bot.models import Book, VolumeGroup
from bot.utils.text import clean_spaces, normalize

__all__ = ["VolumePart", "split_volume", "group_volumes", "sort_books_by_volume"]


# Римские цифры I..XXX — частый способ нумерации томов в фантастике.
_ROMAN = {
    "i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7,
    "viii": 8, "ix": 9, "x": 10, "xi": 11, "xii": 12, "xiii": 13,
    "xiv": 14, "xv": 15, "xvi": 16, "xvii": 17, "xviii": 18, "xix": 19,
    "xx": 20, "xxi": 21, "xxii": 22, "xxiii": 23, "xxiv": 24, "xxv": 25,
    "xxvi": 26, "xxvii": 27, "xxviii": 28, "xxix": 29, "xxx": 30,
}


def _roman_value(token: str) -> int | None:
    return _ROMAN.get(token.lower())


# Пометки в скобках, не являющиеся частью названия: «(СИ)» — самиздат,
# «(litres)» и т. п. Убираем их до поиска маркера тома.
_NOTES_IN_PAREN = re.compile(
    r"\(\s*(?:си|самиздат|litres|litres\.ru|samizdat)\s*\)\s*$",
    re.IGNORECASE,
)

# Пометки издания в квадратных скобках (с сохранением регистра — только убираем).
_BRACKET_NOTE_RE = re.compile(r"\[[^\]]{0,80}\]")

# Паттерн маркера тома: ключевое слово + номер (арабские или римские цифры).
_VOLUME_RE = re.compile(
    r"""
    (?:
        том\.?|том\b|книга\.?|книга\b|часть\.?|часть\b|кн\.?|ч\.?|т\.?
    )
    \s*
    ([\dIVXLCDM]{1,7})
    """,
    re.IGNORECASE | re.VERBOSE,
)

# Хвост в скобках: «(Том 2)», «(часть 3)», «(книга 1)».
_PAREN_VOLUME_RE = re.compile(
    r"""\(\s*(?:том|книга|часть|кн|ч|т)\.?\s*([\dIVXLCDM]{1,7})[^)]*\)\s*$""",
    re.IGNORECASE,
)


def _parse_number(raw: str) -> int | None:
    """Арабское число или римские цифры → int, иначе None."""
    token = raw.strip()
    if not token:
        return None
    if token.isdigit():
        value = int(token)
        return value if value > 0 else None
    return _roman_value(token)


def _clean_title(title: str) -> str:
    """Убирает из названия служебные пометки, сохраняя регистр."""
    text = _BRACKET_NOTE_RE.sub(" ", title or "")
    text = _NOTES_IN_PAREN.sub(" ", text)
    return clean_spaces(text)


@dataclass(slots=True)
class VolumePart:
    """Результат разбора названия: базовое название + номер тома (если есть)."""

    base_title: str
    volume: int | None
    is_volume: bool

    @property
    def base_key(self) -> str:
        """Нормализованный ключ для группировки (lowercase, без пунктуации)."""
        return normalize(self.base_title)


def split_volume(title: str) -> VolumePart:
    """Выделяет из названия базовую часть и номер тома.

    Возвращает :class:`VolumePart`; если маркера тома нет — ``volume is None``
    и ``is_volume is False``, а ``base_title`` — исходное название без пометок.
    """
    raw = clean_spaces(title)
    if not raw:
        return VolumePart(base_title="", volume=None, is_volume=False)

    cleaned = _clean_title(raw)

    # 1) Хвост в скобках: «(Том 2)» — убираем его целиком.
    paren = _PAREN_VOLUME_RE.search(cleaned)
    if paren is not None:
        number = _parse_number(paren.group(1))
        base = _PAREN_VOLUME_RE.sub(" ", cleaned)
        return VolumePart(base_title=_finish_base(base), volume=number, is_volume=True)

    # 2) Обычный маркер «Том 1» / «кн. 2» в любом месте.
    match = _VOLUME_RE.search(cleaned)
    if match is not None:
        number = _parse_number(match.group(1))
        if number is not None:
            base = _VOLUME_RE.sub(" ", cleaned, count=1)
            return VolumePart(base_title=_finish_base(base), volume=number, is_volume=True)

    return VolumePart(base_title=_finish_base(cleaned), volume=None, is_volume=False)


def _finish_base(raw: str) -> str:
    """Доводит базовое название до опрятного вида после вырезания маркера."""
    base = re.sub(r"[\s.,:;_-]+$", "", raw or "")
    base = re.sub(r"^[\s.,:;_-]+", "", base)
    return clean_spaces(base)


def _authors_key(book: Book) -> str:
    """Стабильный ключ по авторам (сортируем, чтобы порядок не влиял)."""
    return normalize(" ".join(sorted(book.authors)))


def sort_books_by_volume(books: Iterable[Book]) -> list[Book]:
    """Сортирует книги по номеру тома, затем по номеру в серии, затем по id."""
    def key(book: Book) -> tuple[int, int, int, str]:
        part = split_volume(book.title)
        has_volume = 0 if part.is_volume else 1
        volume = part.volume if part.volume is not None else 0
        # Книга без номера в серии («проклятое дитя») — в конец, а не в начало.
        series_number = (
            book.series_number if book.series_number is not None else 10**9
        )
        return (has_volume, volume, series_number, book.title)

    return sorted(books, key=key)


def group_volumes(books: Iterable[Book], *, reorder: bool = True) -> list[VolumeGroup]:
    """Собирает книги в группы томов.

    Группа образуется по «базовому названию + авторы + есть ли маркер тома».
    Книги без маркера тома не склеиваются друг с другом: два файла с
    одинаковым названием — это не «2 тома», а две версии одной книги.

    :param reorder: True — многотомники наверх, дальше по алфавиту (для
        компактных списков). False — сохранить исходный порядок книг: так
        нужен для серии, где порядок задан номером тома, а не алфавитом
        («Гарри Поттер»: Философский камень, Тайная комната, …).
    """
    groups: dict[tuple[str, str, bool], VolumeGroup] = {}

    for book in books:
        part = split_volume(book.title)
        key = (part.base_key, _authors_key(book), part.is_volume)

        group = groups.get(key)
        if group is None:
            group = VolumeGroup(
                key=part.base_key or str(book.id),
                base_title=part.base_title or book.title,
                authors=book.authors,
                series_name=book.series_name,
                series_number=book.series_number,
            )
            groups[key] = group
        group.books.append(book)

    result = list(groups.values())
    for group in result:
        group.books = sort_books_by_volume(group.books)
        volumes = [split_volume(book.title).volume for book in group.books]
        group.has_duplicate_volumes = len(set(volumes)) != len(volumes)

    if reorder:
        # Многотомники первыми, затем по названию — для читаемого списка в UI.
        result.sort(key=lambda g: (not g.is_multivolume, g.base_title.lower()))
    return result
