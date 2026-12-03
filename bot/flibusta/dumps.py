"""Потоковый разбор дампов Флибусты (``mysqldump``).

Флибуста публикует базу не через API, а как набор gzip-дампов
(``https://flibusta.is/sql/``). Формат — обычный вывод ``mysqldump``:

.. code-block:: sql

    CREATE TABLE `libbook` (
      `BookId` int(10) unsigned NOT NULL AUTO_INCREMENT,
      `Title` varchar(254) ...,
      ...
    ) ENGINE=MyISAM;

    INSERT INTO `libbook` VALUES (1,7162,'2007-06-20 12:24:00','Аида',...),(2,...);

Ключевая сложность: ``libbook.sql.gz`` распаковывается примерно в 900 МБ, и
**вся таблица лежит в одной строке** — один гигантский ``INSERT``. Поэтому
разбор обязан быть потоковым: читаем gzip кусками и ведём конечный автомат по
символам, а не читаем файл построчно и не грузим его в память целиком.

Модуль ничего не знает про SQLite и про сеть — он только превращает байты
дампа в строки таблиц.
"""

from __future__ import annotations

import gzip
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Iterator, Sequence

__all__ = [
    "DumpError",
    "TableSchema",
    "DumpParser",
    "open_dump",
    "iter_dump_rows",
    "dump_files",
    "to_int",
    "to_str",
    "clean_dump_text",
    "decode_md5",
]

log = logging.getLogger(__name__)

_INSERT_MARK = "INSERT INTO `"
_CREATE_MARK = "CREATE TABLE `"

# Размер порции чтения из gzip: компромисс между числом итераций и объёмом
# «хвоста», который переносится в следующий проход.
_CHUNK = 1 << 20

# Обратные MySQL-escape-последовательности внутри строковых литералов.
_ESCAPES = {
    "0": "\0",
    "b": "\b",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "Z": "\x1a",
    "\\": "\\",
    "'": "'",
    '"': '"',
}

_COLUMN_RE = re.compile(r"^\s*`([^`]+)`\s+")


class DumpError(Exception):
    """Дамп не удалось разобрать."""


@dataclass(slots=True)
class TableSchema:
    """Схема одной таблицы из ``CREATE TABLE``."""

    name: str
    columns: list[str] = field(default_factory=list)

    def index(self, column: str) -> int:
        try:
            return self.columns.index(column)
        except ValueError as exc:
            raise DumpError(f"в таблице {self.name} нет колонки {column}") from exc


@dataclass(slots=True)
class DumpRow:
    """Одна строка таблицы: имя таблицы + значения в порядке колонок."""

    table: str
    values: tuple[object, ...]

    def get(self, schema: TableSchema, column: str) -> object:
        idx = schema.index(column)
        return self.values[idx] if idx < len(self.values) else None


def open_dump(path: str | Path) -> IO[str]:
    """Открывает дамп как текстовый поток, распаковывая gzip по магическим байтам.

    Расширение не анализируем: ``lib.libbook.sql.gz`` и переименованный файл
    должны открываться одинаково.
    """
    path = Path(path)
    raw = path.open("rb")
    magic = raw.read(2)
    raw.seek(0)
    if magic == b"\x1f\x8b":
        # newline="" — не трогаем \r, иначе поедет разбор строковых литералов.
        return gzip.open(raw, mode="rt", encoding="utf-8", errors="replace", newline="")
    return open(raw.fileno(), mode="rt", encoding="utf-8", errors="replace", newline="", closefd=False)


class DumpParser:
    """Потоковый парсер ``mysqldump``.

    Использование::

        parser = DumpParser()
        for row in parser.parse(open_dump("lib.libbook.sql.gz")):
            ...

    После разбора ``parser.schemas`` содержит схемы всех встреченных таблиц.

    Устройство: буфер ``_buffer`` и курсор ``_pos``. Всё, что можно разобрать
    без продолжения данных, разбирается сразу; недописанный ``INSERT``
    сохраняется в буфере, а имя таблицы запоминается в ``_resume_table``,
    чтобы на следующей итерации не искать заголовок ``INSERT`` заново.
    """

    def __init__(self) -> None:
        self.schemas: dict[str, TableSchema] = {}
        self._buffer = ""
        self._pos = 0
        self._resume_table: str | None = None

    # -- публичный интерфейс -------------------------------------------------

    def parse(self, stream: IO[str]) -> Iterator[DumpRow]:
        """Итерируется по строкам всех ``INSERT`` в потоке.

        Обрезанный дамп (недокачанный gzip) не считается фатальной ошибкой:
        логируем предупреждение и отдаём всё, что успели разобрать. Так
        ежедневное обновление индекса не падает целиком из-за одного битого
        файла.
        """
        self._buffer = ""
        self._pos = 0
        self._resume_table = None
        while True:
            try:
                chunk = stream.read(_CHUNK)
            except (EOFError, OSError, gzip.BadGzipFile) as exc:
                log.warning("дамп оборван (%s) — импортирую прочитанную часть", exc)
                chunk = ""
            if not chunk:
                yield from self._drain(final=True)
                return
            # Дописываем новый кусок к неразобранному хвосту.
            self._buffer = self._buffer[self._pos :] + chunk
            self._pos = 0
            yield from self._drain(final=False)

    # -- внутренняя механика -------------------------------------------------

    def _drain(self, *, final: bool) -> Iterator[DumpRow]:
        """Обрабатывает всё, что можно обработать в текущем буфере."""
        while True:
            buf = self._buffer
            pos = self._pos

            # Продолжение прерванного INSERT: сразу читаем кортежи значений.
            if self._resume_table is not None:
                table = self._resume_table
                complete = yield from self._parse_values(table, final)
                if not complete:
                    return
                self._resume_table = None
                continue

            insert_at = buf.find(_INSERT_MARK, pos)
            create_at = buf.find(_CREATE_MARK, pos)

            if insert_at < 0 and create_at < 0:
                if final:
                    self._buffer, self._pos = "", 0
                    return
                # Оставляем хвост длиной с маркер: он может быть разрезан.
                keep = max(0, len(buf) - len(_INSERT_MARK))
                self._buffer, self._pos = buf[keep:], 0
                return

            if create_at >= 0 and (insert_at < 0 or create_at < insert_at):
                if not self._parse_create():
                    if final:
                        self._buffer, self._pos = "", 0
                    return
                continue

            # Нашли INSERT: выделяем имя таблицы и переходим к значениям.
            # _INSERT_MARK уже содержит открывающий обратный апостроф,
            # поэтому имя начинается сразу после него и до следующего `.
            name_start = insert_at + len(_INSERT_MARK)
            close = buf.find("`", name_start)
            if close < 0:
                if final:
                    self._buffer, self._pos = "", 0
                    return
                return  # ждём продолжения
            table = buf[name_start:close]

            values_at = buf.find("VALUES", close)
            if values_at < 0:
                if final:
                    self._buffer, self._pos = "", 0
                    return
                return

            self._pos = values_at + len("VALUES")
            self._resume_table = table
            # Тело разбирает _parse_values через ветку _resume_table выше.
            complete = yield from self._parse_values(table, final)
            if not complete:
                return
            self._resume_table = None

    # -- CREATE TABLE --------------------------------------------------------

    def _parse_create(self) -> bool:
        """Разбирает ``CREATE TABLE``. False — в буфере ещё нет целой инструкции."""
        buf, start = self._buffer, self._pos
        end = buf.find(";", start)
        if end < 0:
            return False

        statement = buf[start:end]
        match = re.search(r"CREATE TABLE `([^`]+)`", statement)
        if match:
            name = match.group(1)
            columns: list[str] = []
            for line in statement.splitlines()[1:]:
                if line.strip().startswith(")"):
                    break
                if col := _COLUMN_RE.match(line):
                    columns.append(col.group(1))
            self.schemas[name] = TableSchema(name=name, columns=columns)
            log.debug("схема %s: %d колонок", name, len(columns))
        self._pos = end + 1
        return True

    # -- VALUES --------------------------------------------------------------

    def _parse_values(self, table: str, final: bool) -> Iterator[DumpRow]:
        """Разбирает кортежи ``(..),(..),…;`` начиная с ``self._pos``.

        Генератор: отдаёт готовые строки по мере разбора. Возвращает ``True``,
        если инструкция дочитана до ``;``, и ``False``, если нужен ещё кусок
        данных (курсор при этом остаётся на неразобранном фрагменте).
        """
        buf = self._buffer
        idx = self._pos
        length = len(buf)

        while True:
            while idx < length and buf[idx] in " \r\n\t":
                idx += 1

            if idx >= length:
                self._trim(idx)
                return final

            char = buf[idx]
            if char == ";":
                self._pos = idx + 1
                return True

            # Запятая — разделитель между кортежами (..),(..) — просто пропускаем.
            if char == ",":
                idx += 1
                continue

            if char != "(":
                # Мусор между кортежами — пропускаем до конца инструкции.
                semi = buf.find(";", idx)
                if semi < 0:
                    self._trim(idx)
                    return final
                self._pos = semi + 1
                return True

            parsed = self._parse_tuple(buf, idx)
            if parsed is None:
                # Кортеж разрезан границей буфера: оставляем его целиком.
                self._trim(idx)
                return False

            values, idx = parsed
            yield DumpRow(table=table, values=values)

    def _trim(self, idx: int) -> None:
        """Сохраняет в буфере всё начиная с ``idx``."""
        self._buffer = self._buffer[idx:]
        self._pos = 0

    def _parse_tuple(self, buf: str, idx: int) -> tuple[tuple[object, ...], int] | None:
        """Разбирает ``(v1,v2,…)`` при ``buf[idx] == '('``.

        Возвращает ``(values, next_index)`` либо ``None``, если кортеж
        оборвался на границе буфера.
        """
        assert buf[idx] == "("
        idx += 1
        length = len(buf)
        values: list[object] = []
        current: list[str] = []
        quoted = False
        has_value = False

        while idx < length:
            char = buf[idx]

            if quoted:
                if char == "\\":
                    if idx + 1 >= length:
                        return None  # escape-пара разрезана границей
                    nxt = buf[idx + 1]
                    current.append(_ESCAPES.get(nxt, nxt))
                    idx += 2
                    continue
                if char == "'":
                    # '' внутри строки — литеральный апостроф.
                    if idx + 1 < length and buf[idx + 1] == "'":
                        current.append("'")
                        idx += 2
                        continue
                    quoted = False
                    idx += 1
                    continue
                current.append(char)
                idx += 1
                continue

            if char == "'":
                quoted = True
                has_value = True
                current = []
                idx += 1
                continue
            if char == ",":
                values.append(self._coerce(current, has_value))
                current, has_value = [], False
                idx += 1
                continue
            if char == ")":
                values.append(self._coerce(current, has_value))
                return tuple(values), idx + 1
            if char in " \r\n\t":
                idx += 1
                continue

            current.append(char)
            has_value = True
            idx += 1

        return None

    @staticmethod
    def _coerce(chars: Sequence[str], has_value: bool) -> object:
        """Преобразует накопленный литерал в Python-значение."""
        if not has_value:
            return None
        text = "".join(chars)
        if text.upper() == "NULL":
            return None
        return text


# --------------------------------------------------------------------------- #
# Утилиты
# --------------------------------------------------------------------------- #


def iter_dump_rows(path: str | Path, table: str | None = None) -> Iterator[DumpRow]:
    """Строки одной таблицы (или всех) из файла дампа."""
    parser = DumpParser()
    with open_dump(path) as stream:
        for row in parser.parse(stream):
            if table is None or row.table == table:
                yield row


def dump_files(directory: str | Path) -> dict[str, Path]:
    """Индексирует каталог с дампами: ``{'libbook': Path(...), ...}``."""
    result: dict[str, Path] = {}
    for path in sorted(Path(directory).glob("lib.*.sql*")):
        parts = path.name.split(".")
        if len(parts) >= 3 and parts[0] == "lib":
            result[parts[1]] = path
    return result


def to_int(value: object, default: int = 0) -> int:
    """Терпимое приведение к int (в дампах бывают пустые строки)."""
    if value is None:
        return default
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip() or default)
    except (TypeError, ValueError):
        return default


def to_str(value: object, default: str = "") -> str:
    """Терпимое приведение к str."""
    if value is None:
        return default
    return str(value)


def clean_dump_text(value: object) -> str:
    """Чистит строку из дампа: убирает NUL и схлопывает пробелы."""
    text = to_str(value)
    if "\0" in text:
        text = text.replace("\0", "")
    return " ".join(text.split())


def decode_md5(value: object) -> str:
    """md5 в дампе — 32-символьная hex-строка; приводим к нижнему регистру."""
    return to_str(value).strip().lower()
