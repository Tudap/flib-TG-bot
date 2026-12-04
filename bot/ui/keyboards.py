"""Inline-клавиатуры бота.

Колбэки компактны (Telegram ограничивает ``callback_data`` 64 байтами) и
используют короткие префиксы:

* ``a:<author_id>``          — показать книги автора (в т. ч. из списка выбора);
* ``se:<series_id>``         — показать книги серии;
* ``sf:<token>:<index>``     — отфильтровать текущий список по серии
  (``-1`` — снять фильтр, «← Все книги»);
* ``alt:<token>:<kind>``     — перетрактовать запрос (альтернатива);
* ``pg:<token>:<page>``      — перейти на страницу списка;
* ``dl:<token>:<mode>``      — скачать книги текущей страницы в режиме ``mode``;
* ``bk:<token>:<book_id>``   — скачать ровно одну книгу из выборки;
* ``noop``                   — заголовок группы, по которому нечего открывать;
* ``cancel``                 — отмена.

Пользовательский ввод в callback не попадает напрямую — только числовые id и
токены, сгенерированные нами.

Раскладка повторяет страницу Флибусты: заголовок серии — отдельная кнопка
(по ней открываются только книги этой серии), под ним книги во всю ширину,
чтобы название было видно целиком, а не «1», «2», «3».
"""

from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.models import Author, Book
from bot.ui.formatting import (
    MAX_BUTTON_CHARS,
    PageView,
    author_label,
    book_label,
)
from bot.utils.text import shorten

__all__ = [
    "author_buttons",
    "author_picker_keyboard",
    "book_buttons",
    "book_page_keyboard",
    "page_buttons",
]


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
    ]


def book_buttons(
    books: list[Book],
    token: str,
    *,
    start: int = 1,
    with_author: bool = False,
) -> list[list[InlineKeyboardButton]]:
    """Кнопки книг: по одной в ряд, с названием и сквозным номером.

    ``start`` — номер первой книги (на второй странице он равен 31). В callback
    кладём id книги, а не её позицию: выборка в store может быть шире показанной
    страницы. ``with_author`` — подписать автора (нужно в выдаче по названию,
    где рядом стоят книги разных людей).
    """
    return [
        [
            _btn(
                book_label(book, start + offset, with_author=with_author),
                f"bk:{token}:{book.id}",
            )
        ]
        for offset, book in enumerate(books)
    ]


def author_buttons(authors: list[Author]) -> list[list[InlineKeyboardButton]]:
    """Кнопки выбора автора: имя с числом книг, по одной в ряд."""
    return [
        [_btn(author_label(author), f"a:{author.id}")]
        for author in authors
        if author.id is not None
    ]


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


def _series_header(
    token: str,
    series: str | None,
    index: int,
    total: int,
    shown: int,
) -> InlineKeyboardButton:
    """Кнопка-заголовок группы: «📚 Серия · 11» или «📄 Вне серий · 2».

    Если серия не влезла на страницу целиком, в подписи видно «6 из 7» —
    иначе счётчик спорил бы с числом книг под заголовком.
    """
    if series is None:
        return _btn(f"📄 Вне серий · {total}", "noop")
    suffix = f" · {shown} из {total}" if shown < total else f" · {total}"
    label = shorten(f"📚 {series}{suffix}", limit=MAX_BUTTON_CHARS)
    if index < 0:
        # Серия известна по названию, но фильтровать по ней нечем.
        return _btn(label, "noop")
    return _btn(label, f"sf:{token}:{index}")


def book_page_keyboard(
    token: str,
    view: PageView,
    *,
    bulk: bool = True,
    back: bool = False,
    top: list[list[InlineKeyboardButton]] | None = None,
) -> InlineKeyboardMarkup:
    """Клавиатура страницы: серии и книги, листалка, пакетные режимы, отмена.

    ``top`` — дополнительные ряды сверху (альтернативы поиска, авторы),
    ``back`` — кнопка «← Все книги», когда включён фильтр по серии.
    """
    rows: list[list[InlineKeyboardButton]] = [list(row) for row in (top or [])]

    offset = 0
    for group in view.groups:
        if view.show_series:
            rows.append(
                [
                    _series_header(
                        token,
                        group.series,
                        group.index,
                        group.total,
                        len(group.books),
                    )
                ]
            )
        rows.extend(
            book_buttons(
                group.books,
                token,
                start=view.first_number + offset,
                with_author=view.show_author,
            )
        )
        offset += len(group.books)

    rows.extend(page_buttons(token, view.page, view.total_pages))
    if bulk and len(view.numbered) > 1:
        rows.extend(_bulk_rows(token, len(view.numbered)))
    if back:
        rows.append([_btn("← Все книги", f"sf:{token}:-1")])
    rows.append([_btn("❌ Отмена", "cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def author_picker_keyboard(authors: list[Author]) -> InlineKeyboardMarkup:
    """Клавиатура выбора автора: имена и отмена."""
    rows = author_buttons(authors)
    rows.append([_btn("❌ Отмена", "cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)
