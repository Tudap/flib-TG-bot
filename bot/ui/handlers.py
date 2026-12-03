"""Обработчики aiogram: сообщения и inline-колбэки.

Вся логика «что показать пользователю» собрана здесь; тяжёлую работу
(поиск, скачивание, конвертацию) выполняют :mod:`bot.search.engine` и
:mod:`bot.ui.downloader`. Обработчики только оркестрируют их и шлют сообщения.

Маршрутизация результата поиска:

* запрос оказался фамилией, которую носят разные люди → экран выбора автора;
* автор один → сразу страница его книг (по 30 книг, с листалкой);
* серия → страница книг серии;
* название/неоднозначный запрос → компактный экран результатов.

Зависимости передаются через :class:`BotContext`, чтобы тестировать хендлеры
без реального Telegram-токена.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from html import escape
from typing import Protocol

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from bot.config import Settings
from bot.flibusta.flibusta_api import FlibustaAPI
from bot.models import Book, DownloadMode, SearchKind, SearchOutcome, dedupe_books
from bot.search.engine import SearchEngine
from bot.ui.downloader import Downloader, EpubResult, make_plans
from bot.ui.formatting import (
    format_download_start,
    render_author_picker,
    render_outcome,
    render_page,
)
from bot.ui.keyboards import (
    author_picker_keyboard,
    book_page_keyboard,
    search_keyboard,
)
from bot.ui.store import Selection, SelectionStore
from bot.utils.text import plural_ru

__all__ = ["BotContext", "build_router"]

log = logging.getLogger(__name__)


class _Answerable(Protocol):
    """Что-то, умеющее отвечать в чат (Message и его тестовые двойники)."""

    async def answer(self, text: str, **kwargs) -> object: ...


@dataclass
class BotContext:
    """Связка зависимостей, доступная всем обработчикам."""

    api: FlibustaAPI
    engine: SearchEngine
    store: SelectionStore
    downloader: Downloader
    settings: Settings


def _mode_of(raw: str) -> DownloadMode | None:
    """Парсит режим из callback; None если неизвестный."""
    mapping = {
        "separate": DownloadMode.SEPARATE,
        "merge": DownloadMode.MERGE,
        "merge_volumes": DownloadMode.MERGE_VOLUMES,
    }
    return mapping.get(raw)


def _count_label(count: int) -> str:
    """«883 книги» — число с правильным склонением."""
    return f"{count} {plural_ru(count, 'книга', 'книги', 'книг')}"


# --------------------------------------------------------------------------- #
# Текстовые сообщения
# --------------------------------------------------------------------------- #

_WELCOME = (
    "Привет! Я скачиваю книги с Флибусты и отдаю их в формате epub.\n\n"
    "Просто напиши, что ищешь:\n"
    "• «Толстой» — покажу всех авторов с такой фамилией, выберешь нужного;\n"
    "• «Осколки клана» — поиск по названию книги;\n"
    "• «Гарри Поттер» — поиск по серии.\n\n"
    "Список длинный? Листай страницами — внизу есть «◀ 1/30 ▶». "
    "Кнопка с номером скачивает ровно эту книгу."
)


def build_router(ctx: BotContext) -> Router:
    """Собирает Router со всеми обработчиками, замкнутыми на ctx."""
    router = Router(name="books-bot")

    # --- старт / помощь ---

    @router.message(CommandStart())
    async def on_start(message: Message) -> None:
        await message.answer(_WELCOME)

    @router.message(Command("help"))
    async def on_help(message: Message) -> None:
        await message.answer(_WELCOME)

    # --- поиск: любое текстовое сообщение ---

    @router.message(F.text)
    async def on_search(message: Message) -> None:
        query = (message.text or "").strip()
        if not query:
            await message.answer("Напиши название книги, автора или серию.")
            return

        await message.bot.send_chat_action(message.chat.id, "typing")
        try:
            outcome = await ctx.engine.search(query)
        except Exception:  # noqa: BLE001 - не роняем бота на одной ошибке
            log.exception("поиск %r не удался", query)
            await message.answer("Не удалось выполнить поиск. Попробуйте позже.")
            return

        await _show_outcome(ctx, message, outcome)

    # --- колбэки ---

    @router.callback_query(F.data == "cancel")
    async def on_cancel(query: CallbackQuery) -> None:
        await query.answer("Отменено")
        try:
            await query.message.delete()  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001 - сообщение могло быть уже удалено
            pass

    @router.callback_query(F.data.startswith("alt:"))
    async def on_alternative(query: CallbackQuery) -> None:
        parts = query.data.split(":")
        if len(parts) != 3:
            await query.answer("Некорректная команда")
            return
        token, kind_raw = parts[1], parts[2]
        if kind_raw not in {k.value for k in SearchKind}:
            await query.answer("Неизвестная трактовка")
            return

        selection = ctx.store.get(token)
        if selection is None:
            await query.answer("Сессия истекла — повторите поиск.")
            return

        await query.answer("Переискиваю…")
        try:
            outcome = await ctx.engine.search_as(selection.title, SearchKind(kind_raw))
        except Exception:  # noqa: BLE001
            log.exception("альтернативный поиск не удался")
            await query.message.answer("Не удалось выполнить поиск.")  # type: ignore[union-attr]
            return

        await _show_outcome(ctx, query.message, outcome)  # type: ignore[arg-type]

    @router.callback_query(F.data.startswith("a:"))
    async def on_author_books(query: CallbackQuery) -> None:
        """Книги выбранного автора — страницей с листалкой."""
        try:
            author_id = int(query.data.split(":", 1)[1])
        except (ValueError, IndexError):
            await query.answer("Некорректный id автора")
            return
        await handle_author(ctx, query, author_id)

    @router.callback_query(F.data.startswith("se:"))
    async def on_series_books(query: CallbackQuery) -> None:
        """Книги серии — страницей с листалкой."""
        try:
            series_id = int(query.data.split(":", 1)[1])
        except (ValueError, IndexError):
            await query.answer("Некорректный id серии")
            return
        await handle_series(ctx, query, series_id)

    @router.callback_query(F.data.startswith("pg:"))
    async def on_page(query: CallbackQuery) -> None:
        """Листалка страниц: «◀», «2/30», «▶»."""
        await handle_page(ctx, query)

    @router.callback_query(F.data.startswith("bk:"))
    async def on_single_book(query: CallbackQuery) -> None:
        """Скачать ровно одну книгу из выборки (кнопка с номером)."""
        parts = query.data.split(":")
        if len(parts) != 3:
            await query.answer("Некорректная команда")
            return
        token, raw_book_id = parts[1], parts[2]

        selection = ctx.store.get(token)
        if selection is None:
            await query.answer("Сессия истекла — повторите поиск.")
            return
        try:
            book_id = int(raw_book_id)
        except ValueError:
            await query.answer("Некорректный id книги")
            return

        book = next((b for b in selection.books if b.id == book_id), None)
        if book is None:
            await query.answer("Книга не найдена — повторите поиск.")
            return

        await query.answer(f"Скачиваю «{book.title[:60]}»…")
        await _run_single(ctx, query, book)

    @router.callback_query(F.data.startswith("dl:"))
    async def on_download(query: CallbackQuery) -> None:
        parts = query.data.split(":")
        if len(parts) != 3:
            await query.answer("Некорректная команда")
            return
        token, mode_raw = parts[1], parts[2]
        mode = _mode_of(mode_raw)
        selection = ctx.store.get(token)
        if mode is None or selection is None:
            await query.answer("Сессия истекла — повторите поиск.")
            return

        await query.answer()
        await _run_download(ctx, query, selection, mode)

    return router


# --------------------------------------------------------------------------- #
# Экраны
# --------------------------------------------------------------------------- #


async def handle_page(ctx: BotContext, query: CallbackQuery) -> None:
    """Листалка: перерисовывает сообщение на нужную страницу.

    Правим существующее сообщение (``edit_text``), а не шлём новое: иначе
    листание по 24 страницам засоряет чат. Если сообщение уже нельзя
    отредактировать (устарело/удалено) — отправляем новое.
    """
    parts = (query.data or "").split(":")
    if len(parts) != 3:
        await query.answer("Некорректная команда")
        return
    token, raw_page = parts[1], parts[2]
    selection = ctx.store.get(token)
    if selection is None:
        await query.answer("Список устарел — повторите поиск.")
        return
    try:
        page = int(raw_page)
    except ValueError:
        await query.answer("Некорректная страница")
        return

    view = render_page(
        selection.books,
        header=selection.header,
        page=page,
        page_size=selection.page_size,
    )
    if view.page == selection.page:
        await query.answer(f"Страница {view.page} из {view.total_pages}")
        return

    selection.page = view.page
    markup = book_page_keyboard(token, view)
    try:
        await query.message.edit_text(view.text, reply_markup=markup)  # type: ignore[union-attr]
    except Exception:  # noqa: BLE001 - сообщение могло устареть
        log.debug("не удалось отредактировать страницу, шлю новую", exc_info=True)
        await query.message.answer(view.text, reply_markup=markup)  # type: ignore[union-attr]
    await query.answer(f"Страница {view.page} из {view.total_pages}")


async def handle_author(ctx: BotContext, query: CallbackQuery, author_id: int) -> None:
    """Показывает книги автора страницей с листалкой."""
    await query.answer("Загружаю книги автора…")
    books = await ctx.api.author_books(author_id)
    if not books:
        await query.message.answer("У этого автора нет книг в индексе.")  # type: ignore[union-attr]
        return
    name = await ctx.api.author_name(author_id) or books[0].authors_line
    await _show_books(
        ctx,
        query.message,  # type: ignore[arg-type]
        books,
        kind=SearchKind.AUTHOR,
        name=name,
    )


async def handle_series(ctx: BotContext, query: CallbackQuery, series_id: int) -> None:
    """Показывает книги серии страницей с листалкой."""
    await query.answer("Загружаю серию…")
    ref = await ctx.api.series_books(series_id)
    if not ref.books:
        await query.message.answer("В этой серии нет книг в индексе.")  # type: ignore[union-attr]
        return
    await _show_books(
        ctx,
        query.message,  # type: ignore[arg-type]
        ref.books,
        kind=SearchKind.SERIES,
        name=ref.name,
        series=ref.name,
    )


def _page_size(ctx: BotContext) -> int:
    return max(1, int(ctx.settings.books_per_page))


async def _show_outcome(
    ctx: BotContext,
    target: _Answerable,
    outcome: SearchOutcome,
) -> None:
    """Выбирает экран под результат поиска и отправляет его."""
    # 1. Фамилия неоднозначна — сначала выбор автора.
    if len(outcome.authors) > 1 and not outcome.books and not outcome.series:
        await _show_author_picker(ctx, target, outcome)
        return

    # 2. Автор один — сразу его книги страницами.
    if outcome.kind is SearchKind.AUTHOR and outcome.authors:
        books = outcome.ordered_books()
        if books:
            await _show_books(
                ctx,
                target,
                books,
                kind=SearchKind.AUTHOR,
                name=outcome.authors[0].name,
            )
            return

    # 3. Серия — сразу её книги страницами.
    if outcome.kind is SearchKind.SERIES and outcome.series and outcome.series[0].books:
        ref = outcome.series[0]
        await _show_books(
            ctx,
            target,
            ref.books,
            kind=SearchKind.SERIES,
            name=ref.name,
            series=ref.name,
        )
        return

    # 4. Название/неоднозначный запрос — компактный экран результатов.
    # Двойники («Гарри Поттер и... просто Гарри» / «…просто Гарри») в выдаче
    # по названию встречаются регулярно — схлопываем до показа.
    outcome.books = dedupe_books(outcome.books)
    text, numbered = render_outcome(outcome)
    token = ctx.store.put(
        Selection(
            books=numbered,
            kind=outcome.kind,
            title=outcome.query,
            page_size=_page_size(ctx),
        )
    )
    await target.answer(text, reply_markup=search_keyboard(outcome, token, numbered))


async def _show_author_picker(
    ctx: BotContext,
    target: _Answerable,
    outcome: SearchOutcome,
) -> None:
    """Экран «нашлось несколько авторов, выбери нужного».

    Токен в store не нужен: кнопки несут ``a:<author_id>``, и книги грузятся
    по id напрямую. Хранить нечего — экран самодостаточен.
    """
    text, shown = render_author_picker(outcome.authors, outcome.query)
    await target.answer(text, reply_markup=author_picker_keyboard(shown))


async def _show_books(
    ctx: BotContext,
    target: _Answerable,
    books: list[Book],
    *,
    kind: SearchKind,
    name: str,
    series: str | None = None,
) -> None:
    """Показывает первую страницу списка книг с листалкой.

    Заголовок собирается здесь, а не у вызывающего: сначала отбрасываются
    двойники, и только потом считается «— N книг». Иначе заголовок обещал бы
    16 книг, а в списке было 8.
    """
    books = dedupe_books(books)
    limit = int(ctx.settings.max_books_per_request or 0)
    if limit and len(books) > limit:
        books = books[:limit]

    if kind is SearchKind.SERIES:
        header = f"📚 Серия «{name}» — {_count_label(len(books))}"
    else:
        header = f"✍️ {name} — {_count_label(len(books))}"

    selection = Selection(
        books=list(books),
        kind=kind,
        title=name,
        series=series,
        header=header,
        page_size=_page_size(ctx),
    )
    token = ctx.store.put(selection)
    view = render_page(
        selection.books,
        header=header,
        page=1,
        page_size=selection.page_size,
    )
    await target.answer(view.text, reply_markup=book_page_keyboard(token, view))


# --------------------------------------------------------------------------- #
# Скачивание
# --------------------------------------------------------------------------- #


# Технические ошибки конвейера → понятный текст для пользователя.
_ERROR_HINTS = {
    "в архиве нет .fb2 файла": (
        "на Флибусте у этой книги только djvu/pdf, fb2 для epub нет"
    ),
    "ответ не является ни fb2, ни zip-архивом": (
        "Флибуста вернула не файл книги (похоже на страницу ошибки) — попробуй позже"
    ),
}


def _human_error(error: str) -> str:
    """Переводит техническую ошибку сборки в понятную фразу."""
    for needle, hint in _ERROR_HINTS.items():
        if needle in error:
            return hint
    return error


def _safe_name(plan) -> str:
    """Безопасное имя файла для отправки."""
    from bot.ui.downloader import sanitize_filename

    return sanitize_filename(plan.title)


async def _run_single(
    ctx: BotContext,
    query: CallbackQuery,
    book: Book,
) -> None:
    """Скачивает и отправляет ровно одну книгу (кнопка с номером)."""
    if book.only_other_formats:
        # На Флибусте у книги только djvu/pdf — конвертировать нечего.
        await query.message.answer(  # type: ignore[union-attr]
            f"«{escape(book.title)}» есть на Флибусте только в djvu/pdf — "
            "fb2 для сборки epub отсутствует. Попробуй другое издание этой книги."
        )
        return
    try:
        plans = make_plans([book], DownloadMode.SEPARATE)
    except ValueError as exc:
        await query.message.answer(str(exc))  # type: ignore[union-attr]
        return
    if not plans:
        await query.message.answer("Нечего скачивать.")  # type: ignore[union-attr]
        return

    plan = plans[0]
    await query.message.answer(  # type: ignore[union-attr]
        format_download_start(plan.title, len(plan.book_ids))
    )
    results = await ctx.downloader.run(plans)
    await _send_results(ctx, query, results, single=True)


async def _run_download(
    ctx: BotContext,
    query: CallbackQuery,
    selection: Selection,
    mode: DownloadMode,
) -> None:
    """Строит планы по книгам текущей страницы, скачивает и отправляет файлы."""
    books = selection.page_books()
    if not books:
        await query.message.answer("Нечего скачивать.")  # type: ignore[union-attr]
        return

    # Ограничение на слишком большой merge.
    if mode is DownloadMode.MERGE and len(books) > ctx.settings.max_merge_books:
        await query.message.answer(  # type: ignore[union-attr]
            f"Слишком много книг для объединения ({len(books)}). "
            "Выберите конкретную серию или скачайте книги по одной."
        )
        return

    try:
        plans = make_plans(books, mode, title=selection.title or None)
    except ValueError as exc:
        await query.message.answer(str(exc))  # type: ignore[union-attr]
        return

    if not plans:
        await query.message.answer("Нечего скачивать.")  # type: ignore[union-attr]
        return

    await query.message.answer(  # type: ignore[union-attr]
        format_download_start(plans[0].title, len(plans[0].book_ids))
    )

    results = await ctx.downloader.run(plans)
    await _send_results(ctx, query, results)


async def _send_results(
    ctx: BotContext,
    query: CallbackQuery,
    results: list[EpubResult],
    *,
    single: bool = False,
) -> None:
    """Отправляет собранные файлы и сообщает об ошибках."""
    sent = 0
    errors: list[str] = []
    for result in results:
        if result.ok and result.data:
            await query.message.answer_document(  # type: ignore[union-attr]
                BufferedInputFile(result.data, _safe_name(result.plan)),
                caption=escape(result.plan.title[:1000]),
            )
            sent += 1
        elif result.error:
            errors.append(f"• {result.plan.title}: {_human_error(result.error)}")

    if errors and single:
        await query.message.answer(  # type: ignore[union-attr]
            "Не удалось собрать книгу:\n" + "\n".join(errors)
        )
    elif errors:
        await query.message.answer(  # type: ignore[union-attr]
            "Готово, но часть файлов собрать не удалось:\n" + "\n".join(errors)
        )
    elif sent == 0:
        await query.message.answer("Не удалось собрать ни одного файла.")  # type: ignore[union-attr]
