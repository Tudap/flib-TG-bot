"""Тесты разбора двух разметок Флибусты: полной и «лёгкой».

Сайт отдаёт страницы автора и серии то с ``<input type="checkbox">`` и
ссылками на fb2/epub, то простыми строками «1. <a href="/b/…">Название</a>
858K». Парсер обязан понимать обе, иначе книги находятся, но «у автора нет
книг» — что и случилось с «Сергей Линник».
"""

from __future__ import annotations

from bot.flibusta.flibusta_api import _parse_author_page, _parse_series_page

LIGHT_AUTHOR_PAGE = """
<div id="main" class="clear-block">
  <h1 class="title">Сергей Линник</h1>
  <h4><a href="/s/79286">15 ножевых</a></h4>
  1. <a href="/b/712255">15 ножевых</a> 1409K<br>
  2. <a href="/b/748390">Фельдшер скорой</a> 1405K<br>
  <h4><a href="/s/73502">Сапер</a></h4>
  1. <a href="/b/680135">Сапер</a> 2462K<br>
  2. <a href="/b/659792">Сапер. Том II</a> 854K (книга удалена из библиотеки)<br>
  3. <a href="/b/743563">Побег на войну</a> 1509K<br>
  <h4>Вне серий</h4>
  <a href="/b/635237">Бочка, полная добра</a> 115K<br>
  <a href="/b/811304">Клятва врача</a> 2485K (книга удалена из библиотеки)<br>
</div>
<div id="sidebar-right" class="sidebar">
  1. <a href="/b/999999">Популярная книга из сайдбара</a> 1K<br>
</div>
"""

FULL_AUTHOR_PAGE = """
<h1 class="title">Лев Николаевич Толстой</h1>
<h4><a href="/s/1234"><span class="highlight">Война</span> и мир</a></h4>
<input type="checkbox" id="-1234" name="bchk100"> - 1. <a href="/b/100">Война и мир. Том 1</a>
  <a href="/b/100/fb2">fb2</a> <a href="/b/100/epub">epub</a>
<input type="checkbox" id="" name="bchk101"> - <a href="/b/101">Анна Каренина</a>
  <a href="/b/101/fb2">fb2</a>
"""

LIGHT_SERIES_PAGE = """
<div id="main" class="clear-block">
  <h1 class="title">Не Гамлет</h1>
  1. <a href="/b/895422">Не Гамлет</a> - <a href="/a/231449">Сергей Линник</a><br>
  2. <a href="/b/895423">Не Гамлет. Том 2</a> - <a href="/a/231449">Сергей Линник</a>,
     <a href="/a/1">Алексей Вязовский</a><br>
</div>
<div id="sidebar-right" class="sidebar">
  1. <a href="/b/999999">Чужая книга</a> - <a href="/a/2">Кто-то ещё</a><br>
</div>
"""


def test_light_author_page_splits_books_by_series_header():
    name, books = _parse_author_page(LIGHT_AUTHOR_PAGE)

    assert name == "Сергей Линник"
    assert [(b.series_name, b.series_number, b.title) for b in books] == [
        ("15 ножевых", 1, "15 ножевых"),
        ("15 ножевых", 2, "Фельдшер скорой"),
        ("Сапер", 1, "Сапер"),
        ("Сапер", 3, "Побег на войну"),
        (None, None, "Бочка, полная добра"),
    ]
    assert [b.series_id for b in books] == [79286, 79286, 73502, 73502, None]


def test_light_author_page_skips_deleted_books_and_sidebar():
    _, books = _parse_author_page(LIGHT_AUTHOR_PAGE)

    titles = [b.title for b in books]
    assert "Сапер. Том II" not in titles  # помечена «удалена из библиотеки»
    assert "Клятва врача" not in titles
    # «Популярные книги» из сайдбара не должны попасть в список автора.
    assert "Популярная книга из сайдбара" not in titles


def test_light_author_page_reads_size_and_leaves_formats_unknown():
    _, books = _parse_author_page(LIGHT_AUTHOR_PAGE)

    assert books[0].size_kb == 1409
    # В лёгкой разметке нет ссылок на fb2/epub: сказать «только djvu» нельзя.
    assert all(not b.formats_known for b in books)
    assert all(not b.only_other_formats for b in books)


def test_full_author_page_keeps_formats_and_series():
    _, books = _parse_author_page(FULL_AUTHOR_PAGE)

    assert [(b.title, b.series_id, b.series_number) for b in books] == [
        ("Война и мир. Том 1", 1234, 1),
        ("Анна Каренина", None, None),
    ]
    assert books[0].has_fb2 and books[0].has_epub
    assert books[1].has_fb2 and not books[1].has_epub
    assert all(b.formats_known for b in books)


def test_light_series_page_reads_book_authors_from_rows():
    ref = _parse_series_page(LIGHT_SERIES_PAGE, 114268)

    assert ref.name == "Не Гамлет"
    assert [(b.id, b.series_number, b.title) for b in ref.books] == [
        (895422, 1, "Не Гамлет"),
        (895423, 2, "Не Гамлет. Том 2"),
    ]
    assert ref.books[0].authors == ["Сергей Линник"]
    assert ref.books[1].authors == ["Сергей Линник", "Алексей Вязовский"]
    # Автор серии — объединение авторов её книг.
    assert ref.author == "Сергей Линник, Алексей Вязовский"
    assert [b.id for b in ref.books] == [895422, 895423]  # без книги из сайдбара