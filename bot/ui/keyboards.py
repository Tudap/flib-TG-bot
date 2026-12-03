"""Inline-клавиатуры бота.

Колбэки компактны (Telegram ограничивает ``callback_data`` 64 байтами) и
используют короткие префиксы:

* ``a:<author_id>``          — показать книги автора (в т. ч. из списка выбора);
* ``se:<series_id>``         — показать книги серии;
* ``alt:<token>:<kind>``     — перетрактовать запрос (альтернатива);
* ``pg:<token>:<page>``      — перейти на страницу списка;
* ``dl:<token>:<mode>``      — скачать книги текущей страницы в режиме ``mode``;
* ``bk:<token>:<book_id>``   — скачать ровно одну книгу из выборки;
* ``cancel``                 — отмена.

Пользовательский ввод в callback не попадает напрямую — только числовые id и
токены, сгенерированные нами.
"""

from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.models import Author, Book, SearchOutcome
from bot.ui.formatting import PageView

__all__ = [
    "author_buttons",
    "author_picker_keyboard",
    "book_buttons",
    "book_page_keyboard",
    "download_keyboard",
    "page_buttons",
    "search_keyboard",
    "series_keyboard",
    "author_books_keyboard",
]

# Сколько кнопок-номеров ставим в один ряд.
BOOKS_PER_ROW = 6

# Сколько кнопок-авторов ставим в один ряд.
AUTHORS_PER_ROW = 5


def _btn(text: str, callback_data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=callback_data)


def _bulk_rows(token: str, count: int) -> list[list[InlineKeyboardButton]]:
    """Ряды «пакетных» режимов скачивания для текущей страницы.

    Счётчик в подписи важен: режим скачивает ровно то, что видно на странице,
    а не весь список автора (у Толстого 883 книги — их не скачать одним разом).
    """
    return [
        [
            _btn(f"📄 По одному ({count})", f"dl:{token}:separate"),
            _btn(f"📕 Одной книгой ({count})", f"dl:{token}:merge"),
        ],
        [_btn("📚 Тома вместе", f"dl:{token}:merge_volumes")],
    ]


def book_buttons(
    books: list[Book],
    token: str,
    *,
    start: int = 1,
    per_row: int = BOOKS_PER_ROW,
) -> list[list[InlineKeyboardButton]]:
    """Ряды кнопок-номеров «1», «2», … — по одной книге на кнопку.

    Номер кнопки совпадает с номером строки в тексте сообщения: ``books`` —
    это ровно тот список, который вернул рендер, а ``start`` — номер первой
    книги (на второй странице он равен 31). В callback кладём id книги, а не
    её позицию: выборка в store может быть шире показанной страницы.
    """
    rows: list[list[InlineKeyboardButton]] = []
    for offset in range(0, len(books), max(1, per_row)):
        chunk = books[offset : offset + per_row]
        rows.append(
            [
                _btn(str(start + offset + index), f"bk:{token}:{book.id}")
                for index, book in enumerate(chunk)
            ]
        )
    return rows


def author_buttons(
    authors: list[Author],
    *,
    per_row: int = AUTHORS_PER_ROW,
) -> list[list[InlineKeyboardButton]]:
    """Ряды кнопок-номеров для выбора автора."""
    rows: list[list[InlineKeyboardButton]] = []
    for offset in range(0, len(authors), max(1, per_row)):
        chunk = authors[offset : offset + per_row]
        rows.append(
            [
                _btn(str(offset + index + 1), f"a:{author.id}")
                for index, author in enumerate(chunk)
                if author.id is not None
            ]
        )
    return [row for row in rows if row]


def page_buttons(
    token: str,
    page: int,
    total_pages: int,
) -> list[list[InlineKeyboardButton]]:
    """Ряд «◀ 2/30 ▶»: только рабочие стрелки и индикатор страницы.

    На первой странице «◀» не показываем — мёртвые кнопки только путают.
    """
    if total_pages <= 1:
        return []
    row: list[InlineKeyboardButton] = []
    if page > 1:
        row.append(_btn("◀", f"pg:{token}:{page - 1}"))
    row.append(_btn(f"{page}/{total_pages}", f"pg:{token}:{page}"))
    if page < total_pages:
        row.append(_btn("▶", f"pg:{token}:{page + 1}"))
    return [row]


def book_page_keyboard(
    token: str,
    view: PageView,
    *,
    bulk: bool = True,
) -> InlineKeyboardMarkup:
    """Клавиатура страницы: номера книг, листалка, пакетные режимы, отмена."""
    rows = book_buttons(view.numbered, token, start=view.first_number)
    rows.extend(page_buttons(token, view.page, view.total_pages))
    if bulk and len(view.numbered) > 1:
        rows.extend(_bulk_rows(token, len(view.numbered)))
    rows.append([_btn("❌ Отмена", "cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def author_picker_keyboard(authors: list[Author]) -> InlineKeyboardMarkup:
    """Клавиатура выбора автора: только номера и отмена."""
    rows = author_buttons(authors)
    rows.append([_btn("❌ Отмена", "cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def search_keyboard(
    outcome: SearchOutcome,
    token: str,
    books: list[Book] | None = None,
) -> InlineKeyboardMarkup:
    """Клавиатура результата поиска.

    По умолчанию предлагает режимы скачивания для найденного; для автора —
    кнопки по сериям и «показать книги», для серии — «показать книги серии».
    ``books`` — пронумерованный список из ``render_outcome``: под ним
    появляются кнопки скачивания отдельных книг.
    """
    rows: list[list[InlineKeyboardButton]] = []

    # Альтернативные трактовки («искать как серию» и т. п.).
    for alt in outcome.alternatives[:3]:
        rows.append([_btn(f"🔍 Искать как {alt.label}", f"alt:{token}:{alt.value}")])

    if outcome.authors:
        author = outcome.authors[0]
        if author.id is not None:
            rows.append([_btn("📚 Показать все книги автора", f"a:{author.id}")])

    # Серии — отдельными кнопками, чтобы можно было скачать серию целиком.
    for ref in outcome.series[:5]:
        if ref.id is None:
            continue
        rows.append([_btn(f"📚 {ref.name} ({ref.count})", f"se:{ref.id}")])

    # Скачивание одной книги — сразу под списком, до «пакетных» режимов.
    if books:
        rows.extend(book_buttons(books, token))

    # Режимы скачивания — если есть из чего скачивать.
    if books and len(books) > 1:
        rows.extend(_bulk_rows(token, len(books)))

    rows.append([_btn("❌ Отмена", "cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def author_books_keyboard(
    author_id: int,
    token: str,
    books: list[Book] | None = None,
) -> InlineKeyboardMarkup:
    """Клавиатура списка книг автора (без пагинации — совместимость)."""
    rows: list[list[InlineKeyboardButton]] = []
    if books:
        rows.extend(book_buttons(books, token))
    if books and len(books) > 1:
        rows.extend(_bulk_rows(token, len(books)))
    rows.append([_btn("❌ Отмена", "cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def series_keyboard(
    series_id: int,
    token: str,
    books: list[Book] | None = None,
) -> InlineKeyboardMarkup:
    """Клавиатура после «показать серию»."""
    return author_books_keyboard(series_id, token, books)


def download_keyboard(
    token: str,
    books: list[Book] | None = None,
) -> InlineKeyboardMarkup:
    """Клавиатура списка книг: номера + пакетные режимы (без пагинации)."""
    rows: list[list[InlineKeyboardButton]] = []
    if books:
        rows.extend(book_buttons(books, token))
    if books and len(books) > 1:
        rows.extend(_bulk_rows(token, len(books)))
    rows.append([_btn("❌ Отмена", "cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)
