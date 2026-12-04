"""Форматирование экранов бота в текст Telegram.

Экранов два, и оба устроены одинаково — «как на сайте Флибусты»:

* :func:`render_author_picker` — «нашлось несколько авторов, выбери нужного»;
* :func:`render_page` — страница списка книг: заголовок, номер страницы и
  книги, сгруппированные по сериям.

Книги в тексте **не перечисляются**. В Telegram кликнуть можно только по
кнопке, поэтому название книги и название серии живут в inline-клавиатуре
(:mod:`bot.ui.keyboards`). Текст сообщения — короткая шапка и две подсказки
вместо простыни на 4096 символов, которая обрывалась на середине списка.

:class:`PageView` — мост между рендером и клавиатурой: текст, книги страницы в
порядке показа и группы по сериям. По ним клавиатура строит кнопки, поэтому
номер на кнопке всегда совпадает с номером книги в выборке.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from html import escape
from math import ceil
from typing import Mapping

from bot.models import Author, Book
from bot.utils.text import clean_spaces, plural_ru, shorten, strip_series_suffix

__all__ = [
    "AUTHOR_IN_BUTTON_CHARS",
    "DEFAULT_PAGE_SIZE",
    "EMPTY_TEXT",
    "MAX_AUTHORS_IN_PICKER",
    "MAX_BUTTON_CHARS",
    "SERIES_HINT",
    "SINGLE_HINT",
    "BookGroup",
    "PageView",
    "author_label",
    "book_label",
    "count_label",
    "display_title",
    "format_download_start",
    "group_books",
    "needs_author_in_buttons",
    "render_author_picker",
    "render_page",
    "short_author",
]

# Сколько книг на одной странице списка. Одна книга — одна кнопка во всю
# ширину, поэтому 30 строк — это примерно два экрана телефона.
DEFAULT_PAGE_SIZE = 30

# Сколько авторов максимум попадает в список выбора (остальные — «и ещё N»).
# 20 — ровно столько отдаёт поиск Флибусты, то есть на практике не режем.
MAX_AUTHORS_IN_PICKER = 20

# Предел длины подписи кнопки: Telegram обрезает длинные подписи сам, но
# непредсказуемо — лучше обрезать по границе слова заранее.
MAX_BUTTON_CHARS = 60

# Сколько символов в подписи кнопки отдаём автору, когда он нужен. Дальше
# название перестало бы помещаться: девять «Не время умирать» различимы и по
# фамилии, а полное ФИО с отчеством всё равно не влезает целиком.
AUTHOR_IN_BUTTON_CHARS = 22

# Подсказки под шапкой: что вообще можно нажимать.
SINGLE_HINT = "📥 Нажми название книги — скачаю её в epub."
SERIES_HINT = "📚 Нажми название серии — покажу только её книги."

# Текст пустой выборки.
EMPTY_TEXT = "Книг не нашлось."


def count_label(count: int) -> str:
    """«883 книги» — число с правильным склонением."""
    return f"{count} {plural_ru(count, 'книга', 'книги', 'книг')}"


def display_title(book: Book) -> str:
    """Название книги для показа: без хвоста «(Серия #2)».

    На Флибусте название часто дублирует серию: «Приключения принца Иоганна
    Мекленбургского (Приключения принца Иоганна Мекленбургского #1)». В списке,
    где серия и так вынесена в заголовок группы, этот хвост — шум.
    """
    title = clean_spaces(book.title or "")
    stripped = strip_series_suffix(title)
    return stripped or title or "Без названия"


def author_label(author: Author) -> str:
    """Подпись кнопки автора: «Лев Николаевич Толстой · 880 книг»."""
    name = clean_spaces(author.name) or "Автор без имени"
    if author.books_count:
        return shorten(f"{name} · {count_label(author.books_count)}", limit=MAX_BUTTON_CHARS)
    return shorten(name, limit=MAX_BUTTON_CHARS)


def short_author(book: Book, *, limit: int = AUTHOR_IN_BUTTON_CHARS) -> str:
    """Короткая подпись автора для кнопки: фамилии, а не ФИО с отчеством.

    «Дмитрий Валентинович Янковский, Андрей Леонидович Звонков» в кнопку не
    влезает и не нужен: различить книги помогают фамилии. Больше трёх авторов
    сворачиваются в «Янковский, Звонков +2».
    """
    names = [clean_spaces(name).split() for name in book.authors]
    surnames = [parts[-1] for parts in names if parts]
    if not surnames:
        return ""
    if len(surnames) > 2:
        shown = surnames[:2]
        return shorten(f"{', '.join(shown)} +{len(surnames) - 2}", limit=limit)
    return shorten(", ".join(surnames), limit=limit)


def book_label(book: Book, number: int, *, with_author: bool = False) -> str:
    """Подпись кнопки книги: «17. Название» (+ автор и пометка про djvu/pdf).

    ``with_author`` нужен там, где в одном списке лежат книги разных авторов:
    поиск по названию отдаёт девять строк «Не время умирать» подряд, и без
    автора непонятно, чем «1» отличается от «2». На странице автора подпись
    автора — шум на 883 кнопках, поэтому по умолчанию выключена.

    Пометки добавляются после обрезки названия, иначе ``shorten`` съел бы их
    у длинных названий — а именно для книг без fb2 пометка важнее всего.
    """
    prefix = f"{number}. "
    marker = " · только djvu/pdf" if book.only_other_formats else ""
    author = ""
    if with_author:
        name = short_author(book)
        if name:
            author = f" · {name}"
    limit = MAX_BUTTON_CHARS - len(prefix) - len(marker) - len(author)
    title = shorten(display_title(book), limit=max(8, limit))
    return f"{prefix}{title}{marker}{author}"


@dataclass(slots=True)
class BookGroup:
    """Книги одной серии внутри страницы (``series=None`` — вне серий)."""

    series: str | None
    series_id: int | None = None
    # Позиция серии в выборке — по ней кнопка «📚 серия» включает фильтр.
    # -1 значит «фильтровать нечем» (книги вне серий или серия неизвестна).
    index: int = -1
    # Сколько книг этой серии во всей выборке, а не только на странице.
    total: int = 0
    books: list[Book] = field(default_factory=list)


@dataclass(slots=True)
class PageView:
    """Готовая страница списка книг: текст + книги + группы по сериям."""

    text: str
    numbered: list[Book]
    groups: list[BookGroup]
    first_number: int
    page: int
    total_pages: int
    total_books: int
    # Показывать ли заголовки серий: они нужны, только когда групп больше
    # одной, иначе «серия» — это и есть весь экран.
    show_series: bool = False
    # Показывать ли автора в подписи книги: нужно, когда в списке лежат книги
    # разных авторов (поиск по названию), иначе «1.» и «2.» неразличимы.
    show_author: bool = False


# --------------------------------------------------------------------------- #
# Группировка по сериям
# --------------------------------------------------------------------------- #


def group_books(
    chunk: list[Book],
    *,
    all_books: list[Book] | None = None,
    series_index: Mapping[str, int] | None = None,
) -> list[BookGroup]:
    """Собирает книги страницы в группы по серии, сохраняя порядок.

    ``all_books`` — вся выборка (для счётчика «· 11» у серии, которая
    продолжается на следующей странице), ``series_index`` — карта
    «название серии → её позиция в выборке» для callback'а фильтра.
    """
    totals: dict[str | None, int] = {}
    for book in all_books if all_books is not None else chunk:
        key = book.series_name or None
        totals[key] = totals.get(key, 0) + 1

    index = series_index or {}
    groups: dict[str | None, BookGroup] = {}
    for book in chunk:
        key = book.series_name or None
        group = groups.get(key)
        if group is None:
            group = BookGroup(
                series=key,
                series_id=book.series_id,
                index=index.get(key, -1) if key else -1,
                total=totals.get(key, 1),
            )
            groups[key] = group
        group.books.append(book)
    return list(groups.values())


# --------------------------------------------------------------------------- #
# Страница списка книг
# --------------------------------------------------------------------------- #


def needs_author_in_buttons(books: list[Book]) -> bool:
    """Разные ли авторы у книг списка — надо ли подписывать автора в кнопках.

    Поиск по названию отдаёт книги разных людей: девять «Не время умирать»
    подряд, и без автора не понять, какая из них чья. На странице автора или
    серии автор один — там подпись была бы повтором на каждой кнопке.
    """
    keys: set[str] = set()
    for book in books:
        keys.add(short_author(book).casefold())
        if len(keys) > 1:
            return True
    return False


def render_page(
    books: list[Book],
    *,
    header: str = "",
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    hint: str | None = SINGLE_HINT,
    series_hint: str | None = SERIES_HINT,
    series_index: Mapping[str, int] | None = None,
    show_series: bool | None = None,
    show_author: bool | None = None,
) -> PageView:
    """Страница списка книг: шапка, «страница N из M» и подсказки.

    Нумерация сквозная по всему списку (на второй странице — 31, 32, …), чтобы
    номер книги не зависел от страницы. Порядок книг задан вызывающим (серия —
    по номеру тома, автор — по серии), алфавит его бы сломал.

    ``show_author`` по умолчанию решается по самому списку: если авторов
    несколько, подпись включается — иначе девять «Не время умирать» неотличимы.
    """
    size = max(1, int(page_size))
    total = len(books)
    total_pages = max(1, ceil(total / size))
    page = min(max(1, int(page)), total_pages)
    start = (page - 1) * size
    chunk = books[start : start + size]

    groups = group_books(chunk, all_books=books, series_index=series_index)
    if show_series is None:
        show_series = len(groups) > 1
    if show_author is None:
        show_author = needs_author_in_buttons(books)

    lines: list[str] = []
    if header:
        lines.append(escape(header))
    if total_pages > 1:
        lines.append(
            f"📄 Страница {page} из {total_pages} · "
            f"книги {start + 1}–{start + len(chunk)}"
        )
    if not chunk:
        lines.append(EMPTY_TEXT)
    else:
        lines.append("")
        if series_hint and show_series and any(group.series for group in groups):
            lines.append(series_hint)
        if hint:
            lines.append(hint)

    numbered = [book for group in groups for book in group.books]
    return PageView(
        text="\n".join(lines),
        numbered=numbered,
        groups=groups,
        first_number=start + 1,
        page=page,
        total_pages=total_pages,
        total_books=total,
        show_series=show_series,
        show_author=show_author,
    )


# --------------------------------------------------------------------------- #
# Выбор автора
# --------------------------------------------------------------------------- #


def render_author_picker(
    authors: list[Author],
    query: str,
    *,
    limit: int = MAX_AUTHORS_IN_PICKER,
) -> tuple[str, list[Author]]:
    """«Нашлось несколько авторов» — шапка для списка кнопок-авторов.

    Возвращает текст и ровно тех авторов, которые попадут в кнопки.
    """
    shown = authors[: max(1, limit)]
    count = len(authors)
    lines = [
        f"По запросу «{escape(query)}» нашлось {count} "
        f"{plural_ru(count, 'автор', 'автора', 'авторов')}. Выбери нужного:",
    ]
    if count > len(shown):
        lines.append(
            f"… и ещё {count - len(shown)} — уточни запрос, "
            "добавив имя: «Лев Толстой»"
        )
    lines.append("")
    lines.append("✍️ Нажми имя автора — покажу его книги.")
    return "\n".join(lines), shown


# --------------------------------------------------------------------------- #
# Скачивание
# --------------------------------------------------------------------------- #


def format_download_start(plan_title: str, count: int) -> str:
    """Сообщение перед началом сборки epub."""
    return (
        f"⏳ Собираю «{escape(plan_title)}» — {count} "
        f"{plural_ru(count, 'файл', 'файла', 'файлов')}. Это займёт время."
    )
