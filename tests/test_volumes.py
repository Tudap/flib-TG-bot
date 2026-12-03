"""Тесты группировки томов."""

from bot.grouping.volumes import group_volumes, sort_books_by_volume, split_volume
from bot.models import Book


def _book(book_id: int, title: str, *, authors=None, series=None, series_number=None) -> Book:
    return Book(
        id=book_id,
        title=title,
        authors=authors or ["Автор"],
        series_name=series,
        series_number=series_number,
    )


def test_split_volume_arabic():
    part = split_volume("Осколки клана. Том 2")
    assert part.base_title == "Осколки клана"
    assert part.volume == 2
    assert part.is_volume is True


def test_split_volume_paren():
    part = split_volume("Осколки клана (Том 3)")
    assert part.base_title == "Осколки клана"
    assert part.volume == 3


def test_split_volume_roman():
    part = split_volume("Часть II")
    assert part.volume == 2
    assert part.is_volume is True


def test_split_volume_si_note():
    part = split_volume("Осколки клана. Том 3 (СИ)")
    assert part.base_title == "Осколки клана"
    assert part.volume == 3


def test_split_volume_no_marker():
    part = split_volume("Полет сокола")
    assert part.is_volume is False
    assert part.volume is None
    assert part.base_title == "Полет сокола"


def test_group_volumes_together():
    books = [
        _book(1, "Осколки клана. Том 2", series_number=2),
        _book(2, "Осколки клана. Том 1", series_number=1),
        _book(3, "Осколки клана. Том 3 (СИ)", series_number=3),
        _book(4, "Полет сокола"),
    ]
    groups = group_volumes(books)
    multivolume = [g for g in groups if g.is_multivolume]
    assert len(multivolume) == 1
    group = multivolume[0]
    assert group.base_title == "Осколки клана"
    assert [b.id for b in group.books] == [2, 1, 3]  # по номеру тома


def test_group_volumes_different_authors_do_not_merge():
    books = [
        _book(1, "Осколки клана. Том 1", authors=["Широков"]),
        _book(2, "Осколки клана. Том 2", authors=["Другой"]),
    ]
    groups = group_volumes(books)
    assert len([g for g in groups if g.is_multivolume]) == 0


def test_sort_books_by_volume():
    books = [
        _book(1, "Том 3"),
        _book(2, "Том 1"),
        _book(3, "Без тома"),
        _book(4, "Том 2"),
    ]
    ordered = sort_books_by_volume(books)
    assert [b.id for b in ordered] == [2, 4, 1, 3]


def test_sort_books_by_volume_puts_unnumbered_last():
    books = [
        Book(id=1, title="Проклятое дитя"),                      # без номера
        Book(id=2, title="Тайная комната", series_number=2),
        Book(id=3, title="Философский камень", series_number=1),
    ]
    ordered = sort_books_by_volume(books)
    assert [b.id for b in ordered] == [3, 2, 1]


def test_group_volumes_reorder_false_keeps_input_order():
    books = [
        Book(id=1, title="Война и мир. Том 1"),
        Book(id=2, title="Анна Каренина"),
        Book(id=3, title="Война и мир. Том 2"),
    ]
    ordered = group_volumes(books, reorder=False)
    # Порядок первого появления: «Война и мир» (Том 1), затем «Анна Каренина».
    assert [g.base_title for g in ordered] == ["Война и мир", "Анна Каренина"]
    assert [b.id for b in ordered[0].books] == [1, 3]

    reordered = group_volumes(books)
    assert reordered[0].base_title == "Война и мир"  # многотомник наверх
