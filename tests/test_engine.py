"""Тесты классификации запросов (без сети — на фейковом API)."""

import pytest

from bot.flibusta.flibusta_api import AuthorHit, SearchResults
from bot.models import Author, Book, SearchKind
from bot.search.engine import SearchEngine, SearchUnavailable


class FakeAPI:
    """Заглушка FlibustaAPI: возвращает фиксированные результаты поиска."""

    def __init__(self, authors=None, series=None, books=None, author_books=None, series_books=None):
        self._authors = authors or []
        self._series = series or []
        self._books = books or []
        self._author_books = author_books or []
        self._series_books = series_books or []

    async def search_authors(self, query, *, limit=8):
        return self._authors

    async def search_series(self, query, *, limit=8):
        return self._series

    async def search_books(self, query, *, limit=10):
        return self._books

    async def author_books(self, author_id, *, limit=None):
        return self._author_books

    async def series_books(self, series_id):
        return self._series_books


def _book(book_id, title, *, authors=None, series_name=None, series_number=None):
    return Book(
        id=book_id,
        title=title,
        authors=authors or ["Алексей Викторович Широков"],
        series_name=series_name,
        series_number=series_number,
    )


@pytest.mark.asyncio
async def test_surname_query_classified_as_author():
    api = FakeAPI(
        authors=[AuthorHit(Author(id=1, name="Лев Николаевич Толстой"), exact=False, score=0.55)],
        books=[_book(1, "Граф Толстой", authors=["Биограф"])],
    )
    engine = SearchEngine(api)
    outcome = await engine.search("Толстой")
    assert outcome.kind is SearchKind.AUTHOR


@pytest.mark.asyncio
async def test_title_query_classified_as_title():
    api = FakeAPI(
        authors=[],
        series=[],
        books=[_book(1, "Осколки клана. Том 1"), _book(2, "Осколки клана. Том 2")],
    )
    engine = SearchEngine(api)
    outcome = await engine.search("Осколки клана")
    assert outcome.kind is SearchKind.TITLE


@pytest.mark.asyncio
async def test_exact_series_classified_as_series():
    from bot.flibusta.flibusta_api import SeriesHit
    from bot.models import SeriesRef

    api = FakeAPI(
        series=[SeriesHit(id=5, name="Гарри Поттер", books_count=7, exact=True, score=1.0)],
        series_books=SeriesRef(id=5, name="Гарри Поттер", books=[_book(1, "Книга 1")]),
    )
    engine = SearchEngine(api)
    outcome = await engine.search("Гарри Поттер")
    assert outcome.kind is SearchKind.SERIES


@pytest.mark.asyncio
async def test_no_results_is_unknown():
    api = FakeAPI()
    engine = SearchEngine(api)
    outcome = await engine.search("zzzzz")
    assert outcome.kind in (SearchKind.UNKNOWN, SearchKind.AMBIGUOUS)


# --------------------------------------------------------------------------- #
# Различение однофамильцев
# --------------------------------------------------------------------------- #

from bot.search.engine import author_matches_query  # noqa: E402


def test_author_matches_query_ignores_substring_noise():
    # Флибуста ищет подстрокой: «Оченков» приносит Боченковых и Петроченковых.
    assert author_matches_query("Оченков", "Иван Валерьевич Оченков")
    assert not author_matches_query("Оченков", "Андрей Иванович Боченков")
    assert not author_matches_query("Оченков", "Антон Сергеевич Петроченков")


def test_author_matches_query_handles_case_and_gender_forms():
    assert author_matches_query("Толстой", "Лев Николаевич Толстой")
    assert author_matches_query("Толстой", "Александра Николаевна Толстая")
    # Падежная форма — та же фамилия.
    assert author_matches_query("Пушкин", "Александр Сергеевич Пушкина")
    assert author_matches_query("Лев Толстой", "Лев Николаевич Толстой")


def _hits(*specs):
    return [
        AuthorHit(Author(id=i, name=name, books_count=count), score=score)
        for i, (name, count, score) in enumerate(specs, start=1)
    ]


@pytest.mark.asyncio
async def test_ambiguous_surname_asks_to_choose_author():
    api = FakeAPI(
        authors=_hits(
            ("Лев Николаевич Толстой", 880, 0.85),
            ("Алексей Николаевич Толстой", 353, 0.85),
            ("Елена Владимировна Хаецкая", 181, 0.5),
        )
    )
    engine = SearchEngine(api)
    outcome = await engine.search("Толстой")

    assert outcome.kind is SearchKind.AUTHOR
    # Экран выбора: только авторы, книги ещё не загружены.
    assert [a.name for a in outcome.authors] == [
        "Лев Николаевич Толстой",
        "Алексей Николаевич Толстой",
    ]
    assert outcome.books == [] and outcome.series == []
    assert "выбери нужного" in outcome.explanation


@pytest.mark.asyncio
async def test_ambiguous_authors_sorted_by_books_count():
    api = FakeAPI(
        authors=_hits(
            ("Пётр Толстой", 1, 0.85),
            ("Лев Николаевич Толстой", 880, 0.85),
        )
    )
    engine = SearchEngine(api)
    outcome = await engine.search("Толстой")

    # У однофамильцев первым идёт самый известный, а не самый «точный».
    assert outcome.authors[0].name == "Лев Николаевич Толстой"


@pytest.mark.asyncio
async def test_author_choice_sorted_by_books_count_not_score():
    """Оценка похожести уже отработала в фильтре — в списке важнее объём.

    «Толстая» (женская форма, оценка ниже) с 7 книгами должна стоять выше
    однофамильца с одной книгой, иначе она уезжает в самый конец списка.
    """
    api = FakeAPI(
        authors=_hits(
            ("Иван Иванович Толстой", 1, 0.9),
            ("Александра Николаевна Толстая", 7, 0.6),
        )
    )
    engine = SearchEngine(api)
    outcome = await engine.search("Толстой")

    assert [a.name for a in outcome.authors] == [
        "Александра Николаевна Толстая",
        "Иван Иванович Толстой",
    ]


@pytest.mark.asyncio
async def test_unique_surname_loads_books_without_choosing():
    api = FakeAPI(
        authors=_hits(
            ("Иван Валерьевич Оченков", 38, 0.85),
            ("Андрей Иванович Боченков", 6, 0.85),
        ),
        author_books=[_book(1, "Юнга", series_name="Воздушные фрегаты", series_number=1)],
    )
    engine = SearchEngine(api)
    outcome = await engine.search("Оченков")

    assert outcome.kind is SearchKind.AUTHOR
    assert len(outcome.authors) == 1
    assert outcome.authors[0].name == "Иван Валерьевич Оченков"
    assert [b.id for b in outcome.ordered_books()] == [1]


@pytest.mark.asyncio
async def test_full_name_query_prefers_author_over_book_title():
    # Книга «Лев Толстой и жена…» даёт по названию 0.85 — автор должен выиграть.
    api = FakeAPI(
        authors=_hits(("Лев Николаевич Толстой", 880, 0.7)),
        books=[_book(1, "Лев Толстой и жена. Смешной старик")],
    )
    engine = SearchEngine(api)
    outcome = await engine.search("Лев Толстой")

    assert outcome.kind is SearchKind.AUTHOR
    # Но поиск по названию остаётся доступен кнопкой-альтернативой.
    assert SearchKind.TITLE in outcome.alternatives


@pytest.mark.asyncio
async def test_exact_author_never_asks_to_choose():
    api = FakeAPI(
        authors=[
            AuthorHit(Author(id=1, name="Лев Николаевич Толстой"), exact=True, score=1.0),
            AuthorHit(Author(id=2, name="Лев Николаевич Толстой-младший"), score=0.85),
        ],
        author_books=[_book(1, "Анна Каренина")],
    )
    engine = SearchEngine(api)
    outcome = await engine.search("Лев Николаевич Толстой")

    assert len(outcome.authors) == 1
    assert outcome.authors[0].id == 1


@pytest.mark.asyncio
async def test_author_choice_from_alternative_search():
    api = FakeAPI(
        authors=_hits(
            ("Лев Николаевич Толстой", 880, 0.85),
            ("Алексей Николаевич Толстой", 353, 0.85),
        )
    )
    engine = SearchEngine(api)
    outcome = await engine.search_as("Толстой", SearchKind.AUTHOR)

    assert len(outcome.authors) == 2
    assert outcome.books == []


class _FlakyAPI(FakeAPI):
    """API, у которого одна из веток поиска падает (Флибуста отдаёт 502)."""

    def __init__(self, fail: str, **kwargs) -> None:
        super().__init__(**kwargs)
        self._fail = fail

    async def search_series(self, query, *, limit=8):
        if self._fail == "series":
            raise RuntimeError("HTTP 502")
        return await super().search_series(query, limit=limit)

    async def search_books(self, query, *, limit=10):
        if self._fail == "books":
            raise RuntimeError("HTTP 502")
        return await super().search_books(query, limit=limit)


@pytest.mark.asyncio
async def test_partial_search_failure_still_returns_author():
    api = _FlakyAPI(
        "series",
        authors=_hits(("Иван Валерьевич Оченков", 38, 0.85)),
        author_books=[_book(1, "Юнга")],
    )
    engine = SearchEngine(api)
    outcome = await engine.search("Оченков")

    # Серии не ответили — но автора всё равно показываем.
    assert outcome.kind is SearchKind.AUTHOR
    assert outcome.authors[0].name == "Иван Валерьевич Оченков"


@pytest.mark.asyncio
async def test_all_searches_failing_gives_empty_result_not_exception():
    api = _FlakyAPI("books")
    engine = SearchEngine(api)
    outcome = await engine.search("чтотонепонятное")

    assert outcome.kind in (SearchKind.UNKNOWN, SearchKind.AMBIGUOUS)
    assert outcome.books == []


@pytest.mark.asyncio
async def test_single_word_surname_prefers_authors_over_same_named_book():
    # «Иванов» — и пьеса Чехова (точное название), и куча однофамильцев.
    api = FakeAPI(
        authors=_hits(
            ("Валерий Григорьевич Иванов", 17, 0.85),
            ("Александр Иванович Иванов (писатель)", 1, 0.85),
        ),
        books=[_book(1, "Иванов")],
    )
    engine = SearchEngine(api)
    outcome = await engine.search("Иванов")

    assert outcome.kind is SearchKind.AUTHOR
    assert len(outcome.authors) == 2


@pytest.mark.asyncio
async def test_single_word_surname_keeps_title_when_author_is_unique():
    api = FakeAPI(
        authors=_hits(("Валерий Григорьевич Иванов", 17, 0.85)),
        books=[_book(1, "Иванов")],
        author_books=[_book(2, "Повесть")],
    )
    engine = SearchEngine(api)
    outcome = await engine.search("Иванов")

    # Автор один — спрашивать нечего, грузим его книги.
    assert outcome.kind is SearchKind.AUTHOR
    assert len(outcome.authors) == 1


@pytest.mark.asyncio
async def test_exact_series_beats_surname_rule():
    from bot.flibusta.flibusta_api import SeriesHit

    from bot.models import SeriesRef

    api = FakeAPI(
        authors=_hits(
            ("Иван Иванов", 5, 0.85),
            ("Пётр Иванов", 3, 0.85),
        ),
        series=[SeriesHit(id=1, name="Иванов", books_count=4, exact=True, score=1.0)],
        series_books=SeriesRef(id=1, name="Иванов", books=[_book(1, "Том 1")]),
    )
    engine = SearchEngine(api)
    outcome = await engine.search("Иванов")

    assert outcome.kind is SearchKind.SERIES


@pytest.mark.asyncio
async def test_retry_recovers_series_branch_after_transient_error():
    class _OnceFlaky(FakeAPI):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.calls = 0

        async def search_series(self, query, *, limit=8):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("HTTP 502")
            return self._series

    from bot.flibusta.flibusta_api import SeriesHit
    from bot.models import SeriesRef

    api = _OnceFlaky(
        series=[SeriesHit(id=1824, name="Гарри Поттер", books_count=16, exact=True, score=1.0)],
        series_books=SeriesRef(id=1824, name="Гарри Поттер", books=[_book(1, "Книга 1")]),
    )
    engine = SearchEngine(api)
    outcome = await engine.search("Гарри Поттер")

    assert api.calls == 2  # первый упал, повтор прошёл
    assert outcome.kind is SearchKind.SERIES


def test_series_books_sorted_by_number_not_page_order():
    """Страница серии отдаёт книги вразнобой — на выходе должен быть порядок."""
    from bot.flibusta.flibusta_api import _parse_series_page

    html = """
    <h1 class="title">Гарри Поттер</h1>
    <td><b>Авторы:</b></td><td><a href="/a/1">Джоан Роулинг</a></td>
    <input type="checkbox" id="-1824" name="bchk7"> - 7. <a href="/b/7">Дары Смерти</a> <a href="/b/7/fb2">fb2</a>
    <input type="checkbox" id="-1824" name="bchk4"> - 4. <a href="/b/4">Кубок огня</a> <a href="/b/4/fb2">fb2</a>
    <input type="checkbox" id="-1824" name="bchk1"> - 1. <a href="/b/1">Философский камень</a> <a href="/b/1/fb2">fb2</a>
    """
    ref = _parse_series_page(html, 1824)

    assert [b.series_number for b in ref.books] == [7, 4, 1]  # как на странице
    from bot.grouping.volumes import sort_books_by_volume

    assert [b.series_number for b in sort_books_by_volume(ref.books)] == [1, 4, 7]


class _DeadAPI(FakeAPI):
    """Все три ветки поиска падают: зеркала недоступны."""

    async def search_authors(self, query, *, limit=8):
        raise RuntimeError("connect timeout")

    async def search_series(self, query, *, limit=8):
        raise RuntimeError("connect timeout")

    async def search_books(self, query, *, limit=10):
        raise RuntimeError("connect timeout")


@pytest.mark.asyncio
async def test_all_search_branches_failing_raises_unavailable():
    engine = SearchEngine(_DeadAPI())

    with pytest.raises(SearchUnavailable):
        await engine.search("что-то")


class _CombinedAPI(FakeAPI):
    """API с общим поиском: движок должен использовать именно его."""

    def __init__(self, results, *, fail_times=0, **kwargs):
        super().__init__(**kwargs)
        self.results = results
        self.fail_times = fail_times
        self.combined_calls = 0
        self.legacy_calls = 0

    async def search_authors(self, query, *, limit=8):
        self.legacy_calls += 1
        return await super().search_authors(query, limit=limit)

    async def search_series(self, query, *, limit=8):
        self.legacy_calls += 1
        return await super().search_series(query, limit=limit)

    async def search_books(self, query, *, limit=10):
        self.legacy_calls += 1
        return await super().search_books(query, limit=limit)

    async def search_all(self, query, *, authors_limit=20, series_limit=8, books_limit=10):
        self.combined_calls += 1
        if self.combined_calls <= self.fail_times:
            raise RuntimeError("HTTP 429")
        return self.results


def _author_results(name="Иван Валерьевич Оченков"):
    return SearchResults(
        authors=[AuthorHit(Author(id=1, name=name), exact=False, score=0.85)]
    )


@pytest.mark.asyncio
async def test_engine_uses_combined_search_instead_of_three_requests():
    api = _CombinedAPI(
        _author_results(),
        author_books=[_book(1, "Юнга", series_name="Воздушные фрегаты", series_number=1)],
    )
    engine = SearchEngine(api)

    outcome = await engine.search("Оченков")

    assert outcome.kind is SearchKind.AUTHOR
    assert api.combined_calls == 1
    assert api.legacy_calls == 0
    assert [b.id for b in outcome.ordered_books()] == [1]


@pytest.mark.asyncio
async def test_combined_search_retries_once_after_error():
    api = _CombinedAPI(_author_results(), fail_times=1, author_books=[_book(1, "Юнга")])
    engine = SearchEngine(api)

    outcome = await engine.search("Оченков")

    assert outcome.kind is SearchKind.AUTHOR
    assert api.combined_calls == 2
    assert api.legacy_calls == 0


@pytest.mark.asyncio
async def test_combined_search_failing_twice_raises_unavailable():
    api = _CombinedAPI(_author_results(), fail_times=2)
    engine = SearchEngine(api)

    with pytest.raises(SearchUnavailable):
        await engine.search("Оченков")

    assert api.combined_calls == 2
    assert api.legacy_calls == 0


# --------------------------------------------------------------------------- #
# Порядок слов в имени и пустые карточки авторов
# --------------------------------------------------------------------------- #

from bot.flibusta.flibusta_api import SeriesHit  # noqa: E402
from bot.models import SeriesRef  # noqa: E402


class _CardsAPI(FakeAPI):
    """API, где у каждого автора своя страница и свой ответ на обратный запрос."""

    def __init__(self, *, direct, reversed_=None, pages=None, **kwargs):
        super().__init__(authors=direct, **kwargs)
        self._reversed = reversed_ or {}
        self._pages = pages or {}
        self.reversed_queries: list[str] = []

    async def search_authors(self, query, *, limit=8):
        self.reversed_queries.append(query)
        if query in self._reversed:
            return self._reversed[query]
        return await super().search_authors(query, limit=limit)

    async def author_books(self, author_id, *, limit=None):
        return self._pages.get(author_id, [])


@pytest.mark.asyncio
async def test_coauthor_card_without_books_finds_author_in_reversed_order():
    """«Сергей Линник» находит пустую карточку соавторов — ищем «Линник Сергей»."""
    api = _CardsAPI(
        direct=[
            AuthorHit(
                Author(id=1, name="Алексей Вязовский Сергей Линник", books_count=0),
                score=0.5,
            )
        ],
        reversed_={
            "Линник Сергей": [
                AuthorHit(Author(id=2, name="Сергей Линник", books_count=36), score=0.9)
            ]
        },
        pages={2: [_book(712255, "15 ножевых", authors=["Сергей Линник"],
                         series_name="15 ножевых", series_number=2)]},
    )
    engine = SearchEngine(api)
    outcome = await engine.search("Сергей Линник")

    assert "Линник Сергей" in api.reversed_queries
    assert outcome.kind is SearchKind.AUTHOR
    assert [a.name for a in outcome.authors] == ["Сергей Линник"]
    assert [b.id for b in outcome.ordered_books()] == [712255]


@pytest.mark.asyncio
async def test_title_query_does_not_trigger_reversed_author_search():
    api = _CardsAPI(
        direct=[],
        books=[_book(1, "Осколки клана. Том 1"), _book(2, "Осколки клана. Том 2")],
    )
    engine = SearchEngine(api)
    outcome = await engine.search("Осколки клана")

    assert outcome.kind is SearchKind.TITLE
    assert api.reversed_queries == ["Осколки клана"]  # только исходный запрос


@pytest.mark.asyncio
async def test_empty_author_card_falls_back_to_namesake_with_books():
    """Карточка с тем же именем пустая — берём другого автора с книгами."""
    api = _CardsAPI(
        direct=_hits(
            ("Иван Петрович Петров", 7, 0.9),
            ("Иван Петров", 0, 0.8),
        ),
        pages={2: [_book(5, "Повесть", authors=["Иван Петров"])]},
    )
    engine = SearchEngine(api)
    outcome = await engine.search("Иван Петров")

    assert outcome.kind is SearchKind.AUTHOR
    assert [a.name for a in outcome.authors] == ["Иван Петров"]
    assert [b.id for b in outcome.ordered_books()] == [5]


@pytest.mark.asyncio
async def test_single_word_namesake_card_asks_to_choose():
    """«Толстой» — точная карточка-однофамилец без книг не должна скрывать Льва."""
    api = _CardsAPI(
        direct=[
            AuthorHit(Author(id=112836, name="Толстой", books_count=0), exact=True, score=1.0),
            AuthorHit(Author(id=12507, name="Лев Николаевич Толстой", books_count=883), score=0.9),
        ],
    )
    engine = SearchEngine(api)
    outcome = await engine.search("Толстой")

    assert outcome.kind is SearchKind.AUTHOR
    assert [a.name for a in outcome.authors] == ["Лев Николаевич Толстой", "Толстой"]
    assert outcome.books == []
    assert "выбери нужного" in outcome.explanation


@pytest.mark.asyncio
async def test_empty_series_falls_back_to_title_search():
    """Серия найдена, но книг в ней нет — показываем книги по названию."""
    api = _CardsAPI(
        direct=[],
        series=[SeriesHit(id=114268, name="Не Гамлет", books_count=1, exact=True, score=1.0)],
        series_books=SeriesRef(id=114268, name="Не Гамлет", books=[]),
        books=[_book(895422, "Не Гамлет", authors=["Сергей Линник"])],
    )
    engine = SearchEngine(api)
    outcome = await engine.search("Не Гамлет")

    assert outcome.kind is SearchKind.TITLE
    assert outcome.series == []
    assert [b.id for b in outcome.books] == [895422]


@pytest.mark.asyncio
async def test_empty_series_without_books_stays_series():
    api = _CardsAPI(
        direct=[],
        series=[SeriesHit(id=114268, name="Не Гамлет", books_count=1, exact=True, score=1.0)],
        series_books=SeriesRef(id=114268, name="Не Гамлет", books=[]),
    )
    engine = SearchEngine(api)
    outcome = await engine.search("Не Гамлет")

    assert outcome.kind is SearchKind.SERIES
    assert [ref.id for ref in outcome.series] == [114268]
