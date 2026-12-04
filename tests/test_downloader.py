"""Тесты построения планов скачивания."""

from bot.grouping.volumes import group_volumes
from bot.models import Book, DownloadMode
from bot.ui.downloader import books_range_label, make_plans, plan_caption, plan_filename


def _book(book_id, title, *, authors=None, series_name=None, series_number=None):
    return Book(
        id=book_id,
        title=title,
        authors=authors or ["Автор"],
        series_name=series_name,
        series_number=series_number,
    )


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


# --------------------------------------------------------------------------- #
# Диапазон книг в имени файла
# --------------------------------------------------------------------------- #

def test_merge_plan_gets_series_number_range():
    """Серия «Воздушные фрегаты» 5 томов → «Воздушные фрегаты 1-5.epub»."""
    books = [
        _book(i, f"Том {i}", series_name="Воздушные фрегаты", series_number=i)
        for i in range(1, 6)
    ]

    plan = make_plans(books, DownloadMode.MERGE, title="Воздушные фрегаты")[0]

    assert plan.books_range == "1-5"
    assert plan_filename(plan) == "Воздушные фрегаты 1-5.epub"
    assert plan_caption(plan) == "Воздушные фрегаты (1-5)"


def test_merge_plan_without_numbers_counts_by_order():
    """У страницы автора номеров томов нет — диапазон по порядку в файле."""
    books = [_book(i, f"Книга {i}") for i in range(1, 31)]

    plan = make_plans(books, DownloadMode.MERGE, title="Толстой")[0]

    assert plan.books_range == "1-30"
    assert plan_filename(plan) == "Толстой 1-30.epub"


def test_range_from_mixed_series_is_not_min_max():
    """Разные серии в одной пачке: номера 1–7 из разных серий дали бы «1-7»."""
    books = [
        _book(1, "Юнга", series_name="Фрегаты", series_number=1),
        _book(2, "Стрелок", series_name="Стрелок", series_number=7),
    ]

    assert books_range_label(books) == "1-2"


def test_single_book_has_no_range():
    plan = make_plans([_book(1, "Юнга")], DownloadMode.SEPARATE)[0]

    assert plan.books_range == ""
    assert plan_filename(plan) == "Юнга.epub"
    assert plan_caption(plan) == "Юнга"


def test_range_label_ignores_order_of_numbers():
    books = [
        _book(1, "Том 5", series_name="Серия", series_number=5),
        _book(2, "Том 2", series_name="Серия", series_number=2),
        _book(3, "Том 9", series_name="Серия", series_number=9),
    ]

    assert books_range_label(books) == "2-9"
