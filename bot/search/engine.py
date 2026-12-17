"""Умный поиск: классификация запроса + сборка результата.

Это «мозг» бота между пользовательским запросом и слоем данных. Он:

1. ищет авторов, серии и книги одним общим запросом к Флибусте;
2. классифицирует запрос: автор / название книги / серия / неоднозначно;
3. достраивает результат (для автора — его книги по сериям; для серии —
   книги в правильном порядке; для названия — совпавшие книги);
4. возвращает :class:`bot.models.SearchOutcome`, готовый к показу.

Классификация намеренно объяснима: :class:`bot.models.IntentScores` хранит
числовые оценки по каждой трактовке, поэтому в UI можно показать «Понял так:
ищу по автору» и кнопки альтернатив.
"""

from __future__ import annotations

import asyncio
import logging

from bot.flibusta.flibusta_api import (
    AuthorHit,
    FlibustaAPI,
    FlibustaError,
    SeriesHit,
    _score,
)
from bot.grouping.volumes import sort_books_by_volume
from bot.models import (
    Author,
    Book,
    IntentScores,
    SearchKind,
    SearchOutcome,
    SeriesRef,
)
from bot.utils.text import (
    is_probably_surname,
    looks_like_person_name,
    normalize,
    plural_ru,
    token_coverage,
    tokens,
)

__all__ = ["SearchEngine", "SearchUnavailable", "author_matches_query"]

log = logging.getLogger(__name__)


class SearchUnavailable(FlibustaError):
    """Не удалось опросить Флибусту: ни одна ветка поиска не ответила.

    Это не «ничего не нашлось»: поиск не выполнился из-за недоступности
    зеркал/сайта, и пользователю нужно сказать именно это.
    """

# Насколько близко должны быть оценки, чтобы добавить вторую трактовку в
# «альтернативы» (например, «Война и мир» — и книга, и серия).
_ALTERNATIVE_EPSILON = 0.15

# Сколько авторов максимум просим у поиска: нужно, чтобы показать «всех
# Толстых» для выбора (их на Флибусте полтора десятка).
_AUTHOR_SEARCH_LIMIT = 20

# Сколько авторов максимум попадает в экран выбора (столько же отдаёт поиск).
_MAX_AUTHOR_CHOICES = 20

# Минимальная длина общего префикса, при которой считаем слова одним
# «почти тем же» словом: «Толстой» / «Толстая», «Пушкин» / «Пушкина».
_PREFIX_SLACK = 2


# --------------------------------------------------------------------------- #
# Сравнение фамилий
# --------------------------------------------------------------------------- #


def _common_prefix(a: str, b: str) -> int:
    limit = min(len(a), len(b))
    index = 0
    while index < limit and a[index] == b[index]:
        index += 1
    return index


def _same_word(query_word: str, word: str) -> bool:
    """Одно ли это слово с точностью до падежа/рода.

    «Толстой» и «Толстая» — одна фамилия, а «Оченков» и «Боченков» — разные:
    Флибуста ищет подстрокой, поэтому без этой проверки в список авторов
    попадают Боченковы и Петроченковы.
    """
    if query_word == word:
        return True
    if len(query_word) < 3 or len(word) < 3:
        return False
    if word.startswith(query_word) or query_word.startswith(word):
        return True
    threshold = max(4, min(len(query_word), len(word)) - _PREFIX_SLACK)
    return _common_prefix(query_word, word) >= threshold


def author_matches_query(query: str, name: str) -> bool:
    """Похоже ли имя автора на запрос: каждое слово запроса есть в имени."""
    query_tokens = tokens(query)
    name_words = tokens(name)
    if not query_tokens or not name_words:
        return False
    return all(
        any(_same_word(q, word) for word in name_words) for q in query_tokens
    )


def _is_full_name_match(query: str, name: str) -> bool:
    """Запрос — часть имени целыми словами: «Лев Толстой», «Пушкин Александр»."""
    query_tokens = tokens(query)
    name_words = tokens(name)
    return len(query_tokens) >= 2 and all(q in name_words for q in query_tokens)


def _has_extra_name_words(query: str, name: str) -> bool:
    """В имени автора есть лишние слова сверх запроса.

    «Лев Толстой» → «Лев Николаевич Толстой»: лишнее только отчество, это тот
    же автор. А «Сергей Линник» → «Алексей Вязовский Сергей Линник»: два
    лишних слова, это уже соавторская карточка, и она часто пустая.
    """
    return len(tokens(name)) - len(tokens(query)) > 1


class SearchEngine:
    """Классифицирует запрос и собирает SearchOutcome поверх FlibustaAPI."""

    def __init__(self, api: FlibustaAPI) -> None:
        self.api = api

    # ------------------------------------------------------------------ #
    # Классификация
    # ------------------------------------------------------------------ #

    async def _classify(
        self,
        query: str,
    ) -> tuple[IntentScores, list[AuthorHit], list[SeriesHit], list[Book]]:
        """Ищет авторов, серии и книги и считает оценки трактовок.

        Основной путь — один общий запрос ``/booksearch?ask=…``. Если API не
        умеет ``search_all`` (например, заглушка в тестах), запрашиваем три
        ветки параллельно. Частичный сбой веток деградирует до того, что
        успели найти; если не ответила ни одна ветка, бросаем
        :class:`SearchUnavailable`, а не притворяемся, что «ничего не нашлось».
        """
        # Основной путь — один общий запрос /booksearch?ask=…: он сразу отдаёт
        # авторов, серии и книги. Старый путь из трёх параллельных запросов
        # оставлен для совместимости с API без search_all (например, заглушек
        # в тестах).
        search_all = getattr(self.api, "search_all", None)
        if callable(search_all):
            limits = {
                "authors_limit": _AUTHOR_SEARCH_LIMIT,
                "series_limit": 8,
                "books_limit": 10,
            }
            try:
                combined = await search_all(query, **limits)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - один повтор, как и раньше
                log.warning("общий поиск не удался: %s; повторяю", exc)
                try:
                    combined = await search_all(query, **limits)
                except asyncio.CancelledError:
                    raise
                except Exception as exc2:  # noqa: BLE001
                    raise SearchUnavailable(
                        f"Флибуста не ответила на запрос {query!r}: {exc2}"
                    ) from exc2
            authors_hits = list(combined.authors)
            series_hits = list(combined.series)
            books = list(combined.books)
        else:
            searches = (
                ("авторы", lambda: self.api.search_authors(query, limit=_AUTHOR_SEARCH_LIMIT)),
                ("серии", lambda: self.api.search_series(query, limit=8)),
                ("книги", lambda: self.api.search_books(query, limit=10)),
            )
            results = await asyncio.gather(
                *(call() for _, call in searches), return_exceptions=True
            )
            collected: list[list] = []
            failed = 0
            for (what, call), result in zip(searches, results):
                if isinstance(result, asyncio.CancelledError):
                    raise result
                if isinstance(result, BaseException):
                    # Флибуста любит отдавать 502 на одну из веток. Один повтор
                    # после того, как остальные запросы улеглись, обычно проходит:
                    # без него точная серия терялась и запрос уходил в «названия».
                    log.warning("поиск (%s) не удался: %s; повторяю", what, result)
                    try:
                        result = await call()
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - деградируем, не падаем
                        log.warning("повтор поиска (%s) тоже не удался: %s", what, exc)
                        failed += 1
                        result = []
                collected.append(list(result))
            if failed == len(searches):
                raise SearchUnavailable(
                    f"все ветки поиска {query!r} недоступны: сайт Флибусты не отвечает"
                )
            authors_hits, series_hits, books = collected

        scores = IntentScores()
        q = normalize(query)
        single_word = len(q.split()) == 1

        # Флибуста чувствительна к порядку слов в имени: «Сергей Линник»
        # может вернуть только соавторскую карточку «Алексей Вязовский Сергей
        # Линник» без книг, а настоящий «Сергей Линник» находится по «Линник
        # Сергей». Если ни одного «чистого» автора нет — повторяем запрос с
        # обратным порядком слов и добавляем найденных авторов к выдаче.
        if self._should_search_reversed(query, authors_hits, series_hits, q):
            known_ids = {hit.author.id for hit in authors_hits}
            for hit in await self._search_authors_reversed(query):
                if hit.author.id in known_ids:
                    continue
                if not author_matches_query(query, hit.author.name):
                    continue
                name_norm = normalize(hit.author.name)
                hit.exact = name_norm == q
                hit.score = 1.0 if hit.exact else _score(name_norm, q)
                authors_hits.append(hit)
                known_ids.add(hit.author.id)

        # --- автор ---
        if authors_hits:
            top = authors_hits[0]
            if top.exact:
                scores.author = 1.0
            elif _is_full_name_match(query, top.author.name):
                # «Лев Толстой» — это имя целиком, а не название книги.
                # Без этого книга «Лев Толстой и жена…» (совпадение 0.85)
                # обгоняла бы автора (0.7) и запрос уходил в поиск по названию.
                scores.author = 1.0
            else:
                # Фамилия в конце имени автора — почти точное совпадение:
                # «Толстой» → «Лев Николаевич Толстой». Ставим максимум, чтобы
                # одиночная фамилия не проигрывала одноимённой книге-биографии
                # («Достоевский» — это в первую очередь автор, а не книга).
                surname_match = single_word and any(
                    normalize(h.author.name).endswith(q) for h in authors_hits[:3]
                )
                if surname_match:
                    scores.author = 1.0
                elif looks_like_person_name(query):
                    scores.author = max(0.7, top.score)
                else:
                    scores.author = top.score
            scores.notes.append(f"автор: {top.author.name} ({scores.author:.2f})")
        else:
            scores.author = 0.35 if looks_like_person_name(query) else 0.0

        # --- серия ---
        if series_hits:
            top = series_hits[0]
            scores.series = 1.0 if top.exact else max(0.0, top.score)
            scores.notes.append(f"серия: {top.name} ({scores.series:.2f})")

        # --- название книги ---
        if books:
            exact_title = any(normalize(b.title) == q for b in books)
            best_title = books[0].title
            coverage = token_coverage(q, best_title)
            # Частичное вхождение («толстой» в «Граф Толстой») не должно
            # обгонять автора — потому понижаем коэффициент.
            scores.title = 1.0 if exact_title else coverage * 0.85
            scores.notes.append(f"книга: {best_title} ({scores.title:.2f})")

        return scores, authors_hits, series_hits, books

    @staticmethod
    def _pick_kind(
        scores: IntentScores,
        *,
        exact_series: bool = False,
    ) -> tuple[SearchKind, list[SearchKind]]:
        """Выбирает трактовку по оценкам; возвращает её и близкие альтернативы.

        ``exact_series`` — есть серия с точно таким названием. Она конкретнее
        любого «похоже на фамилию»: серия «Гарри Поттер» должна побеждать
        автора, набранного по эвристике, даже если обе оценки равны 1.0.
        """
        mapping = {
            SearchKind.AUTHOR: scores.author,
            SearchKind.TITLE: scores.title,
            SearchKind.SERIES: scores.series,
        }
        ordered = sorted(mapping.items(), key=lambda kv: kv[1], reverse=True)
        best_kind, best_score = ordered[0]

        if exact_series and best_kind is not SearchKind.SERIES:
            best_kind = SearchKind.SERIES
            best_score = scores.series
            ordered = sorted(mapping.items(), key=lambda kv: kv[1], reverse=True)

        if best_score <= 0:
            return SearchKind.UNKNOWN, []

        # Допуск на погрешность float: 1.0 - 0.85 в double даёт 0.15000000000000002,
        # и без него «Лев Толстой» терял бы кнопку поиска по названию.
        epsilon = _ALTERNATIVE_EPSILON + 1e-9
        alternatives = [
            kind
            for kind, score in ordered[1:]
            if score > 0 and (best_score - score) <= epsilon
        ]
        # Если лидирует «название», но есть точная серия — серию тоже предлагаем.
        return best_kind, alternatives

    # ------------------------------------------------------------------ #
    # Сборка результата
    # ------------------------------------------------------------------ #

    async def search(self, query: str) -> SearchOutcome:
        """Классифицирует запрос и возвращает готовый результат."""
        scores, authors_hits, series_hits, books = await self._classify(query)
        kind, alternatives = self._pick_kind(
            scores, exact_series=any(hit.exact for hit in series_hits)
        )
        kind = self._prefer_author_for_surname(query, kind, series_hits, authors_hits)
        if kind is SearchKind.AUTHOR and self._needs_author_choice(query, authors_hits):
            return self._author_choice(query, authors_hits, scores)
        return await self._build_outcome(query, kind, alternatives, scores, authors_hits, series_hits, books)

    async def search_as(self, query: str, kind: SearchKind) -> SearchOutcome:
        """Повторяет поиск, принудительно выбрав трактовку (для кнопок-альтернатив)."""
        scores, authors_hits, series_hits, books = await self._classify(query)
        if kind is SearchKind.AUTHOR and self._needs_author_choice(query, authors_hits):
            return self._author_choice(query, authors_hits, scores)
        return await self._build_outcome(query, kind, [], scores, authors_hits, series_hits, books)

    # ------------------------------------------------------------------ #
    # Выбор автора
    # ------------------------------------------------------------------ #

    @staticmethod
    def _should_search_reversed(
        query: str,
        authors_hits: list[AuthorHit],
        series_hits: list[SeriesHit],
        q: str,
    ) -> bool:
        """Повторять ли поиск авторов с обратным порядком слов."""
        if len(q.split()) < 2 or not looks_like_person_name(query):
            return False
        if any(hit.exact for hit in series_hits):
            return False
        relevant = SearchEngine._relevant_authors(query, authors_hits)
        if not relevant:
            # Совсем нет авторов — это может быть название («Осколки клана»),
            # лишний запрос для каждого такого названия не нужен.
            return False
        return all(_has_extra_name_words(query, hit.author.name) for hit in relevant)

    async def _search_authors_reversed(self, query: str) -> list[AuthorHit]:
        """Авторы по запросу с обратным порядком слов («Линник Сергей»)."""
        reordered = " ".join(reversed(query.split()))
        search_all = getattr(self.api, "search_all", None)
        try:
            if callable(search_all):
                combined = await search_all(
                    reordered,
                    authors_limit=_AUTHOR_SEARCH_LIMIT,
                    series_limit=0,
                    books_limit=0,
                )
                return list(combined.authors)
            return list(
                await self.api.search_authors(reordered, limit=_AUTHOR_SEARCH_LIMIT)
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - необязательная попытка
            log.warning(
                "поиск %r с обратным порядком слов не удался: %s", reordered, exc
            )
            return []

    async def _find_author_with_books(
        self,
        query: str,
        failed_id: int | None,
        hits: list[AuthorHit],
    ) -> tuple[AuthorHit, list[Book]] | None:
        """Другой подходящий автор, у которого на странице есть книги.

        Карточка-синоним или соавторская запись может не иметь книг, хотя
        рядом есть настоящий автор с тем же именем.
        """
        candidates: list[AuthorHit] = []
        seen: set[int | None] = {failed_id}
        for hit in self._relevant_authors(query, hits):
            if hit.author.id in seen:
                continue
            candidates.append(hit)
            seen.add(hit.author.id)
        if len(tokens(query)) >= 2:
            for hit in await self._search_authors_reversed(query):
                if hit.author.id in seen:
                    continue
                if not author_matches_query(query, hit.author.name):
                    continue
                candidates.append(hit)
                seen.add(hit.author.id)
        candidates.sort(
            key=lambda h: (
                -(h.author.books_count or 0),
                -h.score,
                h.author.name,
            )
        )
        for candidate in candidates:
            books = await self.api.author_books(candidate.author.id or 0)
            if books:
                return candidate, books
        return None

    @staticmethod
    def _relevant_authors(query: str, hits: list[AuthorHit]) -> list[AuthorHit]:
        """Авторы, чьё имя действительно похоже на запрос.

        Фильтрует по совпадению фамилии, а сортирует по числу книг: у фамилии
        «Толстой» первым должен идти Лев Николаевич (880 книг), а не
        однофамилец с одной. Оценка похожести в сортировке не участвует — она
        уже отработала в фильтре, а в списке выбора важнее «у кого больше
        книг», иначе «Толстая» с 7 книгами уезжала в самый конец.
        """
        relevant = [hit for hit in hits if author_matches_query(query, hit.author.name)]
        relevant.sort(
            key=lambda hit: (
                -(hit.author.books_count or 0),
                -hit.score,
                hit.author.name,
            )
        )
        return relevant[:_MAX_AUTHOR_CHOICES]

    def _prefer_author_for_surname(
        self,
        query: str,
        kind: SearchKind,
        series_hits: list[SeriesHit],
        authors_hits: list[AuthorHit],
    ) -> SearchKind:
        """Одиночная фамилия — это в первую очередь автор, а не книга.

        «Иванов» — и пьеса Чехова, и десяток однофамильцев: точное совпадение с
        названием (1.0) перебивало автора, и пользователь вместо списка
        писателей получал список книг со словом «Иванов» в названии. Если
        запрос — одно слово-фамилия, а авторов с ней несколько, показываем
        авторов. Точная серия при этом остаётся приоритетнее: она конкретнее.
        """
        if kind is not SearchKind.TITLE:
            return kind
        if any(hit.exact for hit in series_hits):
            return kind
        words = query.strip().split()
        if len(words) != 1 or not is_probably_surname(words[0]):
            return kind
        if len(self._relevant_authors(query, authors_hits)) < 2:
            return kind
        return SearchKind.AUTHOR

    def _needs_author_choice(self, query: str, hits: list[AuthorHit]) -> bool:
        """Нужно ли спросить «какой именно автор?».

        Спрашиваем, только если подходящих авторов правда несколько: «Оченков»
        однозначен, «Толстой» — нет. Точное имя и запрос из двух слов
        («Лев Толстой») считаем однозначными.
        """
        relevant = self._relevant_authors(query, hits)
        if len(relevant) < 2:
            return False
        top = relevant[0]
        if len(tokens(query)) < 2 and top.exact:
            # Однословный запрос «Толстой» на «лёгкой» выдаче Флибусты даёт
            # точное совпадение с пустой карточкой-однофамильцем «Толстой»
            # (id 112836). Спрашивать у пользователя, какой именно Толстой,
            # правильнее, чем молча показать «книг не нашёл».
            return True
        if top.exact:
            return False
        return not _is_full_name_match(query, top.author.name)

    def _author_choice(
        self,
        query: str,
        hits: list[AuthorHit],
        scores: IntentScores,
    ) -> SearchOutcome:
        """Результат-заглушка: только список авторов, книги загрузятся после выбора."""
        authors = [hit.author for hit in self._relevant_authors(query, hits)]
        outcome = SearchOutcome(kind=SearchKind.AUTHOR, query=query, scores=scores)
        outcome.authors = authors
        count = len(authors)
        outcome.explanation = (
            f"По запросу «{query}» нашлось {count} "
            f"{plural_ru(count, 'автор', 'автора', 'авторов')} — выбери нужного."
        )
        return outcome


    async def _build_outcome(
        self,
        query: str,
        kind: SearchKind,
        alternatives: list[SearchKind],
        scores: IntentScores,
        authors_hits: list[AuthorHit],
        series_hits: list[SeriesHit],
        books: list[Book],
    ) -> SearchOutcome:
        outcome = SearchOutcome(
            kind=kind,
            query=query,
            scores=scores,
            alternatives=alternatives,
        )

        if kind is SearchKind.AUTHOR and authors_hits:
            relevant = self._relevant_authors(query, authors_hits)
            await self._fill_author(
                outcome,
                relevant[0] if relevant else authors_hits[0],
                authors_hits,
            )
        elif kind is SearchKind.SERIES and series_hits:
            await self._fill_series(outcome, series_hits[0])
            if not outcome.series[0].books and books:
                # Серия нашлась, но книг в ней нет (например, удалены) — не
                # показываем пустую серию, если по названию что-то есть.
                outcome.kind = SearchKind.TITLE
                outcome.series = []
                await self._fill_title(outcome, books, series_hits)
        elif kind is SearchKind.TITLE and books:
            await self._fill_title(outcome, books, series_hits)
        else:
            # Ничего не нашли, но, возможно, есть частичные попадания — покажем их.
            await self._fill_fallback(outcome, authors_hits, series_hits, books)

        return outcome

    async def _fill_author(
        self,
        outcome: SearchOutcome,
        hit: AuthorHit,
        authors_hits: list[AuthorHit] | None = None,
    ) -> None:
        """Автор → его книги, сгруппированные по сериям."""
        author = hit.author
        outcome.authors = [author]
        books = await self.api.author_books(author.id or 0)

        if not books and author.id and authors_hits:
            # Карточка автора без книг (синоним, соавторская запись) — ищем
            # среди других подходящих авторов и в обратном порядке слов.
            alternative = await self._find_author_with_books(
                outcome.query, author.id, authors_hits
            )
            if alternative is not None:
                hit, books = alternative
                author = hit.author
                outcome.authors = [author]

        if not books:
            outcome.explanation = f"Понял, ищу по автору: {author.name}, но книг не нашёл."
            return

        series_map: dict[str | None, SeriesRef] = {}
        standalone: list[Book] = []

        for book in books:
            if book.series_name:
                ref = series_map.setdefault(
                    book.series_name,
                    SeriesRef(id=book.series_id, name=book.series_name),
                )
                ref.books.append(book)
            else:
                standalone.append(book)

        outcome.series = [
            ref for _, ref in sorted(series_map.items(), key=lambda kv: kv[0] or "")
        ]
        for ref in outcome.series:
            ref.books = sort_books_by_volume(ref.books)
        outcome.books = standalone

        total = len(books)
        outcome.explanation = (
            f"Понял, ищу по автору: {author.name}. "
            f"Нашёл {total} {plural_ru(total, 'книгу', 'книги', 'книг')}"
            f"{f' в {len(outcome.series)} {plural_ru(len(outcome.series), 'серии', 'сериях', 'сериях')}' if outcome.series else ''}."
        )

    async def _fill_series(self, outcome: SearchOutcome, hit: SeriesHit) -> None:
        """Серия → книги в правильном порядке."""
        ref = await self.api.series_books(hit.id)
        outcome.series = [ref]
        if ref.books:
            outcome.authors = [Author(id=None, name=ref.books[0].authors_line)]
        count = ref.count
        outcome.explanation = (
            f"Понял, ищу по серии: {ref.name}. "
            f"В серии {count} {plural_ru(count, 'книга', 'книги', 'книг')}."
        )

    async def _fill_title(
        self,
        outcome: SearchOutcome,
        books: list[Book],
        series_hits: list[SeriesHit] | None = None,
    ) -> None:
        """Название → совпавшие книги; если они в одной серии — подскажем её."""
        outcome.books = books
        outcome.explanation = (
            f"Понял, ищу по названию: {books[0].title}. "
            f"Нашёл {len(books)} {plural_ru(len(books), 'совпадение', 'совпадения', 'совпадений')}."
        )
        # Если почти все книги из одной серии — даём пользователю путь «вся серия».
        series_names = [b.series_name for b in books if b.series_name]
        if series_names:
            most_common = max(set(series_names), key=series_names.count)
            if most_common and series_names.count(most_common) >= 2:
                # Общий поиск уже мог вернуть эту серию — не тратим ещё один
                # HTTP-запрос. Если не вернул, ищем отдельно, но сбой этой
                # необязательной подсказки не должен ломать основную выдачу.
                common_norm = normalize(most_common)
                hits = [
                    hit for hit in (series_hits or [])
                    if normalize(hit.name) == common_norm
                ]
                if not hits:
                    try:
                        hits = await self.api.search_series(most_common, limit=1)
                    except Exception as exc:  # noqa: BLE001 - подсказка необязательна
                        log.warning(
                            "не удалось найти серию %r для подсказки: %s",
                            most_common, exc,
                        )
                        hits = []
                if hits:
                    try:
                        outcome.series = [await self.api.series_books(hits[0].id)]
                    except Exception as exc:  # noqa: BLE001
                        log.warning(
                            "не удалось загрузить серию %r для подсказки: %s",
                            most_common, exc,
                        )
                    else:
                        outcome.alternatives = list(
                            dict.fromkeys([*outcome.alternatives, SearchKind.SERIES])
                        )

    async def _fill_fallback(
        self,
        outcome: SearchOutcome,
        authors_hits: list[AuthorHit],
        series_hits: list[SeriesHit],
        books: list[Book],
    ) -> None:
        """Ничего точного — отдаём частичные совпадения и «неоднозначно»."""
        outcome.kind = SearchKind.AMBIGUOUS
        outcome.authors = [h.author for h in authors_hits[:5]]
        outcome.books = books[:10]
        if series_hits:
            for hit in series_hits[:3]:
                try:
                    outcome.series.append(await self.api.series_books(hit.id))
                except Exception as exc:  # noqa: BLE001 - частичная выдача лучше ошибки
                    log.warning(
                        "не удалось загрузить серию %r в неоднозначной выдаче: %s",
                        hit.name, exc,
                    )

        if outcome.authors or outcome.books or outcome.series:
            outcome.explanation = "Запрос неоднозначный — вот что удалось найти:"
        else:
            outcome.kind = SearchKind.UNKNOWN
            outcome.explanation = f"По запросу «{outcome.query}» ничего не нашлось. Попробуйте иначе."
