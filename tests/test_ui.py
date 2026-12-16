"""Тесты UI-слоя: страницы, группировка по сериям, кнопки и скачивание.

Экран списка книг устроен «как на сайте»: текст — короткая шапка, а книги и
серии живут в кнопках. Поэтому тесты проверяют не строки вида «1. Книга», а
пары «подпись кнопки → callback».
"""

from __future__ import annotations

import pytest

from bot.models import (
    Author,
    Book,
    DownloadMode,
    SearchKind,
    SearchOutcome,
    SeriesRef,
)
from bot.ui.downloader import EpubResult, make_plans
from bot.ui.formatting import (
    DEFAULT_PAGE_SIZE,
    SINGLE_HINT,
    book_label,
    count_label,
    display_title,
    needs_author_in_buttons,
    render_author_picker,
    render_page,
)
from bot.ui.handlers import (
    _run_single,
    _show_books,
    _show_outcome,
    handle_page,
    handle_series_filter,
)
from bot.ui.keyboards import (
    author_picker_keyboard,
    book_buttons,
    book_page_keyboard,
    page_buttons,
)
from bot.ui.store import Selection, SelectionStore


def _book(book_id: int, title: str, **kwargs) -> Book:
    return Book(id=book_id, title=title, authors=["Автор"], **kwargs)


def _labels(markup) -> list[str]:
    return [btn.text for row in markup.inline_keyboard for btn in row]


def _payload(markup) -> dict[str, str]:
    return {
        btn.text: btn.callback_data
        for row in markup.inline_keyboard
        for btn in row
    }


# --------------------------------------------------------------------------- #
# Страница: нумерация и пагинация
# --------------------------------------------------------------------------- #


def test_render_page_paginates_and_numbers_globally():
    books = [_book(i, f"Книга {i}") for i in range(1, 76)]

    view = render_page(books, header="✍️ Автор — 75 книг", page=2, page_size=30)

    assert view.total_pages == 3
    assert view.page == 2
    assert view.first_number == 31
    assert [b.id for b in view.numbered] == list(range(31, 61))
    assert "Страница 2 из 3" in view.text
    assert "книги 31–60" in view.text


def test_render_page_clamps_out_of_range_page():
    books = [_book(i, f"Книга {i}") for i in range(1, 31)]

    view = render_page(books, page=99, page_size=30)

    assert view.page == 1
    assert view.total_pages == 1
    assert "Страница" not in view.text


def test_render_page_last_page_has_remainder():
    books = [_book(i, f"Книга {i}") for i in range(1, 76)]

    view = render_page(books, page=3, page_size=30)

    assert [b.id for b in view.numbered] == list(range(61, 76))
    assert view.first_number == 61
    assert "книги 61–75" in view.text


def test_render_page_empty_list():
    view = render_page([], header="✍️ Автор — 0 книг")

    assert view.numbered == []
    assert view.total_pages == 1
    assert "Книг не нашлось" in view.text


def test_render_page_text_is_short_and_has_no_book_titles():
    """Смысл переделки: в тексте нет простыни из названий — они в кнопках."""
    books = [_book(i, f"Очень длинное название книги {i}") for i in range(1, 31)]

    view = render_page(books, header="✍️ Автор — 30 книг")

    assert "Очень длинное название" not in view.text
    assert len(view.text) < 400
    assert SINGLE_HINT in view.text


# --------------------------------------------------------------------------- #
# Группировка по сериям
# --------------------------------------------------------------------------- #


def test_render_page_groups_books_by_series():
    books = [
        _book(1, "Юнга", series_name="Воздушные фрегаты", series_number=1),
        _book(2, "Пилот", series_name="Воздушные фрегаты", series_number=2),
        _book(3, "Великий герцог"),
    ]

    view = render_page(books, header="✍️ Автор", series_index={"Воздушные фрегаты": 0})

    assert [g.series for g in view.groups] == ["Воздушные фрегаты", None]
    assert [b.id for b in view.groups[0].books] == [1, 2]
    assert [b.id for b in view.groups[1].books] == [3]
    assert view.groups[0].index == 0
    assert view.groups[0].total == 2
    assert view.show_series is True


def test_render_page_hides_series_header_for_single_group():
    """Вся страница — одна серия: заголовок группы ничего не добавляет."""
    books = [_book(i, f"Том {i}", series_name="Война и мир") for i in range(1, 4)]

    view = render_page(books, header="📚 Серия «Война и мир» — 3 книги")

    assert len(view.groups) == 1
    assert view.show_series is False


def test_render_page_group_total_counts_whole_selection():
    """Серия продолжается на следующей странице — счётчик всё равно полный."""
    books = [_book(i, f"Книга {i}", series_name="Серия") for i in range(1, 46)]

    view = render_page(books, page=2, page_size=30, series_index={"Серия": 0})

    assert len(view.groups[0].books) == 15
    assert view.groups[0].total == 45


def test_render_page_keeps_given_book_order():
    """Серия идёт по номеру тома — алфавит внутри страницы недопустим."""
    books = [
        _book(1, "Философский камень", series_number=1),
        _book(2, "Тайная комната", series_number=2),
        _book(3, "Узник Азкабана", series_number=3),
    ]

    view = render_page(books, header="📚 Серия «Гарри Поттер»")

    assert [b.id for b in view.numbered] == [1, 2, 3]


# --------------------------------------------------------------------------- #
# Подписи книг
# --------------------------------------------------------------------------- #


def test_book_label_has_number_and_title():
    assert book_label(_book(1, "Юнга"), 7) == "7. Юнга"


def test_book_label_omits_author_by_default():
    """На странице автора его фамилия на каждой кнопке — шум."""
    book = Book(id=1, title="Юнга", authors=["Иван Валерьевич Оченков"])

    assert book_label(book, 1) == "1. Юнга"


def test_book_label_adds_author_when_requested():
    book = Book(id=1, title="Не время умирать", authors=["Джон Голд"])

    assert book_label(book, 1, with_author=True) == "1. Не время умирать · Голд"


def test_book_label_uses_surnames_of_all_coauthors():
    """ФИО с отчеством в кнопку не влезает, а различить книги хватает фамилий."""
    book = Book(
        id=1,
        title="Не время умирать",
        authors=["Дмитрий Валентинович Янковский", "Андрей Леонидович Звонков"],
    )

    assert book_label(book, 1, with_author=True) == (
        "1. Не время умирать · Янковский, Звонков"
    )


def test_book_label_folds_many_authors():
    book = Book(
        id=1,
        title="Сборник",
        authors=["Иван Петров", "Пётр Иванов", "Сидор Сидоров", "Анна Смирнова"],
    )

    assert book_label(book, 1, with_author=True).endswith("· Петров, Иванов +2")


def test_book_label_keeps_djvu_marker_with_author():
    book = Book(
        id=1, title="Анна Каренина", authors=["Лев Николаевич Толстой"],
        has_fb2=False, has_epub=False, formats_known=True,
    )

    label = book_label(book, 3, with_author=True)

    assert label == "3. Анна Каренина · только djvu/pdf · Толстой"


def test_book_label_with_author_fits_button_limit():
    book = Book(
        id=1, title="Очень длинное название " * 6, authors=["Иван Оченков"],
        has_fb2=False, has_epub=False, formats_known=True,
    )

    label = book_label(book, 1, with_author=True)

    assert len(label) <= 60
    assert label.endswith("только djvu/pdf · Оченков")


def test_needs_author_in_buttons_by_authors_not_by_title():
    """Девять одинаковых названий разных авторов — автора показать надо."""
    books = [
        Book(id=1, title="Не время умирать", authors=["Джон Голд"]),
        Book(id=2, title="Не время умирать", authors=["Евгений Сай"]),
    ]

    assert needs_author_in_buttons(books) is True
    assert needs_author_in_buttons([_book(i, f"Книга {i}") for i in range(1, 4)]) is False


def test_render_page_shows_author_only_for_mixed_list():
    mixed = [
        Book(id=1, title="Не время умирать", authors=["Джон Голд"]),
        Book(id=2, title="Не время умирать", authors=["Евгений Сай"]),
    ]
    single = [_book(1, "Юнга"), _book(2, "Пилот")]

    assert render_page(mixed).show_author is True
    assert render_page(single).show_author is False


def test_display_title_strips_series_suffix():
    book = _book(
        1,
        "Приключения принца Иоганна Мекленбургского "
        "(Приключения принца Иоганна Мекленбургского #1)",
        series_name="Приключения принца Иоганна Мекленбургского",
    )

    assert display_title(book) == "Приключения принца Иоганна Мекленбургского"


def test_book_label_marks_djvu_only():
    book = Book(
        id=1, title="Анна Каренина", authors=["Толстой"],
        has_fb2=False, has_epub=False, formats_known=True,
    )

    assert book_label(book, 3).endswith("только djvu/pdf")


def test_book_label_shortens_long_title_but_keeps_marker():
    book = Book(
        id=1, title="Очень длинное название " * 6, authors=["Автор"],
        has_fb2=False, has_epub=False, formats_known=True,
    )

    label = book_label(book, 1)

    assert len(label) <= 60
    assert label.endswith("только djvu/pdf")


def test_count_label_declines():
    assert count_label(1) == "1 книга"
    assert count_label(3) == "3 книги"
    assert count_label(11) == "11 книг"


# --------------------------------------------------------------------------- #
# Клавиатура страницы
# --------------------------------------------------------------------------- #


def test_book_buttons_use_book_ids_and_global_numbers():
    books = [_book(101, "Юнга"), _book(102, "Пилот")]

    rows = book_buttons(books, "tok", start=31)

    assert [row[0].text for row in rows] == ["31. Юнга", "32. Пилот"]
    assert [row[0].callback_data for row in rows] == ["bk:tok:101", "bk:tok:102"]


def test_book_buttons_sign_authors_for_mixed_lists():
    """Клавиатура страницы сама подписывает автора, когда авторы разные."""
    books = [
        Book(id=1, title="Не время умирать", authors=["Джон Голд"]),
        Book(id=2, title="Не время умирать", authors=["Евгений Сай"]),
    ]
    view = render_page(books, header="Понял, ищу по названию.")

    labels = _labels(book_page_keyboard("tok", view))

    assert "1. Не время умирать · Голд" in labels
    assert "2. Не время умирать · Сай" in labels


def test_series_header_button_filters_by_index():
    books = [
        _book(1, "Юнга", series_name="Воздушные фрегаты"),
        _book(2, "Великий герцог"),
    ]
    view = render_page(books, series_index={"Воздушные фрегаты": 0})

    payload = _payload(book_page_keyboard("tok", view))

    assert payload["📚 Воздушные фрегаты · 1"] == "sf:tok:0"


def test_series_header_is_clickable_even_without_filter():
    """Серия без id всё равно даёт заголовок, но нажимать в нём нечего."""
    books = [
        _book(1, "Юнга", series_name="Серия"),
        _book(2, "Другая"),
    ]
    view = render_page(books, series_index={})

    payload = _payload(book_page_keyboard("tok", view))

    assert payload["📚 Серия · 1"] == "noop"


def test_book_page_keyboard_has_no_merge_volumes_button():
    view = render_page([_book(1, "A"), _book(2, "B")])

    labels = _labels(book_page_keyboard("tok", view))

    assert not any("Тома вместе" in label for label in labels)


def test_book_page_keyboard_bulk_labels_use_page_count():
    books = [_book(i, f"Книга {i}") for i in range(1, 46)]
    view = render_page(books, page=2, page_size=30)

    labels = _labels(book_page_keyboard("tok", view))

    assert "📄 По одному (15)" in labels
    assert "📕 Одной книгой (15)" in labels


def test_book_page_keyboard_back_button_only_when_filtered():
    view = render_page([_book(1, "A")])

    assert "← Все книги" not in _labels(book_page_keyboard("tok", view))
    assert "← Все книги" in _labels(book_page_keyboard("tok", view, back=True))


def test_page_buttons_show_only_working_arrows():
    rows = page_buttons("tok", 1, 3)

    assert [btn.text for btn in rows[0]] == ["1/3", "▶"]
    assert rows[0][-1].callback_data == "pg:tok:2"


def test_page_buttons_middle_page_has_both_arrows():
    rows = page_buttons("tok", 2, 3)

    assert [btn.text for btn in rows[0]] == ["◀", "2/3", "▶"]


def test_callback_data_fits_telegram_limit():
    books = [_book(999_999, f"Книга {i}", series_name="Серия") for i in range(30)]
    view = render_page(books, series_index={"Серия": 0})

    for row in book_page_keyboard("a" * 12, view).inline_keyboard:
        for btn in row:
            assert len(btn.callback_data.encode()) <= 64


# --------------------------------------------------------------------------- #
# Выбор автора
# --------------------------------------------------------------------------- #


def test_render_author_picker_returns_shown_authors():
    authors = [
        Author(id=7171, name="Лев Николаевич Толстой", books_count=880),
        Author(id=20037, name="Алексей Николаевич Толстой", books_count=353),
    ]

    text, shown = render_author_picker(authors, "Толстой")

    assert [a.id for a in shown] == [7171, 20037]
    assert "нашлось 2 автора" in text
    assert "Нажми имя автора" in text


def test_render_author_picker_truncates_long_list():
    authors = [Author(id=i, name=f"Автор {i}", books_count=1) for i in range(1, 21)]

    text, shown = render_author_picker(authors, "Автор", limit=12)

    assert len(shown) == 12
    assert "… и ещё 8" in text


def test_author_picker_buttons_use_names_and_ids():
    authors = [
        Author(id=7171, name="Лев Николаевич Толстой", books_count=880),
        Author(id=20037, name="Алексей Николаевич Толстой", books_count=353),
    ]

    keyboard = author_picker_keyboard(authors)
    flat = [btn for row in keyboard.inline_keyboard for btn in row]

    assert flat[0].text == "Лев Николаевич Толстой · 880 книг"
    assert flat[1].text == "Алексей Николаевич Толстой · 353 книги"
    assert [btn.callback_data for btn in flat] == ["a:7171", "a:20037", "cancel"]


# --------------------------------------------------------------------------- #
# Экранирование
# --------------------------------------------------------------------------- #


def test_render_page_escapes_header():
    view = render_page([_book(1, "Книга")], header='Серия "A&B" <1>')

    assert "A&amp;B" in view.text
    assert "&lt;1&gt;" in view.text


def test_format_download_start_escapes_title():
    from bot.ui.formatting import format_download_start

    assert "&amp;" in format_download_start("Том & Джерри", 1)


# --------------------------------------------------------------------------- #
# Хранилище выборки и фильтр по серии
# --------------------------------------------------------------------------- #


def test_selection_page_books_slices_by_page():
    books = [_book(i, f"Книга {i}") for i in range(1, 76)]
    selection = Selection(books=books, page_size=30, page=2)

    assert selection.total_pages() == 3
    assert [b.id for b in selection.page_books()] == list(range(31, 61))


def test_selection_filter_narrows_books_and_pages():
    books = [
        _book(1, "Юнга", series_name="Фрегаты"),
        _book(2, "Пилот", series_name="Фрегаты"),
        _book(3, "Другое"),
    ]
    selection = Selection(books=books, page_size=30)
    selection.series_filter = "Фрегаты"

    assert selection.series_names() == ["Фрегаты"]
    assert [b.id for b in selection.visible_books()] == [1, 2]
    assert selection.total_pages() == 1


def test_selection_series_names_are_unique_and_ordered():
    books = [
        _book(1, "A", series_name="Первая"),
        _book(2, "B", series_name="Вторая"),
        _book(3, "C", series_name="Первая"),
    ]
    selection = Selection(books=books)

    assert selection.series_names() == ["Первая", "Вторая"]


# --------------------------------------------------------------------------- #
# Хендлеры без Telegram
# --------------------------------------------------------------------------- #


class _FakeMessage:
    def __init__(self) -> None:
        self.texts: list[str] = []
        self.markups: list[object] = []
        self.documents: list[tuple[bytes, str | None]] = []
        self.document_names: list[str] = []

    async def answer(self, text: str, **kwargs) -> None:
        self.texts.append(text)
        self.markups.append(kwargs.get("reply_markup"))

    async def answer_document(self, document, caption=None, **kwargs) -> None:
        self.documents.append((document.data, caption))
        # BufferedInputFile хранит имя, под которым Telegram покажет файл.
        self.document_names.append(getattr(document, "filename", ""))


class _EditableMessage(_FakeMessage):
    """Сообщение, умеющее edit_text — как настоящее сообщение Telegram."""

    def __init__(self) -> None:
        super().__init__()
        self.edits: list[tuple[str, object]] = []

    async def edit_text(self, text: str, **kwargs) -> None:
        self.edits.append((text, kwargs.get("reply_markup")))


class _FakeQuery:
    def __init__(self, data: str = "") -> None:
        self.data = data
        self.message = _EditableMessage()
        self.answers: list[str | None] = []

    async def answer(self, text: str | None = None, **kwargs) -> None:
        self.answers.append(text)


class _FakeSettings:
    books_per_page = 30
    max_books_per_request = 1000
    max_merge_books = 30


class _FakeCtx:
    def __init__(self, downloader=None, store: SelectionStore | None = None) -> None:
        self.downloader = downloader
        self.store = store or SelectionStore()
        self.settings = _FakeSettings()


class _FakeAPI:
    def __init__(self, books, name="Лев Николаевич Толстой", series=None) -> None:
        self._books = books
        self._name = name
        self._series = series
        self.author_calls: list[int] = []

    async def author_books(self, author_id: int):
        self.author_calls.append(author_id)
        return self._books

    async def author_name(self, author_id: int) -> str:
        return self._name

    async def series_books(self, series_id: int):
        return self._series


class _CtxWithApi(_FakeCtx):
    def __init__(self, api) -> None:
        super().__init__()
        self.api = api


@pytest.mark.asyncio
async def test_show_books_sends_header_and_clickable_titles():
    books = [
        _book(1, "Юнга", series_name="Фрегаты", series_number=1),
        _book(2, "Пилот", series_name="Фрегаты", series_number=2),
    ]
    ctx = _FakeCtx()
    message = _FakeMessage()

    await _show_books(ctx, message, books, kind=SearchKind.AUTHOR, title="Оченков")

    assert message.texts[0].startswith("✍️ Оченков — 2 книги")
    labels = _labels(message.markups[0])
    assert "1. Юнга" in labels and "2. Пилот" in labels
    # Серия в списке одна — заголовок группы не нужен, он ничего не различает.
    assert "📚 Фрегаты · 2" not in labels


@pytest.mark.asyncio
async def test_show_books_series_headers_between_groups():
    """Несколько серий — у каждой свой заголовок-кнопка."""
    books = [
        _book(1, "Юнга", series_name="Фрегаты"),
        _book(2, "Пилот", series_name="Фрегаты"),
        _book(3, "Великий герцог"),
    ]
    ctx = _FakeCtx()
    message = _FakeMessage()

    await _show_books(ctx, message, books, kind=SearchKind.AUTHOR, title="Оченков")

    labels = _labels(message.markups[0])
    assert labels.index("📚 Фрегаты · 2") < labels.index("1. Юнга")
    assert "📄 Вне серий · 1" in labels
    assert _payload(message.markups[0])["📚 Фрегаты · 2"].startswith("sf:")


@pytest.mark.asyncio
async def test_show_books_stores_full_list_and_page_size():
    books = [_book(i, f"Книга {i}") for i in range(1, 46)]
    ctx = _FakeCtx()
    message = _FakeMessage()

    await _show_books(ctx, message, books, kind=SearchKind.AUTHOR, title="Автор")

    assert "Страница 1 из 2" in message.texts[0]
    token = _payload(message.markups[0])["▶"].split(":")[1]
    selection = ctx.store.get(token)
    assert selection is not None
    assert len(selection.books) == 45
    assert selection.page_books()[0].id == 1


@pytest.mark.asyncio
async def test_header_count_reflects_dedupe():
    """Заголовок обещает столько книг, сколько реально в списке."""
    books = [
        _book(1, "Философский камень", series_name="Гарри Поттер", series_number=1),
        _book(2, "Философский камень", series_name="Гарри Поттер", series_number=1),
        _book(3, "Тайная комната", series_name="Гарри Поттер", series_number=2),
    ]
    ctx = _FakeCtx()
    message = _FakeMessage()

    await _show_books(ctx, message, books, kind=SearchKind.SERIES, title="Гарри Поттер")

    assert "— 2 книги" in message.texts[0]
    assert "3 книги" not in message.texts[0]


@pytest.mark.asyncio
async def test_show_outcome_with_single_author_sends_paged_books():
    books = [_book(i, f"Книга {i}") for i in range(1, 76)]
    outcome = SearchOutcome(
        kind=SearchKind.AUTHOR,
        query="Толстой",
        authors=[Author(id=7171, name="Лев Николаевич Толстой", books_count=75)],
        series=[SeriesRef(id=1, name="Серия", books=books)],
    )
    ctx = _FakeCtx()
    message = _FakeMessage()

    await _show_outcome(ctx, message, outcome)

    assert "Лев Николаевич Толстой" in message.texts[0]
    assert "Страница 1 из 3" in message.texts[0]
    labels = _labels(message.markups[0])
    assert "▶" in labels


@pytest.mark.asyncio
async def test_show_outcome_with_ambiguous_surname_sends_picker():
    outcome = SearchOutcome(
        kind=SearchKind.AUTHOR,
        query="Толстой",
        authors=[
            Author(id=7171, name="Лев Николаевич Толстой", books_count=880),
            Author(id=20037, name="Алексей Николаевич Толстой", books_count=353),
        ],
    )
    ctx = _FakeCtx()
    message = _FakeMessage()

    await _show_outcome(ctx, message, outcome)

    assert "Выбери нужного" in message.texts[0]
    labels = _labels(message.markups[0])
    assert labels[0].startswith("Лев Николаевич Толстой")


@pytest.mark.asyncio
async def test_show_outcome_by_title_sends_books_as_buttons():
    books = [_book(1, "Осколки клана"), _book(2, "Осколки клана. Том 2")]
    outcome = SearchOutcome(
        kind=SearchKind.TITLE,
        query="Осколки клана",
        explanation="Понял, ищу по названию: Осколки клана.",
        books=books,
    )
    ctx = _FakeCtx()
    message = _FakeMessage()

    await _show_outcome(ctx, message, outcome)

    assert "Понял, ищу по названию" in message.texts[0]
    labels = _labels(message.markups[0])
    assert "1. Осколки клана" in labels
    assert "2. Осколки клана. Том 2" in labels


@pytest.mark.asyncio
async def test_show_outcome_without_books_explains():
    outcome = SearchOutcome(
        kind=SearchKind.UNKNOWN,
        query="щщщ",
        explanation="По запросу «щщщ» ничего не нашлось. Попробуйте иначе.",
    )
    ctx = _FakeCtx()
    message = _FakeMessage()

    await _show_outcome(ctx, message, outcome)

    assert "ничего не нашлось" in message.texts[0]


# --------------------------------------------------------------------------- #
# Листалка и фильтр по серии
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_handle_page_edits_message_and_advances():
    books = [_book(i, f"Книга {i}") for i in range(1, 76)]
    ctx = _FakeCtx()
    token = ctx.store.put(
        Selection(books=books, page=1, page_size=30, header="✍️ Автор — 75 книг")
    )
    query = _FakeQuery(f"pg:{token}:2")

    await handle_page(ctx, query)

    assert len(query.message.edits) == 1
    text, markup = query.message.edits[0]
    assert "Страница 2 из 3" in text
    labels = _labels(markup)
    assert "31. Книга 31" in labels and "60. Книга 60" in labels
    assert query.answers[-1] == "Страница 2 из 3"
    assert ctx.store.get(token).page == 2


@pytest.mark.asyncio
async def test_handle_page_ignores_same_page():
    ctx = _FakeCtx()
    token = ctx.store.put(
        Selection(books=[_book(i, f"К{i}") for i in range(1, 76)], page=1, page_size=30)
    )
    query = _FakeQuery(f"pg:{token}:1")

    await handle_page(ctx, query)

    assert query.message.edits == []
    assert query.answers[-1] == "Страница 1 из 3"


@pytest.mark.asyncio
async def test_handle_page_reports_expired_selection():
    ctx = _FakeCtx()
    query = _FakeQuery("pg:nosuchtoken:2")

    await handle_page(ctx, query)

    assert query.message.edits == []
    assert "устарел" in (query.answers[-1] or "")


@pytest.mark.asyncio
async def test_handle_page_falls_back_to_new_message_when_edit_fails():
    class _StaleMessage(_EditableMessage):
        async def edit_text(self, text: str, **kwargs) -> None:
            raise RuntimeError("message can't be edited")

    ctx = _FakeCtx()
    token = ctx.store.put(
        Selection(books=[_book(i, f"К{i}") for i in range(1, 76)], page=1, page_size=30)
    )
    query = _FakeQuery(f"pg:{token}:2")
    query.message = _StaleMessage()

    await handle_page(ctx, query)

    assert query.message.edits == []
    assert "Страница 2 из 3" in query.message.texts[0]


@pytest.mark.asyncio
async def test_series_filter_shows_only_that_series():
    books = [
        _book(1, "Юнга", series_name="Фрегаты"),
        _book(2, "Пилот", series_name="Фрегаты"),
        _book(3, "Другое"),
    ]
    ctx = _FakeCtx()
    token = ctx.store.put(Selection(books=books, header="✍️ Автор — 3 книги"))
    query = _FakeQuery(f"sf:{token}:0")

    await handle_series_filter(ctx, query)

    selection = ctx.store.get(token)
    assert selection.series_filter == "Фрегаты"
    text, markup = query.message.edits[0]
    assert "Серия «Фрегаты» — 2 книги" in text
    labels = _labels(markup)
    assert "1. Юнга" in labels and "2. Пилот" in labels
    assert "3. Другое" not in labels
    assert "← Все книги" in labels


@pytest.mark.asyncio
async def test_series_filter_back_button_restores_full_list():
    books = [
        _book(1, "Юнга", series_name="Фрегаты"),
        _book(2, "Другое"),
    ]
    ctx = _FakeCtx()
    token = ctx.store.put(Selection(books=books, header="✍️ Автор — 2 книги"))
    await handle_series_filter(ctx, _FakeQuery(f"sf:{token}:0"))

    query = _FakeQuery(f"sf:{token}:-1")
    await handle_series_filter(ctx, query)

    selection = ctx.store.get(token)
    assert selection.series_filter is None
    labels = _labels(query.message.edits[0][1])
    assert "2. Другое" in labels
    assert "← Все книги" not in labels


@pytest.mark.asyncio
async def test_series_filter_unknown_index_is_ignored():
    ctx = _FakeCtx()
    token = ctx.store.put(Selection(books=[_book(1, "Книга")]))
    query = _FakeQuery(f"sf:{token}:5")

    await handle_series_filter(ctx, query)

    assert query.message.edits == []
    assert "не найдена" in (query.answers[-1] or "")


# --------------------------------------------------------------------------- #
# Автор и серия через API
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_handle_author_sends_first_page_with_pager():
    from bot.ui.handlers import handle_author

    api = _FakeAPI([_book(i, f"Книга {i}") for i in range(1, 716)])
    ctx = _CtxWithApi(api)
    query = _FakeQuery("a:7171")

    await handle_author(ctx, query, 7171)

    text = query.message.texts[0]
    assert "Лев Николаевич Толстой — 715 книг" in text
    assert "Страница 1 из 24" in text
    labels = _labels(query.message.markups[0])
    assert "1/24" in labels and "▶" in labels
    assert api.author_calls == [7171]


@pytest.mark.asyncio
async def test_handle_series_sends_first_page_with_pager():
    from bot.ui.handlers import handle_series

    ref = SeriesRef(
        id=5, name="Война и мир", books=[_book(i, f"Том {i}") for i in range(1, 26)]
    )
    ctx = _CtxWithApi(_FakeAPI([], series=ref))
    query = _FakeQuery("se:5")

    await handle_series(ctx, query, 5)

    text = query.message.texts[0]
    assert "Серия «Война и мир» — 25 книг" in text
    assert "Страница 1 из 1" not in text
    labels = _labels(query.message.markups[0])
    assert "25. Том 25" in labels
    assert "▶" not in labels


# --------------------------------------------------------------------------- #
# Скачивание
# --------------------------------------------------------------------------- #


class _FakeDownloader:
    def __init__(self, results: list[EpubResult]) -> None:
        self._results = results
        self.calls: list[list] = []

    async def run(self, plans):
        self.calls.append(plans)
        return self._results


@pytest.mark.asyncio
async def test_run_single_downloads_only_that_book():
    book = _book(42, "Пилот")
    result = EpubResult(
        plan=make_plans([book], DownloadMode.SEPARATE)[0],
        data=b"epub-bytes",
    )
    downloader = _FakeDownloader([result])
    query = _FakeQuery()

    await _run_single(_FakeCtx(downloader), query, book)

    assert len(downloader.calls) == 1
    assert [p.book_ids for p in downloader.calls[0]] == [[42]]
    assert query.message.documents == [(b"epub-bytes", "Пилот")]
    assert any("Собираю" in text for text in query.message.texts)


@pytest.mark.asyncio
async def test_run_single_refuses_book_without_fb2_without_downloading():
    book = Book(
        id=699776, title="Воскресеніе. Часть вторая", authors=["Толстой"],
        has_fb2=False, has_epub=False, formats_known=True,
    )
    downloader = _FakeDownloader([])
    query = _FakeQuery()

    await _run_single(_FakeCtx(downloader), query, book)

    assert downloader.calls == []
    assert any("только в djvu/pdf" in text for text in query.message.texts)


@pytest.mark.asyncio
async def test_bulk_download_takes_only_current_page():
    from bot.ui.handlers import _run_download

    books = [_book(i, f"Книга {i}") for i in range(1, 76)]
    selection = Selection(books=books, page=2, page_size=30, title="Толстой")
    downloader = _FakeDownloader([])
    ctx = _FakeCtx(downloader)
    query = _FakeQuery("dl:tok:separate")

    await _run_download(ctx, query, selection, DownloadMode.SEPARATE)

    plans = downloader.calls[0]
    assert [p.book_ids for p in plans] == [[i] for i in range(31, 61)]


@pytest.mark.asyncio
async def test_bulk_download_respects_series_filter():
    """«Одной книгой» при включённом фильтре скачивает ровно эту серию."""
    from bot.ui.handlers import _run_download

    books = [
        _book(1, "Юнга", series_name="Фрегаты"),
        _book(2, "Пилот", series_name="Фрегаты"),
        _book(3, "Другое"),
    ]
    selection = Selection(books=books, series_filter="Фрегаты", title="Автор")
    downloader = _FakeDownloader([])
    ctx = _FakeCtx(downloader)

    await _run_download(ctx, _FakeQuery("dl:tok:merge"), selection, DownloadMode.MERGE)

    assert [p.book_ids for p in downloader.calls[0]] == [[1, 2]]


@pytest.mark.asyncio
async def test_bulk_merge_refuses_page_bigger_than_limit():
    from bot.ui.handlers import _run_download

    books = [_book(i, f"Книга {i}") for i in range(1, 41)]
    selection = Selection(books=books, page=1, page_size=40)
    downloader = _FakeDownloader([])
    ctx = _FakeCtx(downloader)
    ctx.settings.max_merge_books = 30
    query = _FakeQuery("dl:tok:merge")

    await _run_download(ctx, query, selection, DownloadMode.MERGE)

    assert downloader.calls == []
    assert any("Слишком много книг" in text for text in query.message.texts)


def test_human_error_translates_archive_without_fb2():
    from bot.ui.handlers import _human_error

    assert "djvu/pdf" in _human_error("в архиве нет .fb2 файла")
    assert _human_error("таймаут соединения") == "таймаут соединения"


# --------------------------------------------------------------------------- #
# Прочее
# --------------------------------------------------------------------------- #


def test_default_page_size_is_reasonable():
    assert DEFAULT_PAGE_SIZE == 30


def test_dedupe_books_drops_exact_duplicates_but_keeps_editions():
    from bot.models import dedupe_books

    books = [
        _book(1, "Юнга", series_name="Воздушные фрегаты", series_number=1),
        _book(2, "Юнга", series_name="Воздушные фрегаты", series_number=1),
        _book(3, "Юнга", series_name="Воздушные фрегаты", series_number=2),
        _book(4, "Юнга", series_name="Другая серия", series_number=1),
    ]

    assert [b.id for b in dedupe_books(books)] == [1, 3, 4]


def test_build_router_registers_all_callbacks():
    """Дымовой тест: роутер собирается и слушает все префиксы колбэков."""
    from bot.ui.handlers import BotContext, build_router

    ctx = BotContext(
        api=object(),  # type: ignore[arg-type]
        engine=object(),  # type: ignore[arg-type]
        store=SelectionStore(),
        downloader=object(),  # type: ignore[arg-type]
        settings=_FakeSettings(),  # type: ignore[arg-type]
    )

    router = build_router(ctx)

    assert router.name == "books-bot"
    assert len(router.message.handlers) >= 3
    # cancel, noop, alt, a, se, sf, pg, bk, dl
    assert len(router.callback_query.handlers) >= 9


class _DownEngine:
    """Поиск не выполнился: Флибуста/зеркала не отвечают."""

    async def search(self, query):
        from bot.search.engine import SearchUnavailable

        raise SearchUnavailable("все ветки поиска недоступны")


class _SearchBot:
    async def send_chat_action(self, *args, **kwargs) -> None:
        return None


class _SearchMessage:
    def __init__(self, text: str) -> None:
        from types import SimpleNamespace

        self.text = text
        self.chat = SimpleNamespace(id=1)
        self.bot = _SearchBot()
        self.texts: list[str] = []

    async def answer(self, text: str, **kwargs) -> None:
        self.texts.append(text)


@pytest.mark.asyncio
async def test_search_outage_says_unavailable_not_nothing_found():
    """Сбой связи не должен маскироваться под «ничего не нашлось»."""
    from bot.ui.handlers import BotContext, build_router

    ctx = BotContext(
        api=object(),  # type: ignore[arg-type]
        engine=_DownEngine(),  # type: ignore[arg-type]
        store=SelectionStore(),
        downloader=object(),  # type: ignore[arg-type]
        settings=_FakeSettings(),  # type: ignore[arg-type]
    )
    router = build_router(ctx)
    on_search = next(
        h.callback
        for h in router.message.handlers
        if getattr(h.callback, "__name__", "") == "on_search"
    )
    message = _SearchMessage("Оченков")

    await on_search(message)

    assert message.texts
    assert "Не удалось связаться с Флибустой" in message.texts[0]
    assert "ничего не нашлось" not in message.texts[0]


# --------------------------------------------------------------------------- #
# Имя файла: сколько книг собрано
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_merged_file_name_and_caption_show_book_range():
    """«Воздушные фрегаты» 1-5: это видно и в имени файла, и в подписи."""
    from bot.ui.handlers import _run_download

    books = [
        _book(i, f"Том {i}", series_name="Фрегаты", series_number=i)
        for i in range(1, 6)
    ]
    plan = make_plans(books, DownloadMode.MERGE, title="Воздушные фрегаты")[0]
    downloader = _FakeDownloader([EpubResult(plan=plan, data=b"epub")])
    ctx = _FakeCtx(downloader)
    selection = Selection(books=books, title="Воздушные фрегаты")
    query = _FakeQuery("dl:tok:merge")

    await _run_download(ctx, query, selection, DownloadMode.MERGE)

    assert query.message.document_names == ["Воздушные фрегаты 1-5.epub"]
    assert query.message.documents[0][1] == "Воздушные фрегаты (1-5)"


@pytest.mark.asyncio
async def test_filtered_series_names_file_by_series_not_author():
    """«📚 серия» → файл зовётся серией: «Фрегаты 1-2.epub», а не «Автор 1-2»."""
    from bot.ui.handlers import _run_download

    books = [
        _book(1, "Юнга", series_name="Фрегаты", series_number=1),
        _book(2, "Пилот", series_name="Фрегаты", series_number=2),
        _book(3, "Другое"),
    ]
    selection = Selection(books=books, series_filter="Фрегаты", title="Автор")
    plan = make_plans(books[:2], DownloadMode.MERGE, title="Фрегаты")[0]
    downloader = _FakeDownloader([EpubResult(plan=plan, data=b"epub")])
    ctx = _FakeCtx(downloader)
    query = _FakeQuery("dl:tok:merge")

    await _run_download(ctx, query, selection, DownloadMode.MERGE)

    assert query.message.document_names == ["Фрегаты 1-2.epub"]
    assert any("Фрегаты" in text for text in query.message.texts)
