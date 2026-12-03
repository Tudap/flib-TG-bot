"""Форматирование экранов бота в текст Telegram.

Экранов три:

* :func:`render_author_picker` — «нашлось несколько авторов, выбери нужного»
  (когда запрос — фамилия, которую носят разные люди);
* :func:`render_page` — страница списка книг автора/серии: заголовок, номер
  страницы и до ``page_size`` книг;
* :func:`render_outcome` — результат поиска по названию/неоднозначному
  запросу (пояснение, серии, отдельные книги).

Общее правило: рендер возвращает текст **и** книги в порядке нумерации. По
этому списку UI строит кнопки-номера, поэтому номер на кнопке всегда совпадает
с номером строки в сообщении.

Ограничения Telegram, которые учитывает рендер:

* не больше 4096 символов в сообщении — длинный список аккуратно обрезается
  (бюджет :data:`MAX_TEXT_CHARS`), а обрезанные книги не получают ни номера,
  ни кнопки;
* у книги с длинным названием ``shorten`` не должен разрезать HTML-сущность
  пополам — поэтому экранируем уже обрезанную строку.
"""

from __future__ import annotations

from dataclasses import dataclass
from html import escape
from math import ceil

from bot.grouping.volumes import group_volumes
from bot.models import Author, Book, SearchKind, SearchOutcome, SeriesRef, VolumeGroup
from bot.utils.text import plural_ru, shorten

__all__ = [
    "CAPPED_NOTE",
    "DEFAULT_PAGE_SIZE",
    "MAX_AUTHORS_IN_PICKER",
    "MAX_NUMBERED_BOOKS",
    "MAX_TEXT_CHARS",
    "SINGLE_HINT",
    "PageView",
    "render_author_picker",
    "render_outcome",
    "render_page",
    "render_books",
    "format_outcome",
    "format_download_start",
    "format_series",
    "format_book",
    "format_volume_group",
]

# Сколько книг на одной странице списка. 30 строк по ~60 символов — это около
# 1800 символов, комфортно читается на телефоне и оставляет место заголовку.
DEFAULT_PAGE_SIZE = 30

# Сколько книг максимум нумеруем на экране поиска (там нет пагинации: полный
# список доступен через кнопку серии/автора).
MAX_NUMBERED_BOOKS = DEFAULT_PAGE_SIZE

# Бюджет текста с запасом от лимита Telegram (4096 символов).
MAX_TEXT_CHARS = 3800

# Сколько книг показываем внутри одной серии на экране поиска.
MAX_SERIES_BOOKS = 12

# Сколько томов показываем внутри одной группы томов.
MAX_GROUP_BOOKS = 8

# Сколько авторов максимум попадает в список выбора (остальные — «и ещё N»).
# 20 — ровно столько отдаёт поиск Флибусты, то есть на практике не режем.
MAX_AUTHORS_IN_PICKER = 20

# Подсказка под списком: как скачать ровно одну книгу.
SINGLE_HINT = "⬇️ Нажми номер — скачаю ровно эту книгу."

# Пояснение, если список не влез в сообщение.
TRUNCATED_NOTE = "… список сокращён: не всё влезло в одно сообщение."

# Пояснение, если книг больше, чем помещается нумерованных кнопок.
CAPPED_NOTE = (
    "… остальные книги показаны без номера: нажми «📚 серия» выше "
    "или уточни запрос, чтобы получить полный список со страницами."
)


@dataclass(slots=True)
class PageView:
    """Готовая страница списка книг: текст + книги для кнопок-номеров."""

    text: str
    numbered: list[Book]
    first_number: int
    page: int
    total_pages: int
    total_books: int


# --------------------------------------------------------------------------- #
# Строки о книгах
# --------------------------------------------------------------------------- #


def format_book(
    book: Book,
    *,
    number: int | None = None,
    show_author: bool = True,
) -> str:
    """Одна строка о книге: «1. Название — Автор (Год, Серия #N)».

    ``show_author=False`` — для страницы, где все книги одного автора: имя в
    каждой строке только съедает место (у Толстого «— Лев Николаевич
    Толстой» повторяется 715 раз).

    Текст уходит в Telegram с ``parse_mode=HTML``, поэтому результат
    экранируется: в названиях книг регулярно встречаются ``&`` и ``<``.
    Экранирование идёт **после** обрезки, иначе ``shorten`` может разрезать
    HTML-сущность пополам и Telegram отклонит сообщение.
    """
    parts = [f"{number}. " if number is not None else ""]
    parts.append(book.title)
    if show_author and book.authors_line != "автор неизвестен":
        parts.append(f" — {book.authors_line}")
    if book.only_other_formats:
        # На Флибусте есть книги только в djvu/pdf — из них epub не собрать.
        parts.append(" · только djvu/pdf")
    meta = []
    if book.year:
        meta.append(book.year)
    if book.series_name and book.series_number is not None:
        meta.append(f"{book.series_name} #{book.series_number}")
    if meta:
        parts.append(f" ({', '.join(meta)})")
    return escape(shorten("".join(parts), limit=200))


def _series_header(ref: SeriesRef) -> str:
    return (
        f"📚 Серия «{escape(ref.name)}» — {ref.count} "
        f"{plural_ru(ref.count, 'книга', 'книги', 'книг')}"
    )


def _books_header(books: list[Book], *, kind: SearchKind | None, series_name: str | None) -> str:
    """Заголовок страницы, когда его не передали явно."""
    count = len(books)
    if series_name:
        return (
            f"📚 Серия «{series_name}» — {count} "
            f"{plural_ru(count, 'книга', 'книги', 'книг')}"
        )
    if kind is SearchKind.AUTHOR and books:
        return (
            f"✍️ {books[0].authors_line} — {count} "
            f"{plural_ru(count, 'книга', 'книги', 'книг')}"
        )
    return f"Найдено: {count} {plural_ru(count, 'книга', 'книги', 'книг')}"


# --------------------------------------------------------------------------- #
# Сборка текста с бюджетом
# --------------------------------------------------------------------------- #


class _Lines:
    """Построитель текста сообщения с учётом лимита Telegram.

    Каждая строка добавляется отдельно, поэтому бюджет проверяется точно:
    если строка не влезает, она не попадает в текст — и книга, которой она
    принадлежит, не попадает в ``numbered`` (то есть не получает кнопку).
    """

    def __init__(self, limit: int = MAX_TEXT_CHARS) -> None:
        self._parts: list[str] = []
        self._used = 0
        self._limit = limit
        self.truncated = False

    def add(self, line: str) -> bool:
        """Добавляет строку; False — если места уже нет."""
        cost = len(line) + (1 if self._parts else 0)
        if self._used + cost > self._limit:
            self.truncated = True
            return False
        self._parts.append(line)
        self._used += cost
        return True

    def blank(self) -> bool:
        return self.add("")

    def text(self) -> str:
        return "\n".join(self._parts)


def _add_book(
    out: _Lines,
    book: Book,
    numbered: list[Book],
    *,
    first: int = 1,
    show_author: bool = True,
) -> bool:
    """Добавляет строку книги, нумеруя её, если номер ещё не исчерпан.

    Возвращает False, если строка не влезла в сообщение. Номер выдаётся
    только вместе с реально показанной строкой — иначе кнопка «N» вела бы
    на книгу, которой пользователь не видит.
    """
    if len(numbered) >= MAX_NUMBERED_BOOKS:
        return out.add(format_book(book, show_author=show_author))
    line = format_book(book, number=first + len(numbered), show_author=show_author)
    if not out.add(line):
        return False
    numbered.append(book)
    return True


# --------------------------------------------------------------------------- #
# Страница списка книг
# --------------------------------------------------------------------------- #


def render_page(
    books: list[Book],
    *,
    header: str = "",
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    hint: str = SINGLE_HINT,
) -> PageView:
    """Страница списка книг: заголовок, «страница N из M» и до ``page_size`` книг.

    Нумерация сквозная по всему списку (на второй странице — 31, 32, …), чтобы
    номер книги не зависел от страницы. Тома одной книги внутри страницы
    группируются: «📖 Осколки клана (2 тома)» + две пронумерованные строки.
    """
    size = max(1, int(page_size))
    total = len(books)
    total_pages = max(1, ceil(total / size))
    page = min(max(1, int(page)), total_pages)
    start = (page - 1) * size
    chunk = books[start : start + size]

    out = _Lines()
    if header:
        out.add(escape(header))
    if total_pages > 1:
        out.add(
            f"📄 Страница {page} из {total_pages} · "
            f"книги {start + 1}–{start + len(chunk)}"
        )
    if not chunk:
        out.add("Книг не нашлось.")

    # Все книги одного автора — не повторяем его имя в каждой строке.
    show_author = len({book.authors_line for book in books}) > 1

    numbered: list[Book] = []
    stopped = False
    if chunk:
        out.blank()
        # reorder=False: порядок книг задан вызывающим (серия — по номеру
        # тома, автор — по серии), алфавит сломал бы его.
        for group in group_volumes(chunk, reorder=False):
            if group.is_multivolume and not out.add(f"📖 {escape(group.display_title)}"):
                stopped = True
                break
            for book in group.books:
                if not _add_book(
                    out, book, numbered, first=start + 1, show_author=show_author
                ):
                    stopped = True
                    break
            if stopped:
                break

    if stopped:
        out.add(TRUNCATED_NOTE)
    if numbered and hint:
        out.blank()
        out.add(hint)

    return PageView(
        text=out.text(),
        numbered=numbered,
        first_number=start + 1,
        page=page,
        total_pages=total_pages,
        total_books=total,
    )


def render_books(
    books: list[Book],
    *,
    kind: SearchKind | None = None,
    series_name: str | None = None,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> tuple[str, list[Book]]:
    """Список книг автора/серии (с группировкой томов) + порядок нумерации."""
    header = _books_header(books, kind=kind, series_name=series_name)
    view = render_page(books, header=header, page=page, page_size=page_size)
    return view.text, view.numbered


# --------------------------------------------------------------------------- #
# Выбор автора
# --------------------------------------------------------------------------- #


def render_author_picker(
    authors: list[Author],
    query: str,
    *,
    limit: int = MAX_AUTHORS_IN_PICKER,
) -> tuple[str, list[Author]]:
    """«Нашлось несколько авторов» — пронумерованный список для выбора.

    Возвращает текст и ровно тех авторов, которые получили номер (по ним
    строятся кнопки).
    """
    shown = authors[: max(1, limit)]
    out = _Lines()
    count = len(authors)
    out.add(
        f"По запросу «{escape(query)}» нашлось {count} "
        f"{plural_ru(count, 'автор', 'автора', 'авторов')}. "
        "Выбери нужного:"
    )
    out.blank()
    for number, author in enumerate(shown, start=1):
        suffix = ""
        if author.books_count:
            suffix = (
                f" — {author.books_count} "
                f"{plural_ru(author.books_count, 'книга', 'книги', 'книг')}"
            )
        if not out.add(f"{number}. {escape(author.name)}{suffix}"):
            break
    if count > len(shown):
        out.add(
            f"… и ещё {count - len(shown)} — уточни запрос, "
            "добавив имя: «Лев Толстой»"
        )
    out.blank()
    out.add("⬇️ Нажми номер автора — покажу его книги.")
    return out.text(), shown


# --------------------------------------------------------------------------- #
# Результат поиска
# --------------------------------------------------------------------------- #


def render_outcome(
    outcome: SearchOutcome,
    *,
    max_items: int = 15,
) -> tuple[str, list[Book]]:
    """Текст ответа на поиск + книги в порядке нумерации (для кнопок «N»)."""
    out = _Lines()
    numbered: list[Book] = []
    shown: set[int] = set()
    capped = False

    out.add(escape(outcome.explanation) if outcome.explanation else "Вот что нашлось:")

    if outcome.authors:
        out.blank()
        for author in outcome.authors[:3]:
            count = author.books_count
            suffix = (
                f" — {count} {plural_ru(count or 0, 'книга', 'книги', 'книг')}"
                if count
                else ""
            )
            if not out.add(f"✍️ {escape(author.name)}{suffix}"):
                break

    stopped = False
    for ref in outcome.series[:max_items]:
        out.blank()
        if not out.add(_series_header(ref)):
            stopped = True
            break
        for book in ref.books[:MAX_SERIES_BOOKS]:
            shown.add(book.id)
            if len(numbered) >= MAX_NUMBERED_BOOKS:
                capped = True
            if not _add_book(out, book, numbered):
                stopped = True
                break
        if stopped:
            break
        if ref.count > MAX_SERIES_BOOKS:
            if not out.add(f"… и ещё {ref.count - MAX_SERIES_BOOKS}"):
                stopped = True
                break

    if not stopped:
        # Книги вне серий (или совпадения по названию, не попавшие в серию).
        # Дубли с уже показанными книгами отбрасываем: у поиска по названию
        # outcome.books и outcome.series часто содержат одни и те же книги.
        extra = [book for book in outcome.books if book.id not in shown][:max_items]
        if extra:
            out.blank()
            if out.add("📚 Отдельные книги:"):
                for book in extra:
                    if len(numbered) >= MAX_NUMBERED_BOOKS:
                        capped = True
                    if not _add_book(out, book, numbered):
                        stopped = True
                        break

    if stopped:
        out.add(TRUNCATED_NOTE)
    elif capped:
        out.add(CAPPED_NOTE)

    if numbered:
        out.blank()
        out.add(SINGLE_HINT)

    return out.text(), numbered


def format_outcome(outcome: SearchOutcome, *, max_items: int = 15) -> str:
    """Главный текст ответа на поиск (без списка книг для кнопок)."""
    return render_outcome(outcome, max_items=max_items)[0]


# --------------------------------------------------------------------------- #
# Совместимость: одиночные блоки
# --------------------------------------------------------------------------- #


def format_series(
    ref: SeriesRef,
    *,
    max_books: int = MAX_SERIES_BOOKS,
    numbered: list[Book] | None = None,
) -> str:
    """Описание серии с первыми книгами в порядке нумерации."""
    bucket: list[Book] = [] if numbered is None else numbered
    out = _Lines()
    out.add(_series_header(ref))
    for book in ref.books[:max_books]:
        if not _add_book(out, book, bucket):
            break
    if ref.count > max_books:
        out.add(f"… и ещё {ref.count - max_books}")
    return out.text()


def format_volume_group(
    group: VolumeGroup,
    *,
    max_books: int = MAX_GROUP_BOOKS,
    numbered: list[Book] | None = None,
) -> str:
    """Одна группа томов: «📖 Название (3 тома)» + тома списком."""
    bucket: list[Book] = [] if numbered is None else numbered
    out = _Lines()
    if group.is_multivolume:
        out.add(f"📖 {escape(group.display_title)}")
        for book in group.books[:max_books]:
            if not _add_book(out, book, bucket):
                break
        return out.text()
    if not group.books:
        return escape(group.display_title)
    _add_book(out, group.books[0], bucket)
    return out.text()


def format_download_start(plan_title: str, count: int) -> str:
    """Сообщение перед началом сборки epub."""
    return (
        f"⏳ Собираю «{escape(plan_title)}» — {count} "
        f"{plural_ru(count, 'файл', 'файла', 'файлов')}. Это займёт время."
    )
