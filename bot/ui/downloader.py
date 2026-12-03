"""Конвейер скачивания: fb2 → разбор → epub → байты для отправки.

Отвечает на «как из выбранных книг получить файлы epub», придерживаясь
ограничений проекта:

* между скачиваниями держим паузу (Флибуста не любит нагрузку);
* один сбой не роняет всю пачку — возвращается по ошибке на каждую книгу;
* итоговый epub не должен превышать ``MAX_EPUB_MB``.

Режимы сборки (:class:`bot.models.DownloadMode`):

* ``SEPARATE``      — каждая книга отдельным epub;
* ``MERGE``         — всё в один epub;
* ``MERGE_VOLUMES`` — тома одной книги вместе, разные книги отдельно.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from bot.config import Settings, get_settings
from bot.convert.epub import build_epub, build_merged_epub, EpubBuildError
from bot.convert.fb2 import Fb2ParseError, extract_fb2_from_zip, parse_fb2
from bot.flibusta.flibusta_api import DownloadError, FlibustaAPI
from bot.grouping.volumes import group_volumes
from bot.models import Book, DownloadMode, DownloadPlan, VolumeGroup

__all__ = ["EpubResult", "Downloader", "make_plans", "sanitize_filename"]

log = logging.getLogger(__name__)


@dataclass(slots=True)
class EpubResult:
    """Один готовый файл или ошибка по нему."""

    plan: DownloadPlan
    data: bytes | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.data is not None and not self.error


def sanitize_filename(name: str) -> str:
    """Превращает название в безопасное имя файла (без путей и служебных символов)."""
    cleaned = "".join(ch for ch in name if ch.isalnum() or ch in " .-_()№#,«»")
    cleaned = " ".join(cleaned.split())
    cleaned = cleaned.strip(" .")
    return (cleaned[:120] or "book") + ".epub"


def _filename_for(plan: DownloadPlan) -> str:
    return sanitize_filename(plan.title)


class Downloader:
    """Скачивает и собирает epub по планам."""

    def __init__(self, api: FlibustaAPI, settings: Settings | None = None) -> None:
        self.api = api
        self.settings = settings or get_settings()

    async def run(self, plans: list[DownloadPlan]) -> list[EpubResult]:
        """Выполняет планы последовательно, возвращая результат на каждый.

        Последовательность + пауза между HTTP-запросами — осознанный выбор:
        Флибуста болезненно относится к параллельной нагрузке, а одна серия из
        30 томов не должна открыть 30 соединений разом.
        """
        results: list[EpubResult] = []
        for plan in plans:
            results.append(await self._build_one(plan))
        return results

    async def _build_one(self, plan: DownloadPlan) -> EpubResult:
        try:
            docs = await self._download_all(plan.book_ids)
            if plan.is_merged:
                data = build_merged_epub(
                    docs,
                    title=plan.title,
                    authors=plan.authors,
                    series=plan.series,
                )
            else:
                data = build_epub(docs[0], title=plan.title, authors=plan.authors)

            limit = self.settings.max_epub_bytes
            if len(data) > limit:
                return EpubResult(
                    plan=plan,
                    error=(
                        f"файл получился {len(data) / 1024 / 1024:.1f} МБ — "
                        f"больше лимита {self.settings.max_epub_mb} МБ. "
                        "Попробуйте скачать тома по отдельности."
                    ),
                )
            return EpubResult(plan=plan, data=data)
        except (DownloadError, Fb2ParseError, EpubBuildError, ValueError) as exc:
            log.warning("сборка %r не удалась: %s", plan.title, exc)
            return EpubResult(plan=plan, error=str(exc))

    async def _download_all(self, book_ids: list[int]):
        """Скачивает fb2 по порядку и разбирает в документы (с паузами)."""
        docs = []
        interval = self.settings.rate_limit_interval
        for index, book_id in enumerate(book_ids):
            if index:
                await asyncio.sleep(interval)
            raw = await self.api.download_fb2(book_id)
            fb2, _name = extract_fb2_from_zip(raw)
            docs.append(parse_fb2(fb2, str(book_id)))
        return docs


# --------------------------------------------------------------------------- #
# Построение планов скачивания
# --------------------------------------------------------------------------- #


def make_plans(
    books: list[Book],
    mode: DownloadMode,
    *,
    title: str | None = None,
) -> list[DownloadPlan]:
    """Строит планы по выбранным книгам и режиму.

    Порядок книг уже должен быть правильным (по номеру в серии/тома).
    """
    if not books:
        return []

    groups: list[VolumeGroup] = group_volumes(books)

    if mode is DownloadMode.MERGE:
        return [_merge_plan(books, title=title)]

    if mode is DownloadMode.MERGE_VOLUMES:
        plans: list[DownloadPlan] = []
        for group in groups:
            if group.is_multivolume:
                plans.append(_merge_plan(group.books, title=group.display_title))
            else:
                plans.extend(_separate_plans(group.books))
        return plans

    # SEPARATE — каждая книга отдельным файлом.
    return _separate_plans(books)


def _separate_plans(books: list[Book]) -> list[DownloadPlan]:
    plans = []
    for book in books:
        plans.append(
            DownloadPlan(
                title=book.title,
                authors=book.authors,
                book_ids=[book.id],
                series=book.series_name,
            )
        )
    return plans


def _merge_plan(books: list[Book], *, title: str | None = None) -> DownloadPlan:
    authors: list[str] = []
    for book in books:
        for author in book.authors:
            if author not in authors:
                authors.append(author)
    first = books[0]
    return DownloadPlan(
        title=title or first.title,
        authors=authors,
        book_ids=[b.id for b in books],
        series=first.series_name,
        volume_labels=[b.title for b in books],
    )
