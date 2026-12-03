"""Тесты UI-слоя: нумерация, страницы, кнопки и скачивание одной книги."""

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
    MAX_NUMBERED_BOOKS,
    render_author_picker,
    render_books,
    render_outcome,
    render_page,
)
from bot.ui.handlers import _run_single, _show_books, _show_outcome
from bot.ui.keyboards import (
    author_picker_keyboard,
    book_buttons,
    book_page_keyboard,
    download_keyboard,
    search_keyboard,
)
from bot.ui.store import Selection, SelectionStore


def _book(book_id: int, title: str, **kwargs) -> Book:
    return Book(id=book_id, title=title, authors=["Автор"], **kwargs)


def _author_outcome() -> SearchOutcome:
    """Автор: две серии (с одинаковым названием книги) + отдельная книга."""
    b1 = _book(1, "Пилот", series_name="Воздушные фрегаты", series_number=2)
    b2 = _book(2, "Пилот", series_name="Новая фантастика", series_number=0)
    b3 = _book(3, "Великий герцог")
    return SearchOutcome(
        kind=SearchKind.AUTHOR,
        query="Оченков",
        explanation="Понял, ищу по автору: Оченков.",
        series=[
            SeriesRef(id=10, name="Воздушные фрегаты", books=[b1]),
            SeriesRef(id=11, name="Новая фантастика", books=[b2]),
        ],
        books=[b3],
    )


# --------------------------------------------------------------------------- #
# Нумерация в тексте
# --------------------------------------------------------------------------- #


def test_render_outcome_numbers_books_continuously_across_series():
    text, numbered = render_outcome(_author_outcome())

    assert [b.id for b in numbered] == [1, 2, 3]
    assert "1. Пилот — Автор (Воздушные фрегаты #2)" in text
    assert "2. Пилот — Автор (Новая фантастика #0)" in text
    assert "3. Великий герцог — Автор" in text
    # Подсказка про скачивание одной книги есть.
    assert "Нажми номер" in text


def test_render_outcome_does_not_duplicate_book_present_in_series_and_books():
    book = _book(7, "Осколки клана")
    outcome = SearchOutcome(
        kind=SearchKind.TITLE,
        query="Осколки клана",
        books=[book],
        series=[SeriesRef(id=1, name="Осколки клана", books=[book])],
    )

    text, numbered = render_outcome(outcome)

    assert [b.id for b in numbered] == [7]
    assert text.count("Осколки клана") >= 1
    assert "Отдельные книги" not in text


def test_render_outcome_caps_numbered_books():
    series = []
    next_id = 1
    for s in range(6):
        books = []
        for _ in range(12):
            books.append(_book(next_id, f"Книга {next_id}"))
            next_id += 1
        series.append(SeriesRef(id=s, name=f"Серия {s}", books=books))
    outcome = SearchOutcome(kind=SearchKind.AUTHOR, query="автор", series=series)

    text, numbered = render_outcome(outcome)

    assert len(numbered) == MAX_NUMBERED_BOOKS
    assert [b.id for b in numbered] == list(range(1, MAX_NUMBERED_BOOKS + 1))
    # Книги сверх лимита показаны, но без номера — и без кнопки.
    assert "Книга 61" in text
    assert "61. Книга 61" not in text


def test_render_books_numbers_multivolume_volumes():
    books = [
        _book(1, "Осколки клана. Том 1"),
        _book(2, "Осколки клана. Том 2"),
        _book(3, "Отдельная книга"),
    ]

    text, numbered = render_books(books, kind=SearchKind.SERIES, series_name="Осколки")

    assert [b.id for b in numbered] == [1, 2, 3]
    assert "📖 Осколки клана (2 тома)" in text
    assert "1. Осколки клана. Том 1" in text
    assert "2. Осколки клана. Том 2" in text
    assert "3. Отдельная книга" in text


# --------------------------------------------------------------------------- #
# Страницы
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
    assert "31. Книга 31" in view.text
    assert "1. Книга 1" not in view.text


def test_render_page_clamps_out_of_range_page():
    books = [_book(i, f"Книга {i}") for i in range(1, 31)]

    view = render_page(books, page=99, page_size=30)

    assert view.page == 1
    assert view.total_pages == 1
    # Одна страница — без строки «Страница N из M».
    assert "Страница" not in view.text


def test_render_page_last_page_has_remainder():
    books = [_book(i, f"Книга {i}") for i in range(1, 76)]

    view = render_page(books, page=3, page_size=30)

    assert [b.id for b in view.numbered] == list(range(61, 76))
    assert view.first_number == 61
    assert "книги 61–75" in view.text


def test_render_page_keeps_volume_groups_inside_page():
    books = [
        _book(1, "Осколки клана. Том 1"),
        _book(2, "Осколки клана. Том 2"),
        _book(3, "Другая книга"),
    ]

    view = render_page(books, header="Серия", page=1, page_size=30)

    assert "📖 Осколки клана (2 тома)" in view.text
    assert [b.id for b in view.numbered] == [1, 2, 3]


def test_render_page_empty_list():
    view = render_page([], header="✍️ Автор — 0 книг")

    assert view.numbered == []
    assert view.total_pages == 1
    assert "Книг не нашлось" in view.text


# --------------------------------------------------------------------------- #
# Выбор автора
# --------------------------------------------------------------------------- #


def test_render_author_picker_numbers_authors_with_counts():
    authors = [
        Author(id=7171, name="Лев Николаевич Толстой", books_count=880),
        Author(id=20037, name="Алексей Николаевич Толстой", books_count=353),
        Author(id=208319, name="Александр Иванович Толстой", books_count=1),
    ]

    text, shown = render_author_picker(authors, "Толстой")

    assert [a.id for a in shown] == [7171, 20037, 208319]
    assert "1. Лев Николаевич Толстой — 880 книг" in text
    assert "3. Александр Иванович Толстой — 1 книга" in text
    assert "нашлось 3 автора" in text
    assert "Нажми номер автора" in text


def test_render_author_picker_truncates_long_list():
    authors = [Author(id=i, name=f"Автор {i}", books_count=1) for i in range(1, 21)]

    text, shown = render_author_picker(authors, "Автор", limit=12)

    assert len(shown) == 12
    assert "… и ещё 8" in text


def test_author_picker_keyboard_uses_author_ids():
    authors = [Author(id=7171, name="Толстой"), Author(id=20037, name="Толстой-2")]

    keyboard = author_picker_keyboard(authors)
    flat = [btn for row in keyboard.inline_keyboard for btn in row]

    assert [btn.text for btn in flat] == ["1", "2", "❌ Отмена"]
    assert [btn.callback_data for btn in flat] == ["a:7171", "a:20037", "cancel"]


# --------------------------------------------------------------------------- #
# Кнопки-номера
# --------------------------------------------------------------------------- #


def test_book_buttons_number_and_payload():
    books = [_book(101, "A"), _book(102, "B"), _book(103, "C")]

    rows = book_buttons(books, "tok")

    assert [btn.text for btn in rows[0]] == ["1", "2", "3"]
    assert [btn.callback_data for btn in rows[0]] == [
        "bk:tok:101",
        "bk:tok:102",
        "bk:tok:103",
    ]


def test_book_buttons_continue_numbering_on_second_page():
    books = [_book(101, "A"), _book(102, "B")]

    rows = book_buttons(books, "tok", start=31)

    assert [btn.text for btn in rows[0]] == ["31", "32"]


def test_search_keyboard_has_single_book_buttons_under_series():
    outcome = _author_outcome()
    _text, numbered = render_outcome(outcome)

    keyboard = search_keyboard(outcome, "tok", numbered)
    flat = [btn for row in keyboard.inline_keyboard for btn in row]
    labels = [btn.text for btn in flat]

    assert labels.count("1") == 1
    assert labels.count("2") == 1
    assert labels.count("3") == 1
    # Номер кнопки ведёт ровно к той книге, что стоит под этим номером.
    payload = {btn.text: btn.callback_data for btn in flat}
    assert payload["1"] == "bk:tok:1"
    assert payload["2"] == "bk:tok:2"
    assert payload["3"] == "bk:tok:3"


def test_page_buttons_show_only_working_arrows():
    keyboard = book_page_keyboard(
        "tok",
        render_page([_book(i, f"Книга {i}") for i in range(1, 76)], page=1),
    )
    flat = [btn for row in keyboard.inline_keyboard for btn in row]
    labels = [btn.text for btn in flat]

    # На первой странице «◀» не нужна, «▶» — ведёт на вторую.
    assert "◀" not in labels
    assert "▶" in labels
    payload = {btn.text: btn.callback_data for btn in flat}
    assert payload["▶"] == "pg:tok:2"
    assert payload["1/3"] == "pg:tok:1"


def test_page_buttons_middle_page_has_both_arrows():
    view = render_page([_book(i, f"Книга {i}") for i in range(1, 76)], page=2)

    labels = [
        btn.text
        for row in book_page_keyboard("tok", view).inline_keyboard
        for btn in row
    ]

    assert "◀" in labels and "▶" in labels
    assert "2/3" in labels


def test_book_page_keyboard_bulk_labels_use_page_count():
    books = [_book(i, f"Книга {i}") for i in range(1, 46)]
    view = render_page(books, page=2, page_size=30)

    labels = [
        btn.text
        for row in book_page_keyboard("tok", view).inline_keyboard
        for btn in row
    ]

    # На второй странице 15 книг — пакетные кнопки честно говорят про 15.
    assert "📄 По одному (15)" in labels
    assert "📕 Одной книгой (15)" in labels


def test_callback_data_fits_telegram_limit():
    books = [_book(999_999, f"Книга {i}") for i in range(30)]
    keyboard = download_keyboard("a" * 12, books)

    for row in keyboard.inline_keyboard:
        for btn in row:
            assert len(btn.callback_data.encode()) <= 64


def test_download_keyboard_without_books_has_no_single_buttons():
    keyboard = download_keyboard("tok")

    labels = [btn.text for row in keyboard.inline_keyboard for btn in row]
    assert not any(label.isdigit() for label in labels)


# --------------------------------------------------------------------------- #
# Экраны (хендлеры без Telegram)
# --------------------------------------------------------------------------- #


class _FakeMessage:
    def __init__(self) -> None:
        self.texts: list[str] = []
        self.markups: list[object] = []
        self.documents: list[tuple[bytes, str | None]] = []

    async def answer(self, text: str, **kwargs) -> None:
        self.texts.append(text)
        self.markups.append(kwargs.get("reply_markup"))

    async def answer_document(self, document, caption=None, **kwargs) -> None:
        self.documents.append((document.data, caption))


class _FakeQuery:
    def __init__(self) -> None:
        self.message = _FakeMessage()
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

    text = message.texts[0]
    assert "Лев Николаевич Толстой" in text
    assert "Страница 1 из 3" in text
    labels = [btn.text for row in message.markups[0].inline_keyboard for btn in row]
    assert "▶" in labels
    assert "30" in labels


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
    labels = [btn.text for row in message.markups[0].inline_keyboard for btn in row]
    assert labels[:2] == ["1", "2"]


@pytest.mark.asyncio
async def test_show_books_stores_page_size_and_full_list():
    books = [_book(i, f"Книга {i}") for i in range(1, 46)]
    ctx = _FakeCtx()
    message = _FakeMessage()

    await _show_books(
        ctx,
        message,
        books,
        kind=SearchKind.AUTHOR,
        name="Автор",
    )

    assert "Страница 1 из 2" in message.texts[0]
    assert "✍️ Автор — 45 книг" in message.texts[0]
    token = message.markups[0].inline_keyboard[-2][-1].callback_data.split(":")[1]
    selection = ctx.store.get(token)
    assert selection is not None
    assert len(selection.books) == 45
    assert selection.page_books()[0].id == 1


# --------------------------------------------------------------------------- #
# Скачивание одной книги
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

    # Один план ровно с одной книгой — остальные книги выборки не трогаем.
    assert len(downloader.calls) == 1
    plans = downloader.calls[0]
    assert [p.book_ids for p in plans] == [[42]]

    assert query.message.documents == [(b"epub-bytes", "Пилот")]
    assert any("Собираю" in text for text in query.message.texts)


@pytest.mark.asyncio
async def test_run_single_reports_error_for_single_book():
    book = _book(42, "Пилот")
    plan = make_plans([book], DownloadMode.SEPARATE)[0]
    downloader = _FakeDownloader([EpubResult(plan=plan, error="файл не скачался")])
    query = _FakeQuery()

    await _run_single(_FakeCtx(downloader), query, book)

    assert query.message.documents == []
    assert any("Не удалось собрать книгу" in text for text in query.message.texts)
    assert any("файл не скачался" in text for text in query.message.texts)


def test_selection_page_books_slices_by_page():
    books = [_book(i, f"Книга {i}") for i in range(1, 76)]
    selection = Selection(books=books, page_size=30, page=2)

    assert selection.total_pages() == 3
    assert [b.id for b in selection.page_books()] == list(range(31, 61))


# --------------------------------------------------------------------------- #
# HTML-экранирование
# --------------------------------------------------------------------------- #


def test_render_outcome_escapes_html_special_chars():
    book = _book(1, "Том & Джерри <2>", series_name="A&B", series_number=1)
    outcome = SearchOutcome(
        kind=SearchKind.TITLE,
        query="Том",
        explanation="Понял, ищу по названию: Том & Джерри.",
        books=[book],
    )

    text, _numbered = render_outcome(outcome)

    assert "Том &amp; Джерри &lt;2&gt;" in text
    assert "A&amp;B" in text
    assert "Том & Джерри." not in text


def test_render_page_escapes_header():
    view = render_page([_book(1, "Книга")], header='Серия "A&B" <1>')

    assert "A&amp;B" in view.text
    assert "&lt;1&gt;" in view.text


def test_format_download_start_escapes_title():
    from bot.ui.formatting import format_download_start

    text = format_download_start("Том & Джерри", 1)

    assert "&amp;" in text


# --------------------------------------------------------------------------- #
# Лимит длины сообщения
# --------------------------------------------------------------------------- #


def test_render_books_truncates_to_telegram_limit():
    books = [
        _book(i, "Очень длинное название книги номер %d " % i + "x" * 150)
        for i in range(1, 61)
    ]

    text, numbered = render_books(books, kind=SearchKind.AUTHOR)

    assert len(text) <= 4096
    assert "список сокращён" in text
    # Номер и кнопка есть только у реально показанных книг.
    assert len(numbered) < len(books)
    for i, book in enumerate(numbered, start=1):
        assert f"{i}. {book.title}" in text


def test_render_books_button_numbers_match_text():
    books = [_book(i, f"Книга {i}") for i in range(1, 61)]

    text, numbered = render_books(books, kind=SearchKind.AUTHOR)

    for i, book in enumerate(numbered, start=1):
        assert f"{i}. {book.title}" in text
    keyboard = download_keyboard("tok", numbered)
    for row in keyboard.inline_keyboard:
        for btn in row:
            if not btn.text.isdigit():
                continue
            number = int(btn.text)
            book_id = int(btn.callback_data.rsplit(":", 1)[1])
            assert numbered[number - 1].id == book_id


def test_default_page_size_is_reasonable():
    assert DEFAULT_PAGE_SIZE == 30


# --------------------------------------------------------------------------- #
# Редактирование страницы на месте
# --------------------------------------------------------------------------- #


class _EditableMessage(_FakeMessage):
    """Сообщение, умеющее edit_text — как настоящее сообщение Telegram."""

    def __init__(self) -> None:
        super().__init__()
        self.edits: list[tuple[str, object]] = []

    async def edit_text(self, text: str, **kwargs) -> None:
        self.edits.append((text, kwargs.get("reply_markup")))


@pytest.mark.asyncio
async def test_page_callback_edits_message_in_place():
    books = [_book(i, f"Книга {i}") for i in range(1, 76)]
    store = SelectionStore()
    token = store.put(Selection(books=books, page_size=30, page=1, header="✍️ Автор"))

    selection = store.get(token)
    assert selection is not None

    # Имитируем то, что делает on_page: пересобираем страницу и правим текст.
    view = render_page(
        selection.books, header=selection.header, page=2, page_size=selection.page_size
    )
    message = _EditableMessage()
    await message.edit_text(view.text, reply_markup=book_page_keyboard(token, view))

    text, markup = message.edits[0]
    assert "Страница 2 из 3" in text
    assert "31. Книга 31" in text
    labels = [btn.text for row in markup.inline_keyboard for btn in row]
    assert "31" in labels and "60" in labels
    assert "1" not in labels
    assert "◀" in labels and "▶" in labels


def test_selection_page_size_defaults_to_30():
    selection = Selection(books=[_book(i, f"К{i}") for i in range(1, 61)])

    assert selection.page_size == 30
    assert selection.total_pages() == 2


def test_dedupe_books_drops_exact_duplicates_but_keeps_editions():
    from bot.models import dedupe_books

    books = [
        _book(1, "Юнга", series_name="Воздушные фрегаты", series_number=1),
        _book(2, "Юнга", series_name="Воздушные фрегаты", series_number=1),  # двойник
        _book(3, "Юнга", series_name="Воздушные фрегаты", series_number=2),  # другой том
        _book(4, "Юнга", series_name="Другая серия", series_number=1),       # другое издание
    ]

    result = dedupe_books(books)

    assert [b.id for b in result] == [1, 3, 4]


# --------------------------------------------------------------------------- #
# Настоящие хендлеры листалки и автора
# --------------------------------------------------------------------------- #


class _PagedQuery:
    """CallbackQuery-двойник с редактируемым сообщением и data."""

    def __init__(self, data: str) -> None:
        self.data = data
        self.message = _EditableMessage()
        self.answers: list[str | None] = []

    async def answer(self, text: str | None = None, **kwargs) -> None:
        self.answers.append(text)


@pytest.mark.asyncio
async def test_handle_page_edits_message_and_advances():
    from bot.ui.handlers import handle_page

    books = [_book(i, f"Книга {i}") for i in range(1, 76)]
    ctx = _FakeCtx()
    token = ctx.store.put(
        Selection(books=books, page=1, page_size=30, header="✍️ Автор — 75 книг")
    )
    query = _PagedQuery(f"pg:{token}:2")

    await handle_page(ctx, query)

    assert len(query.message.edits) == 1
    text, markup = query.message.edits[0]
    assert "Страница 2 из 3" in text
    labels = [btn.text for row in markup.inline_keyboard for btn in row]
    assert "31" in labels and "60" in labels
    assert query.answers[-1] == "Страница 2 из 3"
    # Состояние выборки обновилось — следующее нажатие «▶» даст страницу 3.
    assert ctx.store.get(token).page == 2


@pytest.mark.asyncio
async def test_handle_page_ignores_same_page():
    from bot.ui.handlers import handle_page

    ctx = _FakeCtx()
    token = ctx.store.put(
        Selection(books=[_book(i, f"К{i}") for i in range(1, 76)], page=1, page_size=30)
    )
    query = _PagedQuery(f"pg:{token}:1")

    await handle_page(ctx, query)

    assert query.message.edits == []
    assert query.answers[-1] == "Страница 1 из 3"


@pytest.mark.asyncio
async def test_handle_page_reports_expired_selection():
    from bot.ui.handlers import handle_page

    ctx = _FakeCtx()
    query = _PagedQuery("pg:nosuchtoken:2")

    await handle_page(ctx, query)

    assert query.message.edits == []
    assert "устарел" in (query.answers[-1] or "")


@pytest.mark.asyncio
async def test_handle_page_falls_back_to_new_message_when_edit_fails():
    from bot.ui.handlers import handle_page

    class _StaleMessage(_EditableMessage):
        async def edit_text(self, text: str, **kwargs) -> None:
            raise RuntimeError("message can't be edited")

    ctx = _FakeCtx()
    token = ctx.store.put(
        Selection(books=[_book(i, f"К{i}") for i in range(1, 76)], page=1, page_size=30)
    )
    query = _PagedQuery(f"pg:{token}:2")
    query.message = _StaleMessage()

    await handle_page(ctx, query)

    assert query.message.edits == []
    assert "Страница 2 из 3" in query.message.texts[0]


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
async def test_handle_author_sends_first_page_with_pager():
    from bot.ui.handlers import handle_author

    api = _FakeAPI([_book(i, f"Книга {i}") for i in range(1, 716)])
    ctx = _CtxWithApi(api)
    query = _PagedQuery("a:7171")

    await handle_author(ctx, query, 7171)

    text = query.message.texts[0]
    assert "Лев Николаевич Толстой — 715 книг" in text
    assert "Страница 1 из 24" in text
    labels = [btn.text for row in query.message.markups[0].inline_keyboard for btn in row]
    assert "1/24" in labels and "▶" in labels
    assert api.author_calls == [7171]


@pytest.mark.asyncio
async def test_handle_series_sends_first_page_with_pager():
    from bot.models import SeriesRef
    from bot.ui.handlers import handle_series

    ref = SeriesRef(
        id=5, name="Война и мир", books=[_book(i, f"Том {i}") for i in range(1, 26)]
    )
    ctx = _CtxWithApi(_FakeAPI([], series=ref))
    query = _PagedQuery("se:5")

    await handle_series(ctx, query, 5)

    text = query.message.texts[0]
    assert "Серия «Война и мир» — 25 книг" in text
    assert "Страница 1 из 1" not in text  # 25 книг влезают на одну страницу
    labels = [btn.text for row in query.message.markups[0].inline_keyboard for btn in row]
    assert "25" in labels
    assert "▶" not in labels


@pytest.mark.asyncio
async def test_bulk_download_takes_only_current_page():
    from bot.ui.handlers import _run_download

    books = [_book(i, f"Книга {i}") for i in range(1, 76)]
    selection = Selection(books=books, page=2, page_size=30, title="Толстой")
    downloader = _FakeDownloader([])
    ctx = _FakeCtx(downloader)
    query = _PagedQuery("dl:tok:separate")

    await _run_download(ctx, query, selection, DownloadMode.SEPARATE)

    plans = downloader.calls[0]
    # Вторая страница — книги 31..60, а не все 75.
    assert [p.book_ids for p in plans] == [[i] for i in range(31, 61)]


@pytest.mark.asyncio
async def test_bulk_merge_refuses_page_bigger_than_limit():
    from bot.ui.handlers import _run_download

    books = [_book(i, f"Книга {i}") for i in range(1, 41)]
    selection = Selection(books=books, page=1, page_size=40)
    downloader = _FakeDownloader([])
    ctx = _FakeCtx(downloader)
    ctx.settings.max_merge_books = 30
    query = _PagedQuery("dl:tok:merge")

    await _run_download(ctx, query, selection, DownloadMode.MERGE)

    assert downloader.calls == []
    assert any("Слишком много книг" in text for text in query.message.texts)


# --------------------------------------------------------------------------- #
# Книги без fb2 (только djvu/pdf)
# --------------------------------------------------------------------------- #


def test_book_without_fb2_is_marked_only_when_formats_known():
    known = Book(
        id=1, title="Анна Каренина", authors=["Толстой"],
        has_fb2=False, has_epub=False, formats_known=True,
    )
    unknown = Book(id=2, title="Анна Каренина", authors=["Толстой"])

    view = render_page([known], header="✍️ Толстой", page_size=30)
    assert "только djvu/pdf" in view.text

    view2 = render_page([unknown], header="✍️ Толстой", page_size=30)
    assert "djvu" not in view2.text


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


def test_human_error_translates_archive_without_fb2():
    from bot.ui.handlers import _human_error

    assert "djvu/pdf" in _human_error("в архиве нет .fb2 файла")
    assert _human_error("таймаут соединения") == "таймаут соединения"


def test_dedupe_happens_on_outcome_path_too():
    from bot.models import dedupe_books

    books = [
        _book(1, "Гарри Поттер и... просто Гарри"),
        _book(2, "Гарри Поттер и… просто Гарри"),  # тот же текст, другое многоточие
        _book(3, "Гарри Поттер и Тайная комната"),
    ]

    assert [b.id for b in dedupe_books(books)] == [1, 3]


def test_render_page_preserves_given_book_order():
    """Серия идёт по номеру тома — алфавит внутри страницы недопустим."""
    books = [
        _book(1, "Гарри Поттер и Философский камень", series_number=1),
        _book(2, "Гарри Поттер и Тайная комната", series_number=2),
        _book(3, "Гарри Поттер и узник Азкабана", series_number=3),
    ]

    view = render_page(books, header="📚 Серия «Гарри Поттер»", page_size=30)

    assert [b.id for b in view.numbered] == [1, 2, 3]
    # «Дары Смерти» не должны всплывать наверх из-за алфавита.
    assert view.text.index("Философский") < view.text.index("Тайная") < view.text.index("узник")


def test_render_page_still_groups_adjacent_volumes():
    books = [
        _book(1, "Осколки клана. Том 1", series_number=1),
        _book(2, "Осколки клана. Том 2", series_number=2),
        _book(3, "Другая книга", series_number=3),
    ]

    view = render_page(books, header="📚 Серия", page_size=30)

    assert "📖 Осколки клана (2 тома)" in view.text
    assert [b.id for b in view.numbered] == [1, 2, 3]


@pytest.mark.asyncio
async def test_header_count_reflects_dedupe():
    """Заголовок обещает столько книг, сколько реально в списке."""
    books = [
        _book(1, "Гарри Поттер и Философский камень", series_name="Гарри Поттер", series_number=1),
        _book(2, "Гарри Поттер и Философский камень", series_name="Гарри Поттер", series_number=1),
        _book(3, "Гарри Поттер и Тайная комната", series_name="Гарри Поттер", series_number=2),
    ]
    ctx = _FakeCtx()
    message = _FakeMessage()

    await _show_books(
        ctx, message, books, kind=SearchKind.SERIES, name="Гарри Поттер", series="Гарри Поттер"
    )

    assert "— 2 книги" in message.texts[0]
    assert "3 книги" not in message.texts[0]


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
    assert len(router.message.handlers) >= 3   # start, help, поиск
    assert len(router.callback_query.handlers) >= 7  # cancel, alt, a, se, pg, bk, dl


def test_render_outcome_explains_books_without_numbers():
    from bot.ui.formatting import CAPPED_NOTE

    series = []
    next_id = 1
    for s in range(4):
        books = []
        for _ in range(12):
            books.append(_book(next_id, f"Книга {next_id}"))
            next_id += 1
        series.append(SeriesRef(id=s, name=f"Серия {s}", books=books))
    outcome = SearchOutcome(kind=SearchKind.TITLE, query="книга", series=series)

    text, numbered = render_outcome(outcome)

    assert len(numbered) == MAX_NUMBERED_BOOKS
    assert CAPPED_NOTE in text
