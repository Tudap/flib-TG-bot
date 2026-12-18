"""Слой доступа к Флибусте: HTTP-поиск и страницы вместо локального индекса.

Обновление архитектуры (HTTP вместо SQLite)
===========================================

У Флибусты нет публичного JSON REST API — ``/api/simple`` не существует
(проверено: отдаёт 404). Зато сам сайт работает как «веб-API»: поиск и все
страницы отдаются обычным HTTP, и их можно разобрать так же надёжно, как JSON.

Используются эндпоинты, которые подтверждены живыми запросами::

    GET /booksearch?ask=<q>          — общий поиск: авторы, серии и книги
    GET /booksearch?ask=<q>&cha=on   — только авторы («Найденные писатели»)
    GET /booksearch?ask=<q>&chs=on   — только серии   («Найденные серии»)
    GET /booksearch?ask=<q>&chb=on   — только книги   («Найденные книги»)
    GET /a/<id>                      — страница автора (книги по сериям)
    GET /s/<id>   (alias /sequence/<id>) — страница серии (книги по порядку)
    GET /b/<id>                      — карточка книги
    GET /b/<id>/fb2                  — скачивание fb2 (zip)

Номера томов в серии приходят из атрибута ``id="-<seq_id>"`` checkbox'а рядом
с каждой книгой на странице автора/серии и из текста ``- N.`` перед ссылкой —
это тот самый «seqnumber», который раньше доставался из SQL-дампа.

Что этот модуль даёт остальному коду
====================================

* :class:`FlibustaAPI` — единственная точка входа. Все методы async.
* Поиск: :meth:`search_all` (один запрос на все три раздела),
  :meth:`search_authors`, :meth:`search_series`, :meth:`search_books`,
  :meth:`author_books`, :meth:`series_books`, :meth:`books_by_ids`.
* Зеркала: если основное зеркало не отвечает, запрос автоматически уходит
  на запасное из ``FLIBUSTA_MIRRORS``; удачное зеркало запоминается, а
  упавшее на время перестаёт дёргаться.
* Скачивание: :meth:`download_fb2` (с ретраями, таймаутами, перебором зеркал).
* Кэш: результаты поиска кэшируются в памяти (TTL + LRU), поэтому повторный
  запрос не трогает сеть.

Почему запросы идут последовательно с паузой
============================================

Флибуста болезненно относится к нагрузке (``robots.txt`` просит Crawl-delay 10,
под нагрузкой отдаёт 429/502/503). Поэтому все обращения к сайту проходят через
общий троттлер :meth:`FlibustaAPI._throttle`: не чаще одного запроса в
``RATE_LIMIT_INTERVAL`` секунд, с повторами на transient-ошибки.
"""

from __future__ import annotations

import asyncio
import html as _html
import logging
import random
import re
import time
from dataclasses import dataclass, field
from typing import Any, Iterable

import httpx

from bot.config import Settings, get_settings
from bot.grouping.volumes import sort_books_by_volume
from bot.models import Author, Book, SeriesRef
from bot.utils.cache import TTLCache, cache_key
from bot.utils.text import clean_spaces, normalize, strip_edition_notes

__all__ = [
    "FlibustaAPI",
    "FlibustaError",
    "BookNotFound",
    "DownloadError",
    "IndexNotReady",
    "AuthorHit",
    "SeriesHit",
    "SearchResults",
]

log = logging.getLogger(__name__)

# Сколько секунд не трогать зеркало, которое не ответило по сети (таймаут,
# обрыв соединения). Через это время его снова попробуют — маршрут мог
# починиться. Успешное зеркало запоминается как основное до конца жизни
# процесса или до собственного сбоя.
_MIRROR_COOLDOWN_SECONDS = 300.0

# Минимальная пауза перед повтором после HTTP 429 (если сервер не прислал
# Retry-After): сайт просит сбавить темп, и 1.5 секунды обычно недостаточно.
_RATE_LIMIT_DELAY_SECONDS = 4.0


# --------------------------------------------------------------------------- #
# Исключения
# --------------------------------------------------------------------------- #


class FlibustaError(Exception):
    """Базовая ошибка слоя Флибусты."""


class IndexNotReady(FlibustaError):
    """Устарело: индекс больше не используется.

    Класс оставлен для обратной совместимости (его импортирует ``bot.__main__``).
    Новый код его не бросает.
    """


class BookNotFound(FlibustaError):
    """Книга не найдена на Флибусте."""


class DownloadError(FlibustaError):
    """Не удалось скачать файл книги."""


# --------------------------------------------------------------------------- #
# Промежуточные результаты поиска
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class AuthorHit:
    """Автор + статистика совпадения (для сортировки и UI)."""

    author: Author
    exact: bool = False
    score: float = 0.0


@dataclass(slots=True)
class SeriesHit:
    """Серия + число книг в ней и признак точного совпадения."""

    id: int
    name: str
    books_count: int = 0
    exact: bool = False
    score: float = 0.0


@dataclass(slots=True)
class SearchResults:
    """Результат одного общего запроса ``/booksearch?ask=…``.

    Флибуста отдаёт в одной странице сразу три раздела («Найденные писатели»,
    «Найденные серии», «Найденные книги») — это в три раза меньше запросов,
    чем три отдельных поиска, и меньше шансов получить 429.
    """

    authors: list[AuthorHit] = field(default_factory=list)
    series: list[SeriesHit] = field(default_factory=list)
    books: list[Book] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Парсинг HTML (регулярки, т.к. разметка Флибусты местами «грязная»:
# незакрытые теги, атрибуты без кавычек, вложенные <span> для подсветки).
# --------------------------------------------------------------------------- #

_TAG_RE = re.compile(r"<[^>]*>")
_A_HREF_RE = re.compile(r'<a\s+href="([^"]*)"[^>]*>(.*?)</a>', re.S)
_FORMAT_SUFFIX_RE = re.compile(r"\s*\((?:fb2|epub|mobi|pdf|djvu|txt)\)\s*$", re.I)
# Книга на странице автора/серии: checkbox с id="-<series_id>" и текстом "- N.".
_BOOK_ENTRY_RE = re.compile(
    r'<input type="checkbox" id="(?P<cb>[^"]*)" name="bchk(?P<book_id>\d+)">'
    r'\s*-\s*(?P<num>\d*)\.?\s*'
    r'<a\s+href="/b/\d+">(?P<title>.*?)</a>',
    re.S,
)
# Ссылка на книгу в «лёгкой» разметке страниц автора/серии (без checkbox).
_BOOK_HREF_RE = re.compile(r'<a\s+href="/b/(?P<book_id>\d+)"[^>]*>(?P<title>.*?)</a>', re.S)
# Заголовок блока серии на странице автора: <h4><a href="/s/ID">Имя</a></h4>.
_H4_RE = re.compile(r"<h4[^>]*>(.*?)</h4>", re.S)
_DELETED_MARK = "удалена из библиотеки"
# «1523K, 335 с.» или «6292K» или «1.5M».
_SIZE_RE = re.compile(r"(?P<num>\d+(?:\.\d+)?)\s*(?P<unit>[KM])", re.I)
_EDITION_YEAR_RE = re.compile(r"издание\s+(\d{4})\s*г", re.I)


def _strip_tags(text: str) -> str:
    """Убирает теги, декодирует сущности и схлопывает пробелы.

    Теги заменяются пустой строкой, а не пробелом: подсветка ``<span>`` внутри
    слова («Б<span>оченков</span>») не должна рвать слово на «Б оченков».
    ``<br>`` считается переносом строки, но ``clean_spaces`` сводит его к пробелу.
    """
    text = re.sub(r"<br\s*/?>", " ", text or "", flags=re.I)
    return clean_spaces(_html.unescape(_TAG_RE.sub("", text)))


def _clean_title(raw: str) -> str:
    """Название без пометок издания и хвоста формата «(fb2)»."""
    title = strip_edition_notes(clean_spaces(_strip_tags(raw)))
    return clean_spaces(_FORMAT_SUFFIX_RE.sub("", title))


def _main_html(html: str) -> str:
    """Содержимое ``<div id="main">`` без боковых колонок и подвала.

    Нужно, чтобы при разборе страницы автора/серии в ссылки не попадали
    «популярные книги», «последние комментарии» и прочий шум из сайдбара.
    """
    start = html.find('<div id="main"')
    if start < 0:
        return html
    end = html.find('<div id="sidebar', start)
    if end < 0:
        end = len(html)
    return html[start:end]


def _href_id(href: str, prefix: str) -> int | None:
    """Извлекает числовой id из href вида ``/prefix/<id>``."""
    if not href or not href.startswith(prefix):
        return None
    tail = href[len(prefix):].strip("/")
    tail = tail.split("/", 1)[0]
    return int(tail) if tail.isdigit() else None


def _parse_size_kb(raw: str) -> int | None:
    """«1523K» → 1523, «1.5M» → 1536; None если размера нет."""
    match = _SIZE_RE.search(raw or "")
    if not match:
        return None
    value = float(match.group("num"))
    if match.group("unit").upper() == "M":
        value *= 1024
    return max(1, int(value))


def _parse_count(parenthetical: str) -> int:
    """«(38 книг)» / «(6 переводов)» → 38 / 6."""
    match = re.search(r"\((\d+)", parenthetical or "")
    return int(match.group(1)) if match else 0


# --------------------------------------------------------------------------- #
# Низкоуровневый разбор страниц
# --------------------------------------------------------------------------- #


def _parse_search_section(html: str, heading: str) -> list[tuple[str, list[tuple[str, str]]]]:
    """Возвращает список ``(li_html, [(href, link_html), ...])`` для секции поиска.

    ``heading`` — начало текста в ``<h3>`` («Найденные писатели» и т.п.).
    """
    start = html.find(heading)
    if start < 0:
        return []
    ul = html.find("<ul>", start)
    if ul < 0:
        return []
    end = html.find("</ul>", ul)
    if end < 0:
        end = len(html)

    items: list[tuple[str, list[tuple[str, str]]]] = []
    for chunk in re.split(r"<li>", html[ul + 4:end]):
        if "</li>" in chunk:
            chunk = chunk.split("</li>", 1)[0]
        links = _A_HREF_RE.findall(chunk)
        if links:
            items.append((chunk, links))
    return items


def _parse_author_search(html: str) -> list[AuthorHit]:
    hits: list[AuthorHit] = []
    for _chunk, links in _parse_search_section(html, "Найденные писатели"):
        author_links = [(h, t) for h, t in links if h.startswith("/a/")]
        if not author_links:
            continue
        href, link_html = author_links[0]
        author_id = _href_id(href, "/a/")
        name = clean_spaces(_strip_tags(link_html))
        if author_id is None or not name:
            continue
        books_count = _parse_count(_strip_tags(_chunk))
        hits.append(
            AuthorHit(
                author=Author(id=author_id, name=name, books_count=books_count),
                exact=False,
                score=0.0,
            )
        )
    return hits


def _parse_series_search(html: str) -> list[SeriesHit]:
    hits: list[SeriesHit] = []
    for _chunk, links in _parse_search_section(html, "Найденные серии"):
        series_links = [
            (h, t) for h, t in links if h.startswith("/sequence/") or h.startswith("/s/")
        ]
        if not series_links:
            continue
        href, link_html = series_links[0]
        series_id = _href_id(href, "/sequence/") or _href_id(href, "/s/")
        name = clean_spaces(_strip_tags(link_html))
        if series_id is None or not name:
            continue
        books_count = _parse_count(_strip_tags(_chunk))
        hits.append(SeriesHit(id=series_id, name=name, books_count=books_count))
    return hits


def _parse_book_search(html: str) -> list[Book]:
    books: list[Book] = []
    for _chunk, links in _parse_search_section(html, "Найденные книги"):
        book_links = [(h, t) for h, t in links if h.startswith("/b/")]
        if not book_links:
            continue
        href, title_html = book_links[0]
        book_id = _href_id(href, "/b/")
        title = _clean_title(title_html)
        if book_id is None or not title:
            continue
        authors: list[str] = []
        author_ids: list[int] = []
        for a_href, a_html in links[1:]:
            if not a_href.startswith("/a/"):
                continue
            a_id = _href_id(a_href, "/a/")
            a_name = clean_spaces(_strip_tags(a_html))
            if a_id is not None and a_name:
                authors.append(a_name)
                author_ids.append(a_id)
        books.append(Book(id=book_id, title=title, authors=authors, author_ids=author_ids))
    return books


def _parse_plain_books(main: str) -> list[tuple[int, int, str, str, int | None]]:
    """Книги «лёгкой» разметки: ``(start, id, title, tail, series_number)``.

    Флибуста отдаёт страницы автора и серии в двух видах. Полный — с
    ``<input type="checkbox" name="bchk…">`` и формами; лёгкий — просто
    ссылки на книги строками вида ``1. <a href="/b/…">Название</a> 858K``.
    Во втором нет ни чекбоксов, ни ссылок на скачивание, зато есть пометка
    «книга удалена из библиотеки» у вырезанных книг — их пропускаем (в полной
    разметке их просто нет).

    ``tail`` — текст до ближайшего ``<br>`` после ссылки (размер, пометки),
    ``start`` — позиция ссылки в ``main``: по ней определяется серия из
    ближайшего заголовка ``<h4>`` перед книгой.
    """
    anchors = list(_BOOK_HREF_RE.finditer(main))
    result: list[tuple[int, int, str, str, int | None]] = []
    for index, match in enumerate(anchors):
        end = anchors[index + 1].start() if index + 1 < len(anchors) else len(main)
        tail = main[match.end():end].split("<br>", 1)[0]
        if _DELETED_MARK in tail:
            continue
        title = _clean_title(match.group("title"))
        if not title:
            continue
        before = clean_spaces(_strip_tags(main[max(0, match.start() - 80):match.start()]))
        number_match = re.search(r"(\d+)\.\s*$", before)
        series_number = int(number_match.group(1)) if number_match else None
        result.append(
            (match.start(), int(match.group("book_id")), title, tail, series_number)
        )
    return result


def _parse_author_page(html: str) -> tuple[str | None, list[Book]]:
    """Разбирает страницу автора: имя автора + все книги (по сериям).

    Понимает обе разметки Флибусты:

    * полную — каждая книга несёт ``series_id``/``series_name`` из checkbox'а
      ``id="-<seq_id>"`` и номер ``- N.``;
    * лёгкую — без checkbox'ов: серия задаётся заголовком ``<h4>``, номер
      тома — числом перед ссылкой.
    """
    h1 = re.search(r'<h1 class="title">(.*?)</h1>', html, re.S)
    author_name = clean_spaces(_strip_tags(h1.group(1))) if h1 else None

    if _BOOK_ENTRY_RE.search(html):
        # Карта series_id -> имя серии из заголовков блоков серий.
        series_names: dict[int, str] = {}
        for sid, name in re.findall(r'<a href="/s/(\d+)"><span[^>]*>(.*?)</span></a>', html, re.S):
            series_names[int(sid)] = clean_spaces(_strip_tags(name))

        books: list[Book] = []
        for match in _BOOK_ENTRY_RE.finditer(html):
            cb = match.group("cb")
            book_id = int(match.group("book_id"))
            series_number = int(match.group("num")) if match.group("num") else None
            title = _clean_title(match.group("title"))
            if not title:
                continue

            series_id: int | None = None
            series_name: str | None = None
            if cb and cb.startswith("-") and cb[1:].isdigit():
                series_id = int(cb[1:])
                series_name = series_names.get(series_id)

            # Форматы доступны прямо в блоке книги.
            entry = html[match.start(): match.start() + 700]
            books.append(
                Book(
                    id=book_id,
                    title=title,
                    authors=[author_name] if author_name else [],
                    author_ids=[],
                    series_id=series_id,
                    series_name=series_name,
                    series_number=series_number,
                    has_fb2="/fb2" in entry,
                    has_epub="/epub" in entry,
                    formats_known=True,
                )
            )
        return author_name, books

    # Лёгкая разметка: определяем серию по ближайшему <h4> перед книгой.
    main = _main_html(html)
    headers: list[tuple[int, int | None, str | None]] = []
    for header in _H4_RE.finditer(main):
        inner = header.group(1)
        link = re.search(r'<a\s+href="/s/(\d+)"[^>]*>(.*?)</a>', inner, re.S)
        if link:
            series_id = int(link.group(1))
            series_name = clean_spaces(_strip_tags(link.group(2)))
            headers.append((header.end(), series_id, series_name))
        else:
            # «Вне серий» — не серия: книги под ним остаются без series_id.
            name = clean_spaces(_strip_tags(inner))
            if "вне серий" in normalize(name):
                name = ""
            headers.append((header.end(), None, name or None))

    books = []
    for position, book_id, title, tail, series_number in _parse_plain_books(main):
        series_id: int | None = None
        series_name: str | None = None
        for header_end, sid, sname in headers:
            if header_end <= position:
                series_id, series_name = sid, sname
            else:
                break
        books.append(
            Book(
                id=book_id,
                title=title,
                authors=[author_name] if author_name else [],
                author_ids=[],
                series_id=series_id,
                series_name=series_name,
                series_number=series_number,
                size_kb=_parse_size_kb(tail),
                formats_known=False,
            )
        )
    return author_name, books


def _parse_series_page(html: str, series_id: int) -> SeriesRef:
    """Разбирает страницу серии: название, авторов и книги по порядку."""
    title_match = re.search(r'<h1 class="title">(.*?)</h1>', html, re.S)
    series_name = (
        clean_spaces(_strip_tags(title_match.group(1))) if title_match else "Без названия"
    )

    # Авторы указаны в строке «Авторы:» таблицы полной разметки.
    authors: list[str] = []
    authors_row = re.search(r"<b>Авторы:</b></td><td>(.*?)</td>", html, re.S)
    if authors_row:
        for href, link_html in _A_HREF_RE.findall(authors_row.group(1)):
            if href.startswith("/a/"):
                name = clean_spaces(_strip_tags(link_html))
                if name:
                    authors.append(name)

    books: list[Book] = []
    for match in _BOOK_ENTRY_RE.finditer(html):
        book_id = int(match.group("book_id"))
        series_number = int(match.group("num")) if match.group("num") else None
        title = _clean_title(match.group("title"))
        if not title:
            continue
        entry = html[match.start(): match.start() + 700]
        size_kb = _parse_size_kb(entry)
        books.append(
            Book(
                id=book_id,
                title=title,
                authors=list(authors),
                author_ids=[],
                series_id=series_id,
                series_name=series_name,
                series_number=series_number,
                size_kb=size_kb,
                has_fb2="/fb2" in entry,
                has_epub="/epub" in entry,
                formats_known=True,
            )
        )

    if not books and not _BOOK_ENTRY_RE.search(html):
        # Лёгкая разметка: строки «1. <a …>Название</a> - <a …>Автор</a>».
        main = _main_html(html)
        anchors = list(_BOOK_HREF_RE.finditer(main))
        for index, match in enumerate(anchors):
            end = anchors[index + 1].start() if index + 1 < len(anchors) else len(main)
            tail = main[match.end():end].split("<br>", 1)[0]
            if _DELETED_MARK in tail:
                continue
            title = _clean_title(match.group("title"))
            if not title:
                continue
            row_authors = [
                clean_spaces(_strip_tags(text))
                for href, text in _A_HREF_RE.findall(tail)
                if href.startswith("/a/") and _strip_tags(text)
            ]
            for name in row_authors:
                if name not in authors:
                    authors.append(name)
            before = clean_spaces(_strip_tags(main[max(0, match.start() - 80):match.start()]))
            number_match = re.search(r"(\d+)\.\s*$", before)
            books.append(
                Book(
                    id=int(match.group("book_id")),
                    title=title,
                    authors=list(row_authors),
                    author_ids=[],
                    series_id=series_id,
                    series_name=series_name,
                    series_number=int(number_match.group(1)) if number_match else None,
                    size_kb=_parse_size_kb(tail),
                    formats_known=False,
                )
            )

    author_line = ", ".join(authors) if authors else None
    return SeriesRef(id=series_id, name=series_name, books=books, author=author_line)


def _parse_book_page(html: str, book_id: int) -> Book:
    """Разбирает карточку книги ``/b/<id>``."""
    h1 = re.search(r'<h1 class="title">(.*?)</h1>', html, re.S)
    title = _clean_title(h1.group(1)) if h1 else ""

    # Авторы — ссылки /a/ сразу после <h1>, до блока жанров.
    authors: list[str] = []
    author_ids: list[int] = []
    genre_idx = html.find('class="genre"')
    header_end = genre_idx if genre_idx > 0 else (html.find("<div") if html.find("<div") > 0 else len(html))
    for href, link_html in _A_HREF_RE.findall(html[:header_end]):
        if href.startswith("/a/"):
            a_id = _href_id(href, "/a/")
            a_name = clean_spaces(_strip_tags(link_html))
            if a_id is not None and a_name:
                authors.append(a_name)
                author_ids.append(a_id)

    # Жанры.
    genres: list[str] = []
    genre_block = re.search(r'<p class="genre">(.*?)</p>', html, re.S)
    if genre_block:
        genres = [
            clean_spaces(_strip_tags(t))
            for h, t in _A_HREF_RE.findall(genre_block.group(1))
            if h.startswith("/g/") and _strip_tags(t)
        ]

    # Серия: <a href="/s/<id>"><span class=h8>NAME</span></a> - N
    series_id: int | None = None
    series_name: str | None = None
    series_number: int | None = None
    series_match = re.search(
        r'<a href="/s/(\d+)"><span[^>]*>(.*?)</span></a>\s*-\s*(\d+)', html, re.S
    )
    if series_match:
        series_id = int(series_match.group(1))
        series_name = clean_spaces(_strip_tags(series_match.group(2)))
        series_number = int(series_match.group(3))

    # Размер файла и год издания.
    size_kb = None
    for size_m in _SIZE_RE.finditer(html):
        size_kb = _parse_size_kb(size_m.group(0))
        break

    year: str | None = None
    year_match = _EDITION_YEAR_RE.search(html)
    if year_match:
        year = year_match.group(1)

    # Аннотация — первый <p> после <h2>Аннотация</h2>.
    annotation = ""
    ann_match = re.search(r"<h2>Аннотация</h2>\s*<p>(.*?)</p>", html, re.S)
    if ann_match:
        annotation = clean_spaces(_strip_tags(ann_match.group(1)))

    # Доступные форматы (наличие ссылок скачивания).
    download_block = html[html.find('скачать'):html.find('скачать') + 400] if 'скачать' in html else ""
    has_fb2 = f"/b/{book_id}/fb2" in html
    has_epub = f"/b/{book_id}/epub" in html

    return Book(
        id=book_id,
        title=title,
        authors=authors,
        author_ids=author_ids,
        series_id=series_id,
        series_name=series_name,
        series_number=series_number,
        year=year,
        size_kb=size_kb,
        annotation=annotation,
        genres=genres,
        has_fb2=has_fb2,
        has_epub=has_epub,
    )


# --------------------------------------------------------------------------- #
# Фасад
# --------------------------------------------------------------------------- #


class FlibustaAPI:
    """Асинхронный фасад над HTTP-страницами Флибусты.

    :param settings: настройки (по умолчанию — из окружения).
    :param db_path: параметр оставлен для обратной совместимости; игнорируется.

    Пример::

        api = FlibustaAPI()
        await api.connect()
        books = await api.search_books("Осколки клана")
        data = await api.download_fb2(books[0].id)
        await api.close()
    """

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        db_path: str | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        # db_path больше не нужен, но сохраняем атрибут для совместимости.
        self.db_path = db_path
        self._client: httpx.AsyncClient | None = None
        self._last_request = 0.0
        self._throttle_lock = asyncio.Lock()
        # Какое зеркало ответило последним и до какого времени не трогать
        # упавшие. Активное зеркало пробуем первым, чтобы не ждать таймаут
        # недоступного хоста на каждом запросе.
        self._active_mirror: str | None = None
        self._mirror_down_until: dict[str, float] = {}

        self._book_cache: TTLCache[int, Book] = TTLCache(
            maxsize=self.settings.cache_max_entries, ttl=self.settings.cache_ttl
        )
        self._search_cache: TTLCache[str, Any] = TTLCache(
            maxsize=self.settings.cache_max_entries, ttl=self.settings.cache_ttl
        )
        self._author_books_cache: TTLCache[int, list[Book]] = TTLCache(
            maxsize=128, ttl=self.settings.cache_ttl
        )
        # Имя автора запоминаем отдельно: оно есть на той же странице, что и
        # книги, но в UI нужно для заголовка «✍️ Имя — N книг».
        self._author_names: dict[int, str] = {}
        self._series_cache: TTLCache[int, SeriesRef] = TTLCache(
            maxsize=128, ttl=self.settings.cache_ttl
        )

    # ------------------------------------------------------------------ #
    # Жизненный цикл
    # ------------------------------------------------------------------ #

    async def connect(self) -> None:
        """Создаёт HTTP-клиент. Индекса больше нет — соединение не нужно."""
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=15.0,
                read=self.settings.download_timeout,
                write=60.0,
                pool=15.0,
            ),
            headers={"User-Agent": self.settings.user_agent},
            follow_redirects=True,
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
        )
        log.info(
            "FlibustaAPI подключён к %s (запасные: %s)",
            self.settings.flibusta_base_url,
            ", ".join(self.settings.all_mirrors()[1:]) or "нет",
        )

    async def close(self) -> None:
        """Закрывает HTTP-клиент."""
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def __aenter__(self) -> "FlibustaAPI":
        await self.connect()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    # ------------------------------------------------------------------ #
    # Низкоуровневый HTTP-доступ
    # ------------------------------------------------------------------ #

    def _require_client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise FlibustaError("FlibustaAPI не подключён: вызовите await api.connect()")
        return self._client

    async def _throttle(self) -> None:
        """Держит минимальную паузу между запросами (Флибуста не любит нагрузку)."""
        async with self._throttle_lock:
            now = time.monotonic()
            wait = self._last_request + self.settings.rate_limit_interval - now
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_request = time.monotonic()

    def _url_for(self, base: str, path: str) -> str:
        return f"{base.rstrip('/')}/{path.lstrip('/')}"

    def _url(self, path: str) -> str:
        """URL на активном (или основном) зеркале — для диагностики/тестов."""
        base = self._active_mirror or self.settings.flibusta_base_url
        return self._url_for(base, path)

    def _candidate_mirrors(self) -> list[str]:
        """Зеркала в порядке попытки: активное первым, затем остальные."""
        mirrors = list(self.settings.all_mirrors())
        if not mirrors:
            mirrors = [self.settings.flibusta_base_url]
        if self._active_mirror in mirrors:
            mirrors.remove(self._active_mirror)
            mirrors.insert(0, self._active_mirror)
        return mirrors

    def _mark_mirror_down(self, base: str) -> None:
        """Запоминает, что зеркало не отвечает, и на время исключает его."""
        self._mirror_down_until[base] = time.monotonic() + _MIRROR_COOLDOWN_SECONDS
        if self._active_mirror == base:
            self._active_mirror = None

    def _mirror_is_down(self, base: str) -> bool:
        return self._mirror_down_until.get(base, 0.0) > time.monotonic()

    async def _get(self, path: str, *, allow_404: bool = False) -> str | None:
        """GET страницы с ретраями, паузами и перебором зеркал.

        Попытки идут раундами: в каждом раунде пробуем все доступные зеркала.
        Так таймаут на одном зеркале не отменяет весь запрос — запасное
        пробуется в этом же раунде, а не успевшее ответить зеркало получает
        ещё шанс в следующем. Это важно для flibusta.site: под нагрузкой она
        иногда отвечает 10–20 секунд, а иногда не укладывается в 30 секунд,
        и повторный запрос обычно приходит мгновенно.

        Успешное зеркало становится активным и используется первым в
        следующих запросах. Зеркало, до которого не удаётся достучаться по
        сети (ConnectError/ConnectTimeout), на время исключается сразу;
        медленное или отдающее 5xx/429 — только если не ответило ни в одном
        из раундов.

        :param allow_404: если True, 404 возвращает None вместо ошибки.
        """
        client = self._require_client()
        page_timeout = httpx.Timeout(
            connect=min(5.0, self.settings.request_timeout),
            read=self.settings.request_timeout,
            write=10.0,
            pool=10.0,
        )
        rounds = max(1, self.settings.request_retries)
        errors: dict[str, Exception] = {}

        for attempt in range(1, rounds + 1):
            mirrors = self._candidate_mirrors()
            # Сначала только «живые» зеркала. Если живых нет — пробуем все:
            # вдруг маршрут уже починился, а cooldown ещё не истёк.
            healthy = [base for base in mirrors if not self._mirror_is_down(base)]
            candidates = healthy or mirrors
            retry_after: float | None = None
            rate_limited = False

            for base in candidates:
                await self._throttle()
                url = self._url_for(base, path)
                try:
                    response = await client.get(url, timeout=page_timeout)
                except httpx.TransportError as exc:
                    errors[base] = exc
                    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
                        # До зеркала не достучаться по сети: в этом запросе
                        # его больше не пробуем, но в следующем — снова.
                        self._mark_mirror_down(base)
                    log.warning(
                        "запрос %s с зеркала %s не удался (попытка %d/%d): %s: %s",
                        path,
                        base,
                        attempt,
                        rounds,
                        type(exc).__name__,
                        exc or "нет ответа",
                    )
                    continue
                except httpx.HTTPError as exc:
                    errors[base] = exc
                    log.warning(
                        "запрос %s с зеркала %s не удался (попытка %d/%d): %s",
                        path,
                        base,
                        attempt,
                        rounds,
                        exc,
                    )
                    continue
                else:
                    if response.status_code == 404 and allow_404:
                        return None
                    if response.status_code == 404:
                        raise BookNotFound(f"страница {path} не найдена")
                    if 200 <= response.status_code < 300:
                        if base != self._active_mirror:
                            log.debug(
                                "страница %s получена с зеркала %s", path, base
                            )
                        self._active_mirror = base
                        self._mirror_down_until.pop(base, None)
                        return response.text

                    error = FlibustaError(f"HTTP {response.status_code} для {path}")
                    errors[base] = error
                    if response.status_code == 429:
                        rate_limited = True
                        header_delay = _retry_after_seconds(
                            response.headers.get("Retry-After")
                        )
                        if header_delay is not None:
                            retry_after = max(retry_after or 0.0, header_delay)
                    log.warning(
                        "запрос %s с зеркала %s не удался (попытка %d/%d): %s; "
                        "пробую следующее зеркало",
                        path,
                        base,
                        attempt,
                        rounds,
                        error,
                    )
                    continue

            if attempt < rounds:
                delay = min(8.0, 1.5 ** attempt) + random.uniform(0, 0.5)
                if retry_after is not None:
                    # Сервер сам сказал, сколько ждать.
                    delay = max(delay, retry_after)
                elif rate_limited:
                    delay = max(delay, _RATE_LIMIT_DELAY_SECONDS * attempt)
                log.warning(
                    "ни одно зеркало не ответило на %s (раунд %d/%d): %s; "
                    "повтор через %.1f с",
                    path,
                    attempt,
                    rounds,
                    "; ".join(f"{base}: {err}" for base, err in errors.items()),
                    delay,
                )
                await asyncio.sleep(delay)

        # Ни один раунд не увенчался успехом: помечаем все зеркала, которые
        # подвели, чтобы следующие запросы не ждали их в первую очередь.
        for base in errors:
            self._mark_mirror_down(base)
        detail = "; ".join(f"{base}: {err}" for base, err in errors.items()) or "нет ответа"
        raise FlibustaError(
            f"не удалось загрузить {path} ни с одного зеркала ({detail})"
        )

    # ------------------------------------------------------------------ #
    # Общий поиск: одна страница со всеми разделами
    # ------------------------------------------------------------------ #

    async def search_all(
        self,
        query: str,
        *,
        authors_limit: int = 20,
        series_limit: int = 8,
        books_limit: int = 10,
    ) -> SearchResults:
        """Ищет авторов, серии и книги одним запросом ``/booksearch?ask=…``.

        Без флагов ``cha/chs/chb`` сайт сам возвращает все разделы, в которых
        есть совпадения. Это один HTTP-запрос вместо трёх: меньше нагрузка на
        Флибусту, быстрее ответ и реже 429.
        """
        q = normalize(query)
        if not q:
            return SearchResults()

        key = cache_key("search_all", q, authors_limit, series_limit, books_limit)
        if (cached := self._search_cache.get(key)) is not None:
            return cached  # type: ignore[return-value]

        html = await self._get(f"booksearch?ask={_urlencode(query)}") or ""

        authors = _parse_author_search(html)
        for hit in authors:
            name_norm = normalize(hit.author.name)
            hit.exact = name_norm == q
            hit.score = 1.0 if hit.exact else _score(name_norm, q)

        series = _parse_series_search(html)
        for hit in series:
            name_norm = normalize(hit.name)
            hit.exact = name_norm == q
            hit.score = 1.0 if hit.exact else _score(name_norm, q)

        books = _parse_book_search(html)

        result = SearchResults(
            authors=authors[:authors_limit],
            series=series[:series_limit],
            books=books[:books_limit],
        )
        self._search_cache.set(key, result)
        log.debug(
            "общий поиск %r: авторов %d, серий %d, книг %d",
            query, len(result.authors), len(result.series), len(result.books),
        )
        return result

    # ------------------------------------------------------------------ #
    # Поиск: авторы
    # ------------------------------------------------------------------ #

    async def search_authors(self, query: str, *, limit: int = 20) -> list[AuthorHit]:
        """Ищет авторов через ``/booksearch?ask=…&cha=on``.

        Флибуста сама ранжирует результат (точное совпадение первым), поэтому
        нам остаётся только выставить ``exact``/``score`` по нормализованному
        имени.
        """
        q = normalize(query)
        if not q:
            return []

        key = cache_key("search_authors", q, limit)
        if (cached := self._search_cache.get(key)) is not None:
            return cached  # type: ignore[return-value]

        html = await self._get(f"booksearch?ask={_urlencode(query)}&cha=on")
        hits = _parse_author_search(html or "")

        for hit in hits:
            name_norm = normalize(hit.author.name)
            hit.exact = name_norm == q
            hit.score = 1.0 if hit.exact else _score(name_norm, q)

        hits = hits[:limit]
        self._search_cache.set(key, hits)
        log.debug("поиск автора %r: %d совпадений", query, len(hits))
        return hits

    # ------------------------------------------------------------------ #
    # Поиск: серии
    # ------------------------------------------------------------------ #

    async def search_series(self, query: str, *, limit: int = 20) -> list[SeriesHit]:
        """Ищет серии через ``/booksearch?ask=…&chs=on``."""
        q = normalize(query)
        if not q:
            return []

        key = cache_key("search_series", q, limit)
        if (cached := self._search_cache.get(key)) is not None:
            return cached  # type: ignore[return-value]

        html = await self._get(f"booksearch?ask={_urlencode(query)}&chs=on")
        hits = _parse_series_search(html or "")

        for hit in hits:
            name_norm = normalize(hit.name)
            hit.exact = name_norm == q
            hit.score = 1.0 if hit.exact else _score(name_norm, q)

        hits = hits[:limit]
        self._search_cache.set(key, hits)
        log.debug("поиск серии %r: %d совпадений", query, len(hits))
        return hits

    # ------------------------------------------------------------------ #
    # Поиск: книги
    # ------------------------------------------------------------------ #

    async def search_books(
        self,
        query: str,
        *,
        limit: int = 20,
        author_id: int | None = None,
        series_id: int | None = None,
    ) -> list[Book]:
        """Ищет книги через ``/booksearch?ask=…&chb=on``.

        ``author_id``/``series_id`` — опциональные фильтры. Веб-поиск Флибусты
        их не поддерживает, поэтому фильтрация выполняется уже по результатам.
        """
        q = normalize(query)
        if not q:
            return []

        key = cache_key("search_books", q, limit, author_id, series_id)
        if (cached := self._search_cache.get(key)) is not None:
            return cached  # type: ignore[return-value]

        html = await self._get(f"booksearch?ask={_urlencode(query)}&chb=on")
        books = _parse_book_search(html or "")

        if author_id is not None:
            books = [b for b in books if author_id in b.author_ids]
        if series_id is not None:
            ref = await self.series_books(series_id)
            ids = {b.id for b in ref.books}
            books = [b for b in books if b.id in ids]

        books = books[:limit]
        self._search_cache.set(key, books)
        log.debug("поиск книг %r: %d результатов", query, len(books))
        return books

    # ------------------------------------------------------------------ #
    # Выборки по автору / серии
    # ------------------------------------------------------------------ #

    async def author_books(self, author_id: int, *, limit: int | None = None) -> list[Book]:
        """Все книги автора, упорядоченные по серии и номеру в ней."""
        if (cached := self._author_books_cache.get(author_id)) is not None:
            return cached[:limit] if limit else cached

        html = await self._get(f"a/{int(author_id)}", allow_404=True)
        if html is None:
            return []
        author_name, books = _parse_author_page(html)
        if author_name:
            self._author_names[int(author_id)] = author_name

        # Сортировка как раньше в SQL: внесерийные в конец, дальше по имени
        # серии, номеру тома и названию.
        books.sort(
            key=lambda b: (
                b.series_name is None,
                (b.series_name or "").lower(),
                b.series_number if b.series_number is not None else 10**9,
                b.title.lower(),
            )
        )
        self._author_books_cache.set(author_id, books)
        log.debug("книги автора %s: %d", author_id, len(books))
        return books[:limit] if limit else books

    async def author_name(self, author_id: int) -> str:
        """Имя автора по id (пустая строка, если страница недоступна).

        Имя берётся с той же страницы ``/a/<id>``, что и книги, поэтому
        сначала стоит вызвать :meth:`author_books` — тогда запрос уже в кэше.
        """
        author_id = int(author_id)
        if (cached := self._author_names.get(author_id)) is not None:
            return cached
        if not await self.author_books(author_id):
            return ""
        return self._author_names.get(author_id, "")

    async def series_books(self, series_id: int) -> SeriesRef:
        """Книги серии в правильном порядке — по номеру тома из ``- N.``."""
        if (cached := self._series_cache.get(series_id)) is not None:
            return cached

        html = await self._get(f"s/{int(series_id)}", allow_404=True)
        if html is None:
            return SeriesRef(id=series_id, name="Серия не найдена", books=[])

        ref = _parse_series_page(html, series_id)
        # Порядок на странице серии не всегда совпадает с нумерацией: у «Гарри
        # Поттера» первым шёл 7-й том. Сортируем по номеру в серии, а если в
        # названии есть маркер тома — по нему (у многотомников он точнее).
        ref.books = sort_books_by_volume(ref.books)
        self._series_cache.set(series_id, ref)
        log.debug("серия %r (%s): %d книг", ref.name, series_id, len(ref.books))
        return ref

    async def series_of_author(self, author_id: int) -> list[SeriesHit]:
        """Все серии автора (по заголовкам серий на странице автора)."""
        html = await self._get(f"a/{int(author_id)}", allow_404=True)
        if html is None:
            return []

        series_names: dict[int, str] = {}
        for sid, name in re.findall(r'<a href="/s/(\d+)"><span[^>]*>(.*?)</span></a>', html, re.S):
            series_names.setdefault(int(sid), clean_spaces(_strip_tags(name)))

        counts: dict[int, int] = {}
        for match in _BOOK_ENTRY_RE.finditer(html):
            cb = match.group("cb")
            if cb and cb.startswith("-") and cb[1:].isdigit():
                counts[int(cb[1:])] = counts.get(int(cb[1:]), 0) + 1

        return [
            SeriesHit(id=sid, name=name, books_count=counts.get(sid, 0))
            for sid, name in series_names.items()
        ]

    # ------------------------------------------------------------------ #
    # Книги по id
    # ------------------------------------------------------------------ #

    async def get_book(self, book_id: int) -> Book:
        """Возвращает карточку книги по id (из кэша, если есть)."""
        if (cached := self._book_cache.get(book_id)) is not None:
            return cached
        books = await self.books_by_ids([book_id])
        if not books:
            raise BookNotFound(f"книга {book_id} не найдена")
        return books[0]

    async def books_by_ids(self, book_ids: Iterable[int]) -> list[Book]:
        """Пачка книг по id — каждая карточка грузится отдельным запросом."""
        ids = [int(i) for i in book_ids]
        if not ids:
            return []

        missing = [i for i in ids if self._book_cache.get(i) is None]
        if missing:
            # Грузим с ограниченным параллелизмом, но каждый запрос всё равно
            # проходит через троттлер, так что нагрузка на сайт не растёт.
            semaphore = asyncio.Semaphore(4)

            async def _load(book_id: int) -> None:
                async with semaphore:
                    html = await self._get(f"b/{book_id}", allow_404=True)
                    if html is None:
                        return
                    book = _parse_book_page(html, book_id)
                    self._book_cache.set(book_id, book)

            await asyncio.gather(*(_load(i) for i in missing))

        result: list[Book] = []
        for book_id in ids:
            book = self._book_cache.get(book_id)
            if book is not None:
                result.append(book)
        return result

    # ------------------------------------------------------------------ #
    # Скачивание fb2
    # ------------------------------------------------------------------ #

    def download_url(self, book_id: int, mirror: str | None = None) -> str:
        """URL для скачивания fb2 (по умолчанию — FLIBUSTA_DOWNLOAD_HOST)."""
        base = (mirror or self.settings.flibusta_download_host).rstrip("/")
        return f"{base}/b/{int(book_id)}/fb2"

    async def download_fb2(self, book_id: int, *, mirror: str | None = None) -> bytes:
        """Скачивает fb2 (в zip) по HTTP.

        Перебирает зеркала, делает несколько попыток с экспоненциальной паузой
        и джиттером. Возвращает сырые байты ответа — распаковкой занимается
        :func:`bot.convert.fb2.extract_fb2_from_zip`.
        """
        client = self._require_client()

        if mirror:
            mirrors = [mirror]
        else:
            # Сначала хост раздачи, потом активное/запасные зеркала, без дублей.
            order = [self.settings.flibusta_download_host, *self._candidate_mirrors()]
            mirrors = list(dict.fromkeys(order))
        last_error: Exception | None = None

        for attempt in range(1, self.settings.request_retries + 1):
            for base in mirrors:
                url = self.download_url(book_id, base)
                try:
                    response = await client.get(url)
                    if response.status_code == 404:
                        raise BookNotFound(f"книга {book_id} недоступна для скачивания")
                    response.raise_for_status()
                    data = response.content
                    if not data:
                        raise DownloadError(f"пустой ответ от {url}")
                    log.info(
                        "скачана книга %s: %.1f КБ с %s",
                        book_id,
                        len(data) / 1024,
                        base,
                    )
                    return data
                except BookNotFound:
                    raise
                except (httpx.HTTPError, DownloadError) as exc:
                    last_error = exc
                    log.warning(
                        "попытка %d/%d для книги %s с %s не удалась: %s",
                        attempt,
                        self.settings.request_retries,
                        book_id,
                        base,
                        exc,
                    )

            if attempt < self.settings.request_retries:
                delay = min(8.0, 1.5 ** attempt) + random.uniform(0, 0.5)
                await asyncio.sleep(delay)

        raise DownloadError(f"не удалось скачать книгу {book_id}: {last_error}")

    # ------------------------------------------------------------------ #
    # Диагностика
    # ------------------------------------------------------------------ #

    async def stats(self) -> dict[str, Any]:
        """Краткая статистика кэшей (для /stats в боте)."""
        return {
            "base_url": self.settings.flibusta_base_url,
            "active_mirror": self._active_mirror,
            "download_host": self.settings.flibusta_download_host,
            "cache": {
                "search": self._search_cache.stats(),
                "books": self._book_cache.stats(),
            },
        }

    def clear_cache(self) -> None:
        """Сбрасывает все кэши."""
        self._search_cache.clear()
        self._book_cache.clear()
        self._author_books_cache.clear()
        self._series_cache.clear()


# --------------------------------------------------------------------------- #
# Вспомогательные
# --------------------------------------------------------------------------- #


def _urlencode(text: str) -> str:
    """Кодирует запрос для query-строки (пробел → +)."""
    import urllib.parse

    return urllib.parse.quote_plus(text)


def _retry_after_seconds(value: str | None) -> float | None:
    """``Retry-After`` в секундах → число; None, если заголовка нет/не число."""
    if not value:
        return None
    try:
        seconds = float(value.strip())
    except ValueError:
        return None
    return max(0.0, min(seconds, 120.0))


def _score(name_norm: str, q: str) -> float:
    """Оценка совпадения: точное 1.0, иначе по близости строки.

    Флибуста уже отсортировала результат, поэтому точная величина менее важна;
    она лишь не даёт неточному совпадению обогнать автора/серию в классификаторе.
    """
    if q in name_norm:
        return 0.85
    tokens = q.split()
    if tokens and all(t in name_norm for t in tokens):
        return 0.7
    return 0.5
