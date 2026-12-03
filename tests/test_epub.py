"""Тесты сборки epub (на фикстуре sample_volume1.fb2)."""

import io
import zipfile
from pathlib import Path

from bot.convert.epub import build_epub, build_merged_epub
from bot.convert.fb2 import parse_fb2

FIXTURE = Path(__file__).parent / "fixtures" / "sample_volume1.fb2"


def _doc():
    return parse_fb2(FIXTURE.read_bytes(), FIXTURE.name)


def _names(data: bytes) -> list[str]:
    return zipfile.ZipFile(io.BytesIO(data)).namelist()


def test_build_epub_valid_zip():
    data = build_epub(_doc())
    assert data.startswith(b"PK")
    archive = zipfile.ZipFile(io.BytesIO(data))
    assert archive.read("mimetype") == b"application/epub+zip"
    # mimetype должен быть первым и несжатым.
    first = archive.infolist()[0]
    assert first.filename == "mimetype"
    assert first.compress_type == 0


def test_build_epub_no_duplicate_names():
    data = build_epub(_doc())
    names = _names(data)
    assert len(names) == len(set(names)), "в epub не должно быть дублей файлов"


def test_build_merged_no_duplicate_names():
    doc = _doc()
    data = build_merged_epub([doc, doc], title="Объединённая", authors=["А. Б."])
    names = _names(data)
    assert len(names) == len(set(names)), "в объединённом epub не должно быть дублей файлов"


def test_build_merged_multiple_parts():
    doc = _doc()
    data = build_merged_epub([doc, doc], title="Объединённая", authors=["А. Б."])
    names = _names(data)
    # Две части → два файла вида v01_title.xhtml и v02_title.xhtml.
    part_titles = [n for n in names if "title.xhtml" in n and "titlepage" not in n]
    assert len(part_titles) == 2


def test_build_epub_contains_titlepage():
    data = build_epub(_doc())
    names = _names(data)
    assert "EPUB/titlepage.xhtml" in names
