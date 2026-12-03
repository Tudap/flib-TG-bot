"""Утилиты нормализации и сравнения текста.

Здесь живёт вся «дешёвая» лингвистика проекта: приведение запросов к
сравнимому виду, эвристики «похоже на фамилию», нечёткое сравнение строк и
русские склонения для сообщений бота.

Модуль намеренно не зависит ни от aiogram, ни от сети — его можно тестировать
изолированно.
"""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher

__all__ = [
    "normalize",
    "normalize_loose",
    "tokens",
    "strip_edition_notes",
    "strip_series_suffix",
    "similarity",
    "token_coverage",
    "looks_like_person_name",
    "is_probably_surname",
    "plural_ru",
    "shorten",
    "clean_spaces",
    "title_key",
]

# Символы, которые в названиях книг несут смысл и потому заменяются пробелом,
# а не удаляются: иначе "Осколки-клана" и "Осколкиклана" станут разными ключами.
_PUNCT_RE = re.compile(r"[^\w\s]+", re.UNICODE)
_SPACES_RE = re.compile(r"\s+", re.UNICODE)

# Пометки в квадратных скобках: "[c издательской обложкой]", "[с иллюстрациями]".
# Это не часть названия — при группировке томов их надо отбрасывать.
_EDITION_NOTE_RE = re.compile(r"\[[^\]]{0,80}\]")

# Хвост вида "(Игнис #2)" — серия, вынесенная прямо в название.
_SERIES_SUFFIX_RE = re.compile(r"\(\s*[^()]{1,80}#\s*\d+\s*\)\s*$")

# «Твёрдый знак» и типографские кавычки после NFKC иногда мешают сравнению.
_TRANSLATE = {
    "ё": "е",
    "Ё": "Е",
    "«": " ",
    "»": " ",
    "“": " ",
    "”": " ",
    "„": " ",
    "’": "'",
    "–": "-",
    "—": "-",
    "…": "...",
}


def normalize(text: str) -> str:
    """Жёсткая нормализация для сравнения «на равенство».

    Приводит регистр, убирает ё-различие, схлопывает пунктуацию в пробелы и
    лишние пробелы. Результат — lowercase-строка из слов и цифр.
    """
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", text)
    for src, dst in _TRANSLATE.items():
        text = text.replace(src, dst)
    text = _PUNCT_RE.sub(" ", text.lower())
    return _SPACES_RE.sub(" ", text).strip()


def normalize_loose(text: str) -> str:
    """Нормализация без пробелов — для «слипшихся» сравнений и ключей кэша."""
    return normalize(text).replace(" ", "")


def clean_spaces(text: str) -> str:
    """Убирает повторные пробелы и обрезает края, сохраняя регистр."""
    return _SPACES_RE.sub(" ", (text or "").replace("\u00a0", " ")).strip()


def tokens(text: str) -> list[str]:
    """Список нормализованных токенов запроса."""
    return [t for t in normalize(text).split(" ") if t]


def strip_edition_notes(title: str) -> str:
    """Удаляет пометки издания в квадратных скобках и висячие разделители."""
    cleaned = _EDITION_NOTE_RE.sub(" ", title or "")
    cleaned = clean_spaces(cleaned)
    return cleaned.strip(" -–—.,:;")


def strip_series_suffix(title: str) -> str:
    """Удаляет хвост «(Серия #N)» из названия."""
    return clean_spaces(_SERIES_SUFFIX_RE.sub("", title or ""))


def similarity(a: str, b: str) -> float:
    """Коэффициент похожести двух строк в диапазоне 0..1.

    Комбинирует посимвольное отношение (SequenceMatcher) с покрытием токенов:
    «широков алексей» против «алексей викторович широков» должен давать высокий
    балл, хотя посимвольно строки далеки.
    """
    na, nb = normalize(a), normalize(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    ratio = SequenceMatcher(None, na, nb).ratio()
    coverage = token_coverage(na, nb)
    # Взвешенная смесь: покрытие токенов важнее для имён и названий.
    return max(ratio, coverage * 0.95)


def token_coverage(query: str, candidate: str) -> float:
    """Доля токенов запроса, найденных в кандидате (с учётом префиксов).

    Используется как «насколько полно запрос объясняет кандидата».
    """
    q = tokens(query)
    c = tokens(candidate)
    if not q or not c:
        return 0.0
    c_joined = " ".join(c)
    hits = 0
    for token in q:
        if token in c or any(tok.startswith(token) for tok in c) or token in c_joined:
            hits += 1
    return hits / len(q)


# --- эвристики «это фамилия?» -------------------------------------------------

# Типичные русские фамильные окончания. Список заведомо неполный: он нужен
# только для того, чтобы отличить «Широков» (автор) от «Война» (название).
_SURNAME_SUFFIXES = (
    "ов", "ев", "ёв", "ин", "ын", "ский", "цкий", "ая", "ий", "ой",
    "ко", "ук", "юк", "ян", "дзе", "швили", "енко", "чук", "ич", "их",
    "ых", "овский", "евский", "инский",
)

# Слова, которые часто встречаются в названиях и не должны считаться фамилией.
_TITLE_STOPWORDS = frozenset(
    """
    война войны мир путь время жизнь смерть любовь кровь тьма свет огонь
    земля небо море лес город дом дверь ночь день год век тень игра игры
    история хроники хроника сага сказание легенда тайна тайны осколки клан
    клана академия магия школа король королева принц принцесса дракон
    империя республика корона меч щит стрела зима весна осень лето
    тома том книга книги часть части цикл серия сборник антология
    """.split()
)

# Служебные слова, которые не могут быть частью фамилии.
_NOT_NAME_WORDS = frozenset(
    "и в во на с со по для от до из за под над без про при том книга часть".split()
)


def is_probably_surname(word: str) -> bool:
    """Эвристика: одно слово похоже на русскую фамилию."""
    w = normalize(word)
    if len(w) < 3 or " " in w:
        return False
    if w in _TITLE_STOPWORDS or w in _NOT_NAME_WORDS:
        return False
    return w.endswith(_SURNAME_SUFFIXES)


def looks_like_person_name(query: str) -> bool:
    """Эвристика: запрос целиком похож на имя автора.

    Истинно, если это 1–3 слова, каждое с заглавной буквы, и либо последнее
    слово похоже на фамилию, либо слов два и больше (типичное «Имя Фамилия»).
    """
    raw = clean_spaces(query)
    if not raw:
        return False
    # Цифры и маркеры томов сразу исключают «автора».
    if re.search(r"\d", raw):
        return False
    words = raw.split()
    if len(words) > 4:
        return False
    if any(w.lower() in _NOT_NAME_WORDS for w in words):
        return False
    capitalized = sum(1 for w in words if w[:1].isupper())
    if capitalized < len(words) - (1 if len(words) > 2 else 0):
        return False
    if is_probably_surname(words[-1]):
        return True
    # «Лев Толстой», «Аркадий и Борис Стругацкие» — два слова с заглавных.
    return len(words) in (2, 3) and capitalized == len(words)


def title_key(title: str) -> str:
    """Ключ группировки: название без пометок издания и хвостов серии."""
    return normalize(strip_series_suffix(strip_edition_notes(title)))


def plural_ru(number: int, one: str, few: str, many: str) -> str:
    """Русское склонение: 1 книга, 2 книги, 5 книг."""
    n = abs(int(number)) % 100
    if 11 <= n <= 19:
        return many
    n %= 10
    if n == 1:
        return one
    if 2 <= n <= 4:
        return few
    return many


def shorten(text: str, limit: int = 120, *, suffix: str = "…") -> str:
    """Обрезает текст по границе слова, добавляя многоточие."""
    text = clean_spaces(text)
    if len(text) <= limit:
        return text
    cut = text[: limit - len(suffix)]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,.;:-") + suffix
