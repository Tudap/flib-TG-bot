"""Разбор FictionBook 2 (fb2) в структуру, пригодную для сборки epub.

Флибуста отдаёт книги как ``fb2.zip`` (один файл внутри архива) либо как
голый ``.fb2``. Этот модуль отвечает за две вещи:

1. **Распаковка** — :func:`extract_fb2_from_zip` достаёт xml из архива.
2. **Разбор** — :func:`parse_fb2` превращает xml в :class:`Fb2Document`:
   метаданные (название, авторы, серия и её номер, язык, год), обложку,
   картинки и тела документа.

Разбор терпим к реальным файлам: у части книг нет ``<description>``, нет
обложки, нет серии, встречаются несколько ``<body>`` (основной текст +
примечания), ``sequence`` с нечисловым номером и несколько авторов.

Пространства имён: fb2 объявляет ``xmlns="http://www.gribuser.ru/xml/fictionbook/2.0"``,
из-за чего все теги приходят с префиксом ``{ns}``. Здесь мы нормализуем дерево
— убираем namespace у элементов, но сохраняем атрибут ``l:href`` (картинки),
который живёт в xlink-namespace.
"""

from __future__ import annotations

import base64
import binascii
import io
import logging
import re
import zipfile
from dataclasses import dataclass, field
from typing import Iterable

from lxml import etree

__all__ = [
    "Fb2ParseError",
    "Fb2Author",
    "Fb2Image",
    "Fb2Document",
    "parse_fb2",
    "extract_fb2_from_zip",
    "author_line",
    "resolve_image",
    "body_elements",
]

log = logging.getLogger(__name__)

FB2_NS = "http://www.gribuser.ru/xml/fictionbook/2.0"
XLINK_NS = "http://www.w3.org/1999/xlink"
XLINK_HREF = f"{{{XLINK_NS}}}href"

# Теги, внутри которых пробелы значимы (поэзия, цитаты) — их не «схлопываем».
_WHITESPACE_SENSITIVE = {"v", "p", "subtitle", "text-author"}

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


class Fb2ParseError(Exception):
    """Файл не является корректным fb2."""


@dataclass(slots=True)
class Fb2Author:
    """Автор из ``<title-info>``."""

    first_name: str = ""
    middle_name: str = ""
    last_name: str = ""
    nickname: str = ""

    def display(self) -> str:
        """«Имя Отчество Фамилия» без лишних пробелов; иначе nickname."""
        parts = [p for p in (self.first_name, self.middle_name, self.last_name) if p]
        if parts:
            return " ".join(parts)
        return self.nickname


@dataclass(slots=True)
class Fb2Image:
    """Бинарная картинка из ``<binary>``."""

    id: str
    content_type: str
    data: bytes


@dataclass(slots=True)
class Fb2Document:
    """Разобранная книга."""

    source_name: str = ""
    book_title: str = ""
    authors: list[Fb2Author] = field(default_factory=list)
    annotation: str = ""
    lang: str = "ru"
    year: str | None = None
    genres: list[str] = field(default_factory=list)
    sequence_name: str | None = None
    sequence_number: int | None = None
    cover: Fb2Image | None = None
    bodies: list[etree._Element] = field(default_factory=list)
    images: dict[str, Fb2Image] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# Нормализация дерева
# --------------------------------------------------------------------------- #


def _strip_namespace(root: etree._Element) -> None:
    """Убирает fb2-namespace у тегов, сохраняя xlink:href как ``href``.

    После этой функции к любому элементу можно обращаться по локальному имени:
    ``elem.find("title")`` вместо ``elem.find("{ns}title")``.

    Атрибут ``l:href`` переименовывается в ``href``: lxml не разрешает
    создавать атрибуты с двоеточием без объявленного namespace, а держать
    xlink-namespace в сгенерированном XHTML незачем.
    """
    for elem in root.iter():
        if not isinstance(elem.tag, str):
            continue
        if "}" in elem.tag:
            elem.tag = elem.tag.rsplit("}", 1)[-1]

        href = elem.attrib.pop(XLINK_HREF, None)
        if href is not None:
            elem.set("href", href)
        # На некоторых файлах href уже лежит без namespace — ничего не делаем.


def _text_of(elem: etree._Element | None) -> str:
    """Весь текст элемента, схлопнутый в одну строку."""
    if elem is None:
        return ""
    return " ".join("".join(elem.itertext()).split())


def _first(elem: etree._Element | None, name: str) -> etree._Element | None:
    if elem is None:
        return None
    return elem.find(name)


def _all(elem: etree._Element | None, name: str) -> list[etree._Element]:
    if elem is None:
        return []
    return list(elem.findall(name))


# --------------------------------------------------------------------------- #
# Распаковка
# --------------------------------------------------------------------------- #


def extract_fb2_from_zip(data: bytes, preferred_name: str | None = None) -> tuple[bytes, str]:
    """Достаёт fb2 из ответа Флибусты.

    Флибуста отдаёт ``.fb2.zip`` с одним файлом, но бывают архивы с
    несколькими ``.fb2`` и просто голый xml. Возвращает ``(bytes, имя)``.

    :param preferred_name: подсказка, какой файл брать, если в архиве их много
        (например, имя из ``Content-Disposition``).
    """
    if not data:
        raise Fb2ParseError("пустой файл")

    # Голый fb2 (или xml с BOM) — не архив.
    head = data[:64].lstrip(b"\xef\xbb\xbf \r\n\t")
    if head.startswith(b"<?xml") or head.startswith(b"<FictionBook") or head.startswith(b"<fictionbook"):
        return data, preferred_name or "book.fb2"

    if not zipfile.is_zipfile(io.BytesIO(data)):
        raise Fb2ParseError("ответ не является ни fb2, ни zip-архивом")

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = [n for n in archive.namelist() if n.lower().endswith((".fb2", ".xml"))]
            if not names:
                raise Fb2ParseError("в архиве нет .fb2 файла")

            chosen = names[0]
            if preferred_name:
                lowered = preferred_name.lower()
                for name in names:
                    if name.lower() == lowered or name.lower().endswith(lowered):
                        chosen = name
                        break
            return archive.read(chosen), chosen
    except zipfile.BadZipFile as exc:
        raise Fb2ParseError(f"повреждённый архив: {exc}") from exc


# --------------------------------------------------------------------------- #
# Разбор
# --------------------------------------------------------------------------- #


def _parse_authors(title_info: etree._Element | None) -> list[Fb2Author]:
    authors: list[Fb2Author] = []
    for author_el in _all(title_info, "author"):
        author = Fb2Author(
            first_name=_text_of(_first(author_el, "first-name")),
            middle_name=_text_of(_first(author_el, "middle-name")),
            last_name=_text_of(_first(author_el, "last-name")),
            nickname=_text_of(_first(author_el, "nickname")),
        )
        if author.display():
            authors.append(author)
    return authors


def _parse_annotation(title_info: etree._Element | None) -> str:
    """Аннотация: абзацы через пустую строку."""
    annotation = _first(title_info, "annotation")
    if annotation is None:
        return ""
    paragraphs = [_text_of(p) for p in annotation.findall("p")]
    paragraphs = [p for p in paragraphs if p]
    if not paragraphs:
        return _text_of(annotation)
    return "\n\n".join(paragraphs)


def _parse_cover(root: etree._Element, images: dict[str, Fb2Image]) -> Fb2Image | None:
    """Обложка: ``<coverpage><image l:href="#cover.jpg"/></coverpage>``."""
    coverpage = root.find("description/title-info/coverpage")
    if coverpage is None:
        return None
    image_el = coverpage.find("image")
    if image_el is None:
        return None
    href = image_el.get("href") or image_el.get("l:href") or ""
    return resolve_image_from_map(href, images)


def _parse_images(root: etree._Element) -> dict[str, Fb2Image]:
    """Все ``<binary>`` -> словарь по id (ключи в нижнем регистре и как есть)."""
    images: dict[str, Fb2Image] = {}
    for binary in root.findall("binary"):
        image_id = (binary.get("id") or "").strip()
        if not image_id:
            continue
        raw = (binary.text or "").strip()
        if not raw:
            continue
        content_type = (binary.get("content-type") or "image/jpeg").strip().lower()
        content_type = _normalize_mime(content_type)
        try:
            payload = base64.b64decode(raw, validate=False)
        except (binascii.Error, ValueError) as exc:
            log.warning("картинка %s не декодировалась: %s", image_id, exc)
            continue
        if not payload:
            continue
        image = Fb2Image(id=image_id, content_type=content_type, data=payload)
        images[image_id] = image
        images.setdefault(image_id.lower(), image)
    return images


def _normalize_mime(value: str) -> str:
    """Приводит mime-тип к каноничному виду (``image/jpg`` -> ``image/jpeg``)."""
    value = value.strip().lower()
    aliases = {
        "image/jpg": "image/jpeg",
        "image/pjpeg": "image/jpeg",
        "image/x-png": "image/png",
        "text/plain": "text/plain",
    }
    return aliases.get(value, value or "image/jpeg")


def resolve_image_from_map(href: str, images: dict[str, Fb2Image]) -> Fb2Image | None:
    """Находит картинку по ссылке ``#cover.jpg`` (регистронезависимо)."""
    if not href:
        return None
    key = href[1:] if href.startswith("#") else href
    return images.get(key) or images.get(key.lower())


def resolve_image(doc: Fb2Document, href: str) -> Fb2Image | None:
    """Публичная версия :func:`resolve_image_from_map` для готового документа."""
    return resolve_image_from_map(href, doc.images)


def _parse_sequence(title_info: etree._Element | None) -> tuple[str | None, int | None]:
    """Серия и номер: ``<sequence name="Игнис" number="2"/>``."""
    sequence = _first(title_info, "sequence")
    if sequence is None:
        return None, None
    name = (sequence.get("name") or "").strip() or None
    raw_number = (sequence.get("number") or "").strip()
    number: int | None = None
    if raw_number:
        # Бывает "2", "2.5", "II" — берём ведущее целое.
        match = re.match(r"\s*(\d+)", raw_number)
        if match:
            number = int(match.group(1))
    return name, number


def parse_fb2(data: bytes, source_name: str = "") -> Fb2Document:
    """Разбирает fb2 в :class:`Fb2Document`.

    :raises Fb2ParseError: если xml битый или это не FictionBook.
    """
    if not data:
        raise Fb2ParseError("пустые данные")

    # Контрольные символы ломают XML-парсер — вычищаем заранее.
    text = data.decode("utf-8", errors="replace")
    if _CONTROL_RE.search(text):
        text = _CONTROL_RE.sub("", text)
    encoded = text.encode("utf-8")

    parser = etree.XMLParser(
        recover=True,
        resolve_entities=False,
        no_network=True,
        huge_tree=True,
        remove_blank_text=False,
    )
    try:
        root = etree.fromstring(encoded, parser=parser)
    except etree.XMLSyntaxError as exc:
        raise Fb2ParseError(f"некорректный XML: {exc}") from exc

    if root is None:
        raise Fb2ParseError("не удалось разобрать документ")

    # recover=True может вернуть пустой огрызок вместо FictionBook.
    root_name = root.tag.rsplit("}", 1)[-1].lower() if isinstance(root.tag, str) else ""
    if root_name != "fictionbook":
        raise Fb2ParseError(f"это не FictionBook (корневой элемент: {root_name!r})")

    _strip_namespace(root)

    images = _parse_images(root)
    description = root.find("description")
    title_info = _first(description, "title-info")

    title = _text_of(_first(title_info, "book-title")) or source_name or "Без названия"
    lang = _text_of(_first(title_info, "lang")) or "ru"

    date_el = _first(title_info, "date")
    year: str | None = None
    if date_el is not None:
        year = (date_el.get("value") or "")[:4] or _text_of(date_el)[:4]
        if not year.strip().isdigit():
            year = None

    genres = [_text_of(g) for g in _all(title_info, "genre") if _text_of(g)]
    sequence_name, sequence_number = _parse_sequence(title_info)

    bodies = list(root.findall("body"))
    if not bodies:
        raise Fb2ParseError("в файле нет ни одного <body>")

    doc = Fb2Document(
        source_name=source_name,
        book_title=title,
        authors=_parse_authors(title_info),
        annotation=_parse_annotation(title_info),
        lang=lang[:2] if lang else "ru",
        year=year,
        genres=genres,
        sequence_name=sequence_name,
        sequence_number=sequence_number,
        cover=_parse_cover(root, images),
        bodies=bodies,
        images=images,
    )

    # Метаданные документа (doc-info) иногда содержат автора-никнейм, если
    # title-info пустой — это лучше, чем ничего.
    if not doc.authors:
        doc_info = _first(description, "document-info")
        for author_el in _all(doc_info, "author"):
            nickname = _text_of(_first(author_el, "nickname"))
            if nickname:
                doc.authors.append(Fb2Author(nickname=nickname))

    log.debug(
        "разобран fb2 %r: %r, авторов %d, тел %d, картинок %d",
        source_name,
        title,
        len(doc.authors),
        len(bodies),
        len(images),
    )
    return doc


def author_line(authors: Iterable[Fb2Author]) -> str:
    """Строка авторов для метаданных epub: «Имя Фамилия, Имя Фамилия»."""
    names = [a.display() for a in authors if a.display()]
    return ", ".join(names)


def body_elements(doc: Fb2Document) -> list[etree._Element]:
    """Тела основного текста (все, кроме ``name="notes"``)."""
    result = []
    for body in doc.bodies:
        if (body.get("name") or "").lower() in ("notes", "comments"):
            continue
        result.append(body)
    return result or list(doc.bodies)
