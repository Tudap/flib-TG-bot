"""Тесты построения планов скачивания."""

from bot.grouping.volumes import group_volumes
from bot.models import Book, DownloadMode
from bot.ui.downloader import make_plans


def _book(book_id, title, *, authors=None):
    return Book(id=book_id, title=title, authors=authors or ["Автор"])


def test_separate_mode():
    books = [_book(1, "А. Том 1"), _book(2, "А. Том 2")]
    plans = make_plans(books, DownloadMode.SEPARATE)
    assert len(plans) == 2
    assert [p.book_ids for p in plans] == [[1], [2]]


def test_merge_mode():
    books = [_book(1, "А. Том 1"), _book(2, "А. Том 2")]
    plans = make_plans(books, DownloadMode.MERGE)
    assert len(plans) == 1
    assert plans[0].book_ids == [1, 2]


def test_merge_volumes_mode():
    books = [
        _book(1, "А. Том 1"),
        _book(2, "А. Том 2"),
        _book(3, "Отдельная книга"),
    ]
    plans = make_plans(books, DownloadMode.MERGE_VOLUMES)
    # Тома А → один план; отдельная книга → второй.
    assert len(plans) == 2
    merged = [p for p in plans if len(p.book_ids) > 1]
    single = [p for p in plans if len(p.book_ids) == 1]
    assert merged[0].book_ids == [1, 2]
    assert single[0].book_ids == [3]
