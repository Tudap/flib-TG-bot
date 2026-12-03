"""Сборка epub из разобранных fb2-документов.

Два режима:

* :func:`build_epub` — одна книга → один epub.
* :func:`build_merged_epub` — несколько документов → один epub, где каждый
  документ становится отдельной «частью» (томом). Именно это нужно для
  «объединить тома одной книги» и «объединить всю серию».

Результат — байты epub 3: ``mimetype`` (несжатый, первым в архиве),
``META-INF/container.xml``, nav-документ, ``toc.ncx`` для старых читалок,
обложка, встроенные картинки и таблица стилей.

Соответствие fb2 → XHTML
========================

fb2 и html похожи, но не совпадают: ``<section>`` — это не ``<div>``,
``<title>`` — не ``<h1>``, ``<emphasis>`` — не ``<em>``. Здесь описан явный
маппинг; всё неизвестное рекурсивно разворачивается, поэтому текст никогда не
теряется и сырые fb2-теги в epub не попадают.
"""

from __future__ import annotations

import hashlib
import html
import io
import logging
import re
from typing import Iterable, Iterator

from ebooklib import epub
from lxml import etree

from bot.convert.fb2 import Fb2Document, Fb2Image, body_elements, resolve_image

__all__ = ["build_epub", "build_merged_epub", "EpubBuildError"]

log = logging.getLogger(__name__)

# Базовая типографика: serif, красная строка, центрированные заголовки.
_STYLESHEET = """\
@namespace epub "http://www.idpf.org/2007/ops";

body {
    font-family: "PT Serif", "Literata", Georgia, serif;
    line-height: 1.5;
    margin: 0 1em;
    text-align: justify;
    hyphens: auto;
}

h1, h2, h3, h4, h5, h6 {
    font-family: inherit;
    text-align: center;
    font-weight: bold;
    line-height: 1.25;
    margin: 1.6em 0 0.8em;
    page-break-after: avoid;
}

h1 { font-size: 1.6em; }
h2 { font-size: 1.35em; }
h3 { font-size: 1.18em; }
h4, h5, h6 { font-size: 1.05em; }

p {
    margin: 0;
    text-indent: 1.25em;
    orphans: 2;
    widows: 2;
}

p.empty { text-indent: 0; height: 1em; }
p.subtitle { text-indent: 0; text-align: center; font-style: italic; margin: 1em 0; }
p.text-author { text-indent: 0; text-align: right; font-style: italic; }
p.date { text-indent: 0; text-align: right; font-size: 0.9em; }

div.section { margin: 0; }

div.epigraph {
    margin: 1.2em 0 1.2em 35%;
    font-style: italic;
    text-align: right;
}

div.epigraph p { text-indent: 0; text-align: right; }

div.poem { margin: 1.2em 0; }
div.stanza { margin: 0.8em 0; }
div.v p { text-indent: 0; text-align: left; padding-left: 1.5em; }

div.cite {
    margin: 1.2em 2em;
    font-style: italic;
}

blockquote { margin: 1.2em 2em; font-style: italic; }

div.annotation {
    margin: 1.5em 1em;
    padding: 1em;
    border: 1px solid #ccc;
    font-size: 0.95em;
    page-break-after: always;
}

div.annotation p { text-indent: 0; }

table { border-collapse: collapse; margin: 1em auto; }
td, th { border: 1px solid #888; padding: 0.25em 0.5em; text-align: left; }

img { max-width: 100%; height: auto; }

div.titlepage { text-align: center; page-break-after: always; }
div.titlepage p { text-indent: 0; text-align: center; }
div.titlepage .book-title { font-size: 1.8em; font-weight: bold; margin: 1.2em 0; }
div.titlepage .book-authors { font-size: 1.2em; margin: 0.8em 0; }
div.titlepage .book-series { font-style: italic; margin: 0.6em 0; }
div.titlepage .book-year { margin-top: 1.5em; color: #444; }

div.cover { text-align: center; margin: 0; padding: 0; page-break-after: always; }
div.cover img { max-width: 100%; max-height: 100%; }

nav[epub|type~="toc"] ol { list-style-type: none; }
"""

# Внутри этих тегов пробелы значимы — не схлопываем их.
_PRESERVE_SPACE = {"v", "code", "pre"}

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


class EpubBuildError(Exception):
    """Не удалось собрать epub."""


# --------------------------------------------------------------------------- #
# XHTML-рендер fb2-дерева
# --------------------------------------------------------------------------- #


class _XhtmlRenderer:
    """Превращает fb2-элементы в XHTML-фрагменты.

    Рендерер хранит карту картинок (id → имя файла в epub), потому что
    ``<image href="#cover.jpg"/>`` должен превратиться в ``<img src="img_cover.jpg"/>``.
    """

    def __init__(self, image_names: dict[str, str]) -> None:
        self.image_names = image_names
        self._anchor_counter = 0

    # -- публичные точки входа ----------------------------------------------

    def render_children(self, elem: etree._Element, *, depth: int = 1) -> str:
        """Рендерит всех детей элемента."""
        parts = [self.render_child(child, depth=depth) for child in elem]
        return "\n".join(p for p in parts if p)

    def render_section(self, section: etree._Element, *, depth: int = 1) -> str:
        """Рендерит ``<section>`` вместе с вложенными секциями."""
        parts: list[str] = []
        for child in section:
            name = self._local(child)
            if name == "section":
                parts.append(self.render_section(child, depth=depth + 1))
            else:
                parts.append(self.render_child(child, depth=depth))
        return "\n".join(p for p in parts if p)

    def new_anchor(self) -> str:
        self._anchor_counter += 1
        return f"sec-{self._anchor_counter}"

    # -- отдельные элементы -------------------------------------------------

    def render_child(self, elem: etree._Element, *, depth: int = 1) -> str:
        """Рендерит один узел: элемент или текст."""
        if not isinstance(elem.tag, str):
            # Комментарии и processing instructions пропускаем.
            return ""
        name = self._local(elem)

        handler = getattr(self, f"_tag_{name}", None)
        if handler is not None:
            return handler(elem, depth)

        # Неизвестный тег: разворачиваем содержимое, не теряя текст.
        inner = self.render_children(elem, depth=depth)
        return inner

    @staticmethod
    def _local(elem: etree._Element) -> str:
        tag = elem.tag
        if not isinstance(tag, str):
            return ""
        return tag.rsplit("}", 1)[-1]

    # -- текстовые элементы -------------------------------------------------

    def _tag_p(self, elem: etree._Element, depth: int) -> str:
        return f"<p>{self._inline(elem)}</p>"

    def _tag_v(self, elem: etree._Element, depth: int) -> str:
        return f"<p>{self._inline(elem)}</p>"

    def _tag_subtitle(self, elem: etree._Element, depth: int) -> str:
        return f'<p class="subtitle">{self._inline(elem)}</p>'

    def _tag_empty_line(self, elem: etree._Element, depth: int) -> str:
        return '<p class="empty">&#160;</p>'

    def _tag_text_author(self, elem: etree._Element, depth: int) -> str:
        return f'<p class="text-author">{self._inline(elem)}</p>'

    def _tag_date(self, elem: etree._Element, depth: int) -> str:
        return f'<p class="date">{self._inline(elem)}</p>'

    def _tag_title(self, elem: etree._Element, depth: int) -> str:
        """``<title>`` внутри секции — заголовок соответствующего уровня."""
        level = min(max(depth, 1), 6)
        inner = self.render_children(elem, depth=depth)
        return f"<h{level}>{inner}</h{level}>"

    def _tag_section(self, elem: etree._Element, depth: int) -> str:
        anchor = self.new_anchor()
        inner = self.render_section(elem, depth=depth + 1)
        return f'<div class="section" id="{anchor}">{inner}</div>'

    def _tag_epigraph(self, elem: etree._Element, depth: int) -> str:
        inner = self.render_children(elem, depth=depth)
        return f'<div class="epigraph">{inner}</div>'

    def _tag_poem(self, elem: etree._Element, depth: int) -> str:
        inner = self.render_children(elem, depth=depth)
        return f'<div class="poem">{inner}</div>'

    def _tag_stanza(self, elem: etree._Element, depth: int) -> str:
        inner = self.render_children(elem, depth=depth)
        return f'<div class="stanza">{inner}</div>'

    def _tag_cite(self, elem: etree._Element, depth: int) -> str:
        inner = self.render_children(elem, depth=depth)
        return f'<div class="cite">{inner}</div>'

    def _tag_annotation(self, elem: etree._Element, depth: int) -> str:
        inner = self.render_children(elem, depth=depth)
        return f'<div class="annotation">{inner}</div>'

    def _tag_table(self, elem: etree._Element, depth: int) -> str:
        rows = []
        for tr in elem.findall("tr"):
            cells = []
            for cell in tr:
                cell_name = self._local(cell)
                if cell_name not in ("td", "th"):
                    continue
                tag = cell_name
                attrs = ""
                if cell.get("colspan"):
                    attrs += f' colspan="{int(cell.get("colspan") or 1)}"'
                if cell.get("rowspan"):
                    attrs += f' rowspan="{int(cell.get("rowspan") or 1)}"'
                if cell.get("align"):
                    attrs += f' align="{html.escape(cell.get("align") or "")}"'
                cells.append(f"<{tag}{attrs}>{self._inline(cell)}</{tag}>")
            if cells:
                rows.append(f"<tr>{''.join(cells)}</tr>")
        return f"<table>{''.join(rows)}</table>"

    def _tag_tr(self, elem: etree._Element, depth: int) -> str:
        cells = "".join(self.render_child(c, depth=depth) for c in elem)
        return f"<tr>{cells}</tr>"

    def _tag_td(self, elem: etree._Element, depth: int) -> str:
        return f"<td>{self._inline(elem)}</td>"

    def _tag_th(self, elem: etree._Element, depth: int) -> str:
        return f"<th>{self._inline(elem)}</th>"

    def _tag_image(self, elem: etree._Element, depth: int) -> str:
        """``<image href="#id"/>`` — и блочные, и строчные картинки."""
        href = elem.get("href") or elem.get("l:href") or ""
        src = self.image_names.get(href.lstrip("#")) or self.image_names.get(href.lstrip("#").lower())
        if not src:
            return ""
        alt = html.escape(elem.get("alt") or "", quote=True)
        return f'<div class="image"><img src="{src}" alt="{alt}"/></div>'

    def _tag_a(self, elem: etree._Element, depth: int) -> str:
        """Ссылки внутри fb2 оставляем как текст: внешние URL в epub спорны."""
        return self._inline(elem)

    def _tag_binary(self, elem: etree._Element, depth: int) -> str:
        return ""

    def _tag_body(self, elem: etree._Element, depth: int) -> str:
        return self.render_children(elem, depth=depth)

    # -- строчная разметка --------------------------------------------------

    def _inline(self, elem: etree._Element) -> str:
        """Рендерит содержимое элемента как строчный XHTML (без обёртки)."""
        parts: list[str] = []
        if elem.text:
            parts.append(self._escape(elem.text))
        for child in elem:
            parts.append(self._inline_element(child))
            if child.tail:
                parts.append(self._escape(child.tail))
        return "".join(parts)

    def _inline_element(self, elem: etree._Element) -> str:
        """Строчный элемент: emphasis/strong/…"""
        if not isinstance(elem.tag, str):
            return ""
        name = self._local(elem)

        simple = {
            "emphasis": "em",
            "strong": "strong",
            "strikethrough": "s",
            "sub": "sub",
            "sup": "sup",
            "code": "code",
        }
        if name in simple:
            tag = simple[name]
            return f"<{tag}>{self._inline(elem)}</{tag}>"

        if name == "image":
            href = elem.get("href") or elem.get("l:href") or ""
            src = self.image_names.get(href.lstrip("#")) or self.image_names.get(href.lstrip("#").lower())
            if not src:
                return ""
            return f'<img src="{src}" alt=""/>'

        if name == "a":
            return self._inline(elem)

        if name == "style":
            return self._inline(elem)

        # Блочный элемент внутри строчного контекста (например, poem в p) —
        # разворачиваем, чтобы не получить невалидный XHTML.
        return self._inline(elem)

    @staticmethod
    def _escape(text: str) -> str:
        """Экранирует текст и вычищает управляющие символы."""
        if not text:
            return ""
        if _CONTROL_RE.search(text):
            text = _CONTROL_RE.sub("", text)
        return html.escape(text, quote=False)


# --------------------------------------------------------------------------- #
# Вспомогательные структуры
# --------------------------------------------------------------------------- #


class _ImageRegistry:
    """Выдаёт уникальные имена файлов для картинок внутри epub."""

    def __init__(self) -> None:
        self._by_hash: dict[str, str] = {}
        self._used: set[str] = set()
        self.items: list[tuple[str, Fb2Image]] = []

    def register(self, image: Fb2Image, *, prefix: str = "") -> str:
        """Регистрирует картинку и возвращает имя файла в epub."""
        digest = hashlib.sha1(image.data).hexdigest()
        if digest in self._by_hash:
            return self._by_hash[digest]

        stem = re.sub(r"[^A-Za-z0-9._-]+", "_", image.id.rsplit("/", 1)[-1]) or "image"
        stem = stem.lstrip(".")
        extension = _extension_for(image.content_type, stem)
        if not stem.lower().endswith(extension):
            stem = f"{stem}{extension}"
        if prefix:
            stem = f"{prefix}_{stem}"

        candidate = stem
        counter = 1
        while candidate.lower() in self._used:
            counter += 1
            candidate = f"{stem.rsplit('.', 1)[0]}_{counter}.{stem.rsplit('.', 1)[1]}"

        self._used.add(candidate.lower())
        self._by_hash[digest] = candidate
        self.items.append((candidate, image))
        return candidate


def _extension_for(content_type: str, stem: str) -> str:
    """Расширение по mime-типу (или по исходному имени)."""
    mapping = {
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "image/gif": ".gif",
        "image/svg+xml": ".svg",
        "image/webp": ".webp",
        "image/bmp": ".bmp",
    }
    if content_type in mapping:
        return mapping[content_type]
    lower = stem.lower()
    for extension in (".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp", ".bmp"):
        if lower.endswith(extension):
            return ".jpg" if extension == ".jpeg" else extension
    return ".jpg"


def _xhtml_document(title: str, body: str, *, lang: str = "ru") -> str:
    """Оборачивает фрагмент в валидный XHTML-документ."""
    safe_title = html.escape(title or "Книга", quote=False)
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        "<!DOCTYPE html>\n"
        f'<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="{lang}" lang="{lang}">\n'
        "<head>\n"
        '  <meta charset="utf-8"/>\n'
        f"  <title>{safe_title}</title>\n"
        '  <link rel="stylesheet" type="text/css" href="style.css"/>\n'
        "</head>\n"
        f"<body>\n{body}\n</body>\n"
        "</html>\n"
    )


def _chapter_items(
    doc: Fb2Document,
    renderer: _XhtmlRenderer,
    *,
    file_prefix: str,
    lang: str,
) -> tuple[list[tuple[str, str, str]], list[tuple[str, list]]]:
    """Готовит главы документа.

    Возвращает ``(chapters, toc_entries)``, где ``chapters`` — список
    ``(file_name, title, xhtml)``, а ``toc_entries`` — ``(title, [(child_title, href)])``
    для построения оглавления.
    """
    chapters: list[tuple[str, str, str]] = []
    toc: list[tuple[str, list]] = []
    counter = 0

    for body in body_elements(doc):
        # Дети body: <title>, <epigraph>, <section>, иногда «голые» <p>.
        loose: list[str] = []
        for child in body:
            name = renderer._local(child)

            if name == "section":
                counter += 1
                anchor_start = renderer._anchor_counter
                inner = renderer.render_section(child, depth=1)
                file_name = f"{file_prefix}part{counter:03d}.xhtml"

                # Заголовок секции для TOC — первый <title> внутри.
                section_title = _section_title(child) or f"Глава {counter}"
                chapters.append((file_name, section_title, _xhtml_document(section_title, inner, lang=lang)))

                # Вложенные секции с заголовками — второй уровень оглавления.
                children: list[tuple[str, str]] = []
                for offset, nested_title in enumerate(_nested_titles(child)):
                    anchor = f"sec-{anchor_start + offset + 2}"
                    children.append((nested_title, f"{file_name}#{anchor}"))
                toc.append((section_title, children))
                continue

            if name == "title":
                # Заголовок всего body: он же титул первой главы.
                loose.append(f'<div class="body-title">{renderer.render_child(child, depth=1)}</div>')
                continue

            loose.append(renderer.render_child(child, depth=1))

        if loose:
            counter += 1
            title = doc.book_title if counter == 1 else f"Часть {counter}"
            file_name = f"{file_prefix}part{counter:03d}.xhtml"
            chapters.append(
                (file_name, title, _xhtml_document(title, "\n".join(loose), lang=lang))
            )
            toc.append((title, []))

    if not chapters:
        # Пустой документ: одна глава с аннотацией, чтобы epub был валидным.
        chapters.append(
            (
                f"{file_prefix}part001.xhtml",
                doc.book_title,
                _xhtml_document(doc.book_title, "<p>Текст книги недоступен.</p>", lang=lang),
            )
        )
        toc.append((doc.book_title, []))

    return chapters, toc


def _section_title(section: etree._Element) -> str:
    """Текст первого ``<title>`` секции."""
    title_el = section.find("title")
    if title_el is None:
        return ""
    return " ".join("".join(title_el.itertext()).split())


def _nested_titles(section: etree._Element) -> Iterator[str]:
    """Заголовки вложенных секций в порядке появления (для TOC 2-го уровня)."""
    for child in section:
        if not isinstance(child.tag, str):
            continue
        name = child.tag.rsplit("}", 1)[-1]
        if name == "section":
            title = _section_title(child)
            if title:
                yield title
            yield from _nested_titles(child)


def _title_page(
    *,
    title: str,
    authors: Iterable[str],
    series: str | None,
    annotation: str,
    year: str | None,
    cover_name: str | None,
    lang: str,
) -> str:
    """XHTML титульной страницы."""
    parts: list[str] = ['<div class="titlepage">']
    if cover_name:
        parts.append(f'<div class="cover"><img src="{cover_name}" alt="Обложка"/></div>')
    parts.append(f'<p class="book-title">{html.escape(title, quote=False)}</p>')

    names = [a for a in authors if a]
    if names:
        parts.append(f'<p class="book-authors">{html.escape(", ".join(names), quote=False)}</p>')
    if series:
        parts.append(f'<p class="book-series">{html.escape(series, quote=False)}</p>')
    if annotation:
        parts.append('<div class="annotation">')
        for paragraph in annotation.split("\n\n"):
            paragraph = paragraph.strip()
            if paragraph:
                parts.append(f"<p>{html.escape(paragraph, quote=False)}</p>")
        parts.append("</div>")
    if year:
        parts.append(f'<p class="book-year">{html.escape(year, quote=False)}</p>')
    parts.append("</div>")
    return _xhtml_document(title, "\n".join(parts), lang=lang)


def _make_book(identifier_seed: str, title: str, lang: str) -> epub.EpubBook:
    """Создаёт EpubBook с обязательными метаданными."""
    book = epub.EpubBook()
    digest = hashlib.sha1(identifier_seed.encode("utf-8")).hexdigest()[:16]
    book.set_identifier(f"urn:uuid:flibusta-{digest}")
    book.set_title(title)
    book.set_language(lang or "ru")
    book.add_metadata("DC", "publisher", "Флибуста")
    return book


def _attach_stylesheet(book: epub.EpubBook) -> epub.EpubItem:
    style = epub.EpubItem(
        uid="style",
        file_name="style.css",
        media_type="text/css",
        content=_STYLESHEET,
    )
    book.add_item(style)
    return style


def _attach_images(
    book: epub.EpubBook,
    registry: _ImageRegistry,
    *,
    prefix: str = "",
) -> None:
    """Добавляет зарегистрированные картинки в книгу.

    Один и тот же файл не добавляется дважды: обложка попадает в манифест
    через :meth:`ebooklib.epub.EpubBook.set_cover`, и если она же лежит в
    ``doc.images``, повторное добавление дало бы дубль в zip-архиве
    (валидаторы epub такое считают ошибкой).
    """
    existing = {item.file_name.lower() for item in book.get_items() if item.file_name}
    for file_name, image in registry.items:
        key = file_name.lower()
        if key in existing:
            log.debug("картинка %r уже в книге, пропускаю", file_name)
            continue
        existing.add(key)
        item = epub.EpubItem(
            uid=f"{prefix}{file_name}",
            file_name=file_name,
            media_type=image.content_type,
            content=image.data,
        )
        book.add_item(item)


def _write(book: epub.EpubBook) -> bytes:
    """Сериализует epub в байты.

    В ebooklib 0.21 у ``EpubBook`` нет метода ``write`` — используется
    модульная функция :func:`ebooklib.epub.write_epub`, которая пишет в путь
    или в файловый объект.
    """
    buffer = io.BytesIO()
    try:
        # write_epub ожидает путь или file-like; BytesIO подходит.
        epub.write_epub(buffer, book)
    except Exception as exc:  # ebooklib кидает разнородные исключения
        raise EpubBuildError(f"не удалось записать epub: {exc}") from exc
    data = buffer.getvalue()
    if not data.startswith(b"PK"):
        raise EpubBuildError("epub получился невалидным (нет zip-сигнатуры)")
    return data


# --------------------------------------------------------------------------- #
# Публичное API
# --------------------------------------------------------------------------- #


def build_epub(
    doc: Fb2Document,
    *,
    title: str | None = None,
    authors: list[str] | None = None,
) -> bytes:
    """Собирает epub из одной книги.

    :param doc: разобранный fb2.
    :param title: переопределить название (например, «Осколки клана» без тома).
    :param authors: переопределить список авторов.
    """
    book_title = title or doc.book_title or "Без названия"
    author_names = authors if authors is not None else [a.display() for a in doc.authors if a.display()]

    registry = _ImageRegistry()
    image_names: dict[str, str] = {}
    for image_id, image in doc.images.items():
        file_name = registry.register(image)
        image_names[image_id] = file_name
        image_names[image_id.lower()] = file_name

    renderer = _XhtmlRenderer(image_names)
    chapters, toc = _chapter_items(doc, renderer, file_prefix="", lang=doc.lang)

    book = _make_book(f"{book_title}|{'|'.join(author_names)}", book_title, doc.lang)
    for name in author_names:
        book.add_author(name)
    _attach_stylesheet(book)

    # Обложка: set_cover создаёт отдельную страницу с картинкой.
    cover_name: str | None = None
    if doc.cover is not None:
        cover_name = registry.register(doc.cover, prefix="cover")
        book.set_cover(cover_name, doc.cover.data, create_page=False)

    title_xhtml = _title_page(
        title=book_title,
        authors=author_names,
        series=f"{doc.sequence_name} #{doc.sequence_number}" if doc.sequence_name else None,
        annotation=doc.annotation,
        year=doc.year,
        cover_name=cover_name,
        lang=doc.lang,
    )
    title_item = epub.EpubHtml(
        title=book_title,
        file_name="titlepage.xhtml",
        lang=doc.lang,
    )
    title_item.content = title_xhtml
    book.add_item(title_item)

    items: list[epub.EpubItem] = [title_item]
    for file_name, chapter_title, xhtml in chapters:
        item = epub.EpubHtml(title=chapter_title, file_name=file_name, lang=doc.lang)
        item.content = xhtml
        book.add_item(item)
        items.append(item)

    _attach_images(book, registry)

    nav = epub.EpubNav()
    ncx = epub.EpubNcx()
    book.add_item(nav)
    book.add_item(ncx)

    # Оглавление: (Section, children) — ebooklib сам развернёт вложенность.
    book.toc = tuple(_toc_nodes(toc, items))
    book.spine = ["nav", *items]
    book.add_metadata("DC", "description", doc.annotation[:1000] if doc.annotation else "")

    data = _write(book)
    log.debug("собран epub %r: %d байт, глав %d", book_title, len(data), len(chapters))
    return data


def build_merged_epub(
    docs: list[Fb2Document],
    *,
    title: str,
    authors: list[str] | None = None,
    series: str | None = None,
) -> bytes:
    """Собирает один epub из нескольких документов (томов или книг серии).

    Каждый документ — отдельная «часть»: свой титул, свои главы. Имена файлов
    и id картинок префиксуются номером части, поэтому коллизий между томами
    нет, даже если у них одинаковые ``cover.jpg``.
    """
    if not docs:
        raise ValueError("нечего объединять: список документов пуст")

    book_title = title or docs[0].book_title
    author_names = authors if authors is not None else _collect_authors(docs)

    book = _make_book(f"{book_title}|{'|'.join(author_names)}|{len(docs)}", book_title, docs[0].lang)
    for name in author_names:
        book.add_author(name)
    if series:
        book.add_metadata("DC", "series", series)
    _attach_stylesheet(book)

    # Обложка — из первой части.
    first_cover = next((d.cover for d in docs if d.cover is not None), None)

    items: list[epub.EpubItem] = []
    toc_nodes: list = []
    used_files: set[str] = set()

    for index, doc in enumerate(docs, start=1):
        prefix = f"v{index:02d}_"
        registry = _ImageRegistry()
        image_names: dict[str, str] = {}
        for image_id, image in doc.images.items():
            file_name = registry.register(image, prefix=prefix)
            image_names[image_id] = file_name
            image_names[image_id.lower()] = file_name

        renderer = _XhtmlRenderer(image_names)
        chapters, toc = _chapter_items(doc, renderer, file_prefix=prefix, lang=doc.lang)

        part_label = doc.book_title or f"Том {index}"
        part_title_item = epub.EpubHtml(
            title=part_label,
            file_name=f"{prefix}title.xhtml",
            lang=doc.lang,
        )
        part_title_item.content = _title_page(
            title=part_label,
            authors=[a.display() for a in doc.authors if a.display()],
            series=f"{doc.sequence_name} #{doc.sequence_number}" if doc.sequence_name else None,
            annotation=doc.annotation,
            year=doc.year,
            cover_name=None,
            lang=doc.lang,
        )
        book.add_item(part_title_item)
        items.append(part_title_item)

        children: list = []
        for file_name, chapter_title, xhtml in chapters:
            # Гарантия уникальности имён даже при совпадении префиксов.
            unique = file_name
            suffix = 1
            while unique in used_files:
                suffix += 1
                unique = file_name.replace(".xhtml", f"_{suffix}.xhtml")
            used_files.add(unique)

            # Заголовок главы префиксуется меткой тома: в читалке TOC
            # становится однозначным («Том 1 — Пролог»).
            display_title = f"{part_label} — {chapter_title}" if len(docs) > 1 else chapter_title
            item = epub.EpubHtml(title=display_title, file_name=unique, lang=doc.lang)
            item.content = xhtml
            book.add_item(item)
            items.append(item)
            children.append(item)

        toc_nodes.append((epub.Section(part_label, href=part_title_item.file_name), tuple(children)))
        _attach_images(book, registry, prefix=prefix)

    # Титульная страница всей сборки + страница «Содержание».
    if first_cover is not None:
        cover_registry = _ImageRegistry()
        # Отдельный реестр: у томов картинки уже с префиксами v01_, v02_, …
        # поэтому имя обложки сборки не пересечётся с ними.
        cover_name = cover_registry.register(first_cover)
        book.set_cover(cover_name, first_cover.data, create_page=False)

    contents_html = ['<div class="titlepage">', f'<p class="book-title">{html.escape(book_title, quote=False)}</p>']
    if author_names:
        contents_html.append(f'<p class="book-authors">{html.escape(", ".join(author_names), quote=False)}</p>')
    if series:
        contents_html.append(f'<p class="book-series">{html.escape(series, quote=False)}</p>')
    contents_html.append("</div>")
    contents_html.append('<div class="contents"><h1>Содержание</h1><ul>')
    for doc, (_, children) in zip(docs, toc_nodes):
        label = html.escape(doc.book_title, quote=False)
        first_child = children[0].file_name if children else ""
        if first_child:
            contents_html.append(f'<li><a href="{first_child}">{label}</a></li>')
        else:
            contents_html.append(f"<li>{label}</li>")
    contents_html.append("</ul></div>")

    front = epub.EpubHtml(title="Титул", file_name="titlepage.xhtml", lang=docs[0].lang)
    front.content = _xhtml_document(book_title, "\n".join(contents_html), lang=docs[0].lang)
    book.add_item(front)

    nav = epub.EpubNav()
    ncx = epub.EpubNcx()
    book.add_item(nav)
    book.add_item(ncx)

    book.toc = tuple(toc_nodes)
    book.spine = ["nav", front, *items]

    data = _write(book)
    log.debug(
        "собран объединённый epub %r: %d частей, %d байт",
        book_title,
        len(docs),
        len(data),
    )
    return data


def _collect_authors(docs: list[Fb2Document]) -> list[str]:
    """Уникальные авторы всех документов в порядке появления."""
    seen: set[str] = set()
    result: list[str] = []
    for doc in docs:
        for author in doc.authors:
            name = author.display()
            if name and name not in seen:
                seen.add(name)
                result.append(name)
    return result


def _toc_nodes(toc: list[tuple[str, list]], items: list[epub.EpubItem]) -> Iterator:
    """Строит узлы оглавления ebooklib из ``(title, children)``.

    Дочерние ссылки содержат ``#anchor`` — ebooklib принимает их как ссылки
    внутри файла.
    """
    by_file = {item.file_name: item for item in items if isinstance(item, epub.EpubHtml)}
    index = 0
    for title, children in toc:
        # Порядок items совпадает с порядком chapters, поэтому просто берём
        # следующий html-элемент, соответствующий этой главе.
        while index < len(items):
            candidate = items[index]
            index += 1
            if isinstance(candidate, epub.EpubHtml):
                if children:
                    yield (
                        epub.Section(title, href=candidate.file_name),
                        tuple(epub.Link(href, child_title, f"sub{index}_{i}")
                              for i, (child_title, href) in enumerate(children)),
                    )
                else:
                    yield epub.Link(candidate.file_name, title, f"chap{index}")
                break
