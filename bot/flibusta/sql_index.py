"""Сборка локального SQLite-индекса из дампов Флибусты.

``https://flibusta.is/sql/`` — это не query-API, а страница с gzip-дампами
таблиц (``lib.libbook.sql.gz`` и т.д.). Один SQL-запрос «ко всему» возможен
только если сначала импортировать дампы в свою базу. Этот модуль и делает
импорт: скачивает (или берёт уже скачанные) дампы, раскладывает их в SQLite и
строит FTS5-индекс для быстрого поиска.

Запуск (однократно, вне бота)::

    python -m bot.flibusta.sql_index build \
        --db /data/flibusta.db \
        --dumps /data/dumps \
        --download

Дальше бот открывает готовый ``flibusta.db`` только на чтение
(см. :mod:`bot.flibusta.flibusta_api`).

Почему SQLite, а не MySQL:
* один файл, не нужен отдельный сервер;
* FTS5 даёт быстрый полнотекстовый поиск по названиям/авторам/сериям без
  внешних зависимостей;
* индекс можно обновлять раз в сутки атомарной подменой файла.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Iterator, Sequence

import httpx

from bot.flibusta.dumps import (
    DumpParser,
    DumpRow,
    clean_dump_text,
    decode_md5,
    dump_files,
    open_dump,
    to_int,
    to_str,
)
from bot.utils.text import normalize

__all__ = [
    "SCHEMA_VERSION",
    "IndexStats",
    "IndexBuilder",
    "download_dumps",
    "open_readonly",
    "is_index_ready",
]

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1

# Дампы, обязательные для работы поиска.
REQUIRED_TABLES = ("libbook", "libavtorname", "libavtor", "libseqname", "libseq")
# Необязательные: без них бот работает, но беднее.
OPTIONAL_TABLES = ("libfilename", "libgenre", "libgenrelist")

ALL_TABLES = REQUIRED_TABLES + OPTIONAL_TABLES

_DDL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = OFF;
PRAGMA temp_store = MEMORY;
PRAGMA cache_size = -131072;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS books (
    book_id     INTEGER PRIMARY KEY,
    title       TEXT NOT NULL,
    title_norm  TEXT NOT NULL,
    year        INTEGER NOT NULL DEFAULT 0,
    lang        TEXT NOT NULL DEFAULT '',
    file_type   TEXT NOT NULL DEFAULT 'fb2',
    file_size   INTEGER NOT NULL DEFAULT 0,
    deleted     TEXT NOT NULL DEFAULT '1',
    filename    TEXT,
    keywords    TEXT NOT NULL DEFAULT '',
    downloads   INTEGER NOT NULL DEFAULT 0,
    md5         TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS authors (
    author_id INTEGER PRIMARY KEY,
    first     TEXT NOT NULL DEFAULT '',
    middle    TEXT NOT NULL DEFAULT '',
    last      TEXT NOT NULL DEFAULT '',
    nickname  TEXT NOT NULL DEFAULT '',
    display   TEXT NOT NULL,
    name_norm TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS book_authors (
    book_id   INTEGER NOT NULL,
    author_id INTEGER NOT NULL,
    pos       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (book_id, author_id)
);
CREATE INDEX IF NOT EXISTS idx_book_authors_author ON book_authors(author_id);

CREATE TABLE IF NOT EXISTS series (
    seq_id    INTEGER PRIMARY KEY,
    name      TEXT NOT NULL,
    name_norm TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS book_series (
    book_id  INTEGER NOT NULL,
    seq_id   INTEGER NOT NULL,
    seq_numb INTEGER NOT NULL DEFAULT 0,
    level    INTEGER NOT NULL DEFAULT 0,
    type     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (book_id, seq_id)
);
CREATE INDEX IF NOT EXISTS idx_book_series_seq ON book_series(seq_id, seq_numb);

CREATE TABLE IF NOT EXISTS genres (
    genre_id INTEGER PRIMARY KEY,
    code     TEXT NOT NULL DEFAULT '',
    desc     TEXT NOT NULL DEFAULT '',
    meta     TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS book_genres (
    book_id  INTEGER NOT NULL,
    genre_id INTEGER NOT NULL,
    PRIMARY KEY (book_id, genre_id)
);

CREATE INDEX IF NOT EXISTS idx_books_title_norm ON books(title_norm);
CREATE INDEX IF NOT EXISTS idx_authors_name_norm ON authors(name_norm);
CREATE INDEX IF NOT EXISTS idx_series_name_norm ON series(name_norm);

-- Полнотекстовый индекс. book_id не индексируется: он нужен только на выходе.
CREATE VIRTUAL TABLE IF NOT EXISTS books_fts USING fts5(
    book_id UNINDEXED,
    title,
    authors,
    series,
    tokenize = 'unicode61 remove_diacritics 0'
);
"""


@dataclass(slots=True)
class IndexStats:
    """Что получилось после сборки."""

    books: int = 0
    authors: int = 0
    series: int = 0
    book_authors: int = 0
    book_series: int = 0
    genres: int = 0
    book_genres: int = 0
    duration: float = 0.0
    db_size: int = 0

    def as_text(self) -> str:
        def n(value: int) -> str:
            # Неразрывный пробел как разделитель тысяч: запятые остаются
            # разделителями полей и не портятся заменой.
            return f"{value:,}".replace(",", "\u00a0")

        return (
            f"книг: {n(self.books)}, авторов: {n(self.authors)}, серий: {n(self.series)}, "
            f"связей автор-книга: {n(self.book_authors)}, книг в сериях: {n(self.book_series)}, "
            f"за {self.duration:.1f} c, файл {self.db_size / 1024 / 1024:.1f} МБ"
        )


# --------------------------------------------------------------------------- #
# Скачивание дампов
# --------------------------------------------------------------------------- #


async def download_dumps(
    dest_dir: str | Path,
    *,
    base_url: str = "https://flibusta.is",
    tables: Sequence[str] | None = None,
    force: bool = False,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Path]:
    """Скачивает gzip-дампы таблиц в ``dest_dir``.

    Возвращает ``{table: path}``. Уже скачанные непустые файлы по умолчанию
    пропускаются — обновление раз в сутки удобно делать cron'ом.
    """
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    wanted = list(tables or ALL_TABLES)
    result: dict[str, Path] = {}

    timeout = httpx.Timeout(connect=20.0, read=300.0, write=60.0, pool=20.0)
    headers = {"User-Agent": "FlibustaBooksBot/1.0 (+sql-index-builder)"}

    async with httpx.AsyncClient(timeout=timeout, headers=headers, follow_redirects=True) as client:
        for table in wanted:
            filename = f"lib.{table}.sql.gz"
            path = dest / filename
            if path.exists() and path.stat().st_size > 0 and not force:
                log.info("дамп %s уже есть, пропускаю", filename)
                result[table] = path
                continue

            url = f"{base_url.rstrip('/')}/sql/{filename}"
            if progress:
                progress(f"скачиваю {filename}")
            tmp = path.with_suffix(path.suffix + ".part")
            try:
                async with client.stream("GET", url) as response:
                    response.raise_for_status()
                    with tmp.open("wb") as fh:
                        async for chunk in response.aiter_bytes(1 << 16):
                            fh.write(chunk)
                tmp.replace(path)
                result[table] = path
                log.info("скачан %s (%.1f МБ)", filename, path.stat().st_size / 1024 / 1024)
            except httpx.HTTPError as exc:
                tmp.unlink(missing_ok=True)
                log.error("не удалось скачать %s: %s", url, exc)
                if table in REQUIRED_TABLES:
                    raise RuntimeError(f"обязательный дамп {filename} не скачан: {exc}") from exc
    return result


# --------------------------------------------------------------------------- #
# Сборка
# --------------------------------------------------------------------------- #


class IndexBuilder:
    """Наполняет SQLite-файл из каталога с дампами."""

    def __init__(self, db_path: str | Path, dumps_dir: str | Path, *, only_fb2: bool = True) -> None:
        self.db_path = Path(db_path)
        self.dumps_dir = Path(dumps_dir)
        self.only_fb2 = only_fb2
        self.conn: sqlite3.Connection | None = None
        self._book_ids: set[int] = set()
        self.stats = IndexStats()

    # -- публичный интерфейс -------------------------------------------------

    def build(self, *, force: bool = False, progress: Callable[[str], None] | None = None) -> IndexStats:
        started = time.perf_counter()
        files = dump_files(self.dumps_dir)
        missing = [t for t in REQUIRED_TABLES if t not in files]
        if missing:
            raise FileNotFoundError(
                f"в {self.dumps_dir} нет обязательных дампов: {', '.join(missing)}. "
                "Скачайте их: python -m bot.flibusta.sql_index download --dumps <dir>"
            )

        if force:
            for suffix in ("", "-wal", "-shm", ".tmp"):
                Path(str(self.db_path) + suffix).unlink(missing_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        self.conn = sqlite3.connect(self.db_path)
        try:
            self.conn.executescript(_DDL)
            self._set_meta("schema_version", str(SCHEMA_VERSION))

            self._load_authors(files, progress)
            self._load_books(files, progress)
            self._load_book_authors(files, progress)
            self._load_series(files, progress)
            self._load_book_series(files, progress)
            self._load_filenames(files, progress)
            self._load_genres(files, progress)
            self._build_fts(progress)

            self.conn.commit()
            self._set_meta("built_at", time.strftime("%Y-%m-%dT%H:%M:%S"))
            self.conn.commit()
            self._refresh_counts()
            self.stats.duration = time.perf_counter() - started
            self.stats.db_size = self.db_path.stat().st_size if self.db_path.exists() else 0
            if progress:
                progress(f"готово: {self.stats.as_text()}")
            return self.stats
        finally:
            self.conn.close()
            self.conn = None

    # -- служебное -----------------------------------------------------------

    def _set_meta(self, key: str, value: str) -> None:
        assert self.conn is not None
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def _rows(self, files: dict[str, Path], table: str) -> Iterator[DumpRow]:
        path = files.get(table)
        if path is None:
            log.warning("дамп %s отсутствует — таблица будет пустой", table)
            return iter(())
        parser = DumpParser()
        with open_dump(path) as stream:
            for row in parser.parse(stream):
                if row.table == table:
                    yield row

    # -- загрузчики таблиц ---------------------------------------------------

    def _load_authors(self, files: dict[str, Path], progress: Callable[[str], None] | None) -> None:
        assert self.conn is not None
        if progress:
            progress("импортирую авторов")
        batch: list[tuple] = []
        total = 0
        for row in self._rows(files, "libavtorname"):
            values = row.values
            if len(values) < 5:
                continue
            author_id = to_int(values[0])
            first = clean_dump_text(values[1])
            middle = clean_dump_text(values[2])
            last = clean_dump_text(values[3])
            nickname = clean_dump_text(values[4])
            display = clean_dump_text(" ".join(part for part in (first, middle, last) if part)) or nickname
            if not display:
                continue
            batch.append((author_id, first, middle, last, nickname, display, normalize(display)))
            total += 1
            if len(batch) >= 5000:
                self.conn.executemany(
                    "INSERT OR REPLACE INTO authors VALUES (?,?,?,?,?,?,?)", batch
                )
                batch.clear()
        if batch:
            self.conn.executemany("INSERT OR REPLACE INTO authors VALUES (?,?,?,?,?,?,?)", batch)
        self.conn.commit()
        self.stats.authors = total
        log.info("авторов: %d", total)

    def _load_books(self, files: dict[str, Path], progress: Callable[[str], None] | None) -> None:
        assert self.conn is not None
        if progress:
            progress("импортирую книги (это самый долгий шаг)")
        # Порядок колонок libbook: BookId, FileSize, Time, Title, Title1, Lang,
        # LangEx, SrcLang, FileType, Encoding, Year, Deleted, Ver, FileAuthor,
        # N, keywords, md5, Modified, pmd5, InfoCode, Pages, Chars.
        batch: list[tuple] = []
        total = 0
        for row in self._rows(files, "libbook"):
            v = row.values
            if len(v) < 17:
                continue
            file_type = to_str(v[8]).lower()
            if self.only_fb2 and file_type not in ("fb2", "fb2.zip"):
                continue
            # '1' — активная запись, '0' — tombstone удалённой книги.
            if to_str(v[11]) != "1":
                continue
            book_id = to_int(v[0])
            title = clean_dump_text(v[3])
            if book_id <= 0 or not title:
                continue
            self._book_ids.add(book_id)
            total += 1
            batch.append(
                (
                    book_id,
                    title,
                    normalize(title),
                    to_int(v[10]),
                    to_str(v[5])[:3],
                    file_type,
                    to_int(v[1]),
                    to_str(v[11]),
                    None,
                    clean_dump_text(v[14]),
                    to_int(v[13]) if str(v[13]).isdigit() else 0,
                    decode_md5(v[16]),
                )
            )
            if len(batch) >= 5000:
                self.conn.executemany("INSERT OR REPLACE INTO books VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", batch)
                batch.clear()
                if total % 100000 == 0:
                    log.info("книг обработано: %d", total)
                    self.conn.commit()
        if batch:
            self.conn.executemany("INSERT OR REPLACE INTO books VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", batch)
        self.conn.commit()
        self.stats.books = total
        log.info("книг: %d", total)

    def _load_book_authors(self, files: dict[str, Path], progress: Callable[[str], None] | None) -> None:
        assert self.conn is not None
        if progress:
            progress("импортирую связи автор-книга")
        batch: list[tuple] = []
        total = 0
        for row in self._rows(files, "libavtor"):
            v = row.values
            if len(v) < 3:
                continue
            book_id, author_id, pos = to_int(v[0]), to_int(v[1]), to_int(v[2])
            if book_id not in self._book_ids:
                continue
            batch.append((book_id, author_id, pos))
            total += 1
            if len(batch) >= 10000:
                self.conn.executemany("INSERT OR IGNORE INTO book_authors VALUES (?,?,?)", batch)
                batch.clear()
        if batch:
            self.conn.executemany("INSERT OR IGNORE INTO book_authors VALUES (?,?,?)", batch)
        self.conn.commit()
        self.stats.book_authors = total

    def _load_series(self, files: dict[str, Path], progress: Callable[[str], None] | None) -> None:
        assert self.conn is not None
        if progress:
            progress("импортирую серии")
        batch: list[tuple] = []
        total = 0
        for row in self._rows(files, "libseqname"):
            v = row.values
            if len(v) < 2:
                continue
            seq_id = to_int(v[0])
            name = clean_dump_text(v[1])
            if seq_id <= 0 or not name:
                continue
            batch.append((seq_id, name, normalize(name)))
            total += 1
            if len(batch) >= 5000:
                self.conn.executemany("INSERT OR REPLACE INTO series VALUES (?,?,?)", batch)
                batch.clear()
        if batch:
            self.conn.executemany("INSERT OR REPLACE INTO series VALUES (?,?,?)", batch)
        self.conn.commit()
        self.stats.series = total

    def _load_book_series(self, files: dict[str, Path], progress: Callable[[str], None] | None) -> None:
        assert self.conn is not None
        if progress:
            progress("импортирую связи книга-серия")
        batch: list[tuple] = []
        total = 0
        for row in self._rows(files, "libseq"):
            v = row.values
            if len(v) < 3:
                continue
            book_id = to_int(v[0])
            if book_id not in self._book_ids:
                continue
            batch.append(
                (
                    book_id,
                    to_int(v[1]),
                    to_int(v[2]),
                    to_int(v[3]) if len(v) > 3 else 0,
                    to_int(v[4]) if len(v) > 4 else 0,
                )
            )
            total += 1
            if len(batch) >= 10000:
                self.conn.executemany("INSERT OR REPLACE INTO book_series VALUES (?,?,?,?,?)", batch)
                batch.clear()
        if batch:
            self.conn.executemany("INSERT OR REPLACE INTO book_series VALUES (?,?,?,?,?)", batch)
        self.conn.commit()
        self.stats.book_series = total

    def _load_filenames(self, files: dict[str, Path], progress: Callable[[str], None] | None) -> None:
        assert self.conn is not None
        if "libfilename" not in files:
            return
        if progress:
            progress("импортирую имена файлов")
        batch: list[tuple] = []
        for row in self._rows(files, "libfilename"):
            v = row.values
            if len(v) < 2:
                continue
            book_id = to_int(v[0])
            filename = to_str(v[1]).strip()
            if book_id in self._book_ids and filename:
                batch.append((filename, book_id))
            if len(batch) >= 5000:
                self.conn.executemany("UPDATE books SET filename=? WHERE book_id=?", batch)
                batch.clear()
        if batch:
            self.conn.executemany("UPDATE books SET filename=? WHERE book_id=?", batch)
        self.conn.commit()

    def _load_genres(self, files: dict[str, Path], progress: Callable[[str], None] | None) -> None:
        assert self.conn is not None
        if "libgenrelist" in files:
            if progress:
                progress("импортирую справочник жанров")
            batch: list[tuple] = []
            total = 0
            for row in self._rows(files, "libgenrelist"):
                v = row.values
                if len(v) < 4:
                    continue
                batch.append((to_int(v[0]), to_str(v[1]), clean_dump_text(v[2]), clean_dump_text(v[3])))
                total += 1
                if len(batch) >= 2000:
                    self.conn.executemany("INSERT OR REPLACE INTO genres VALUES (?,?,?,?)", batch)
                    batch.clear()
            if batch:
                self.conn.executemany("INSERT OR REPLACE INTO genres VALUES (?,?,?,?)", batch)
            self.stats.genres = total

        if "libgenre" in files:
            if progress:
                progress("импортирую жанры книг")
            batch = []
            total = 0
            for row in self._rows(files, "libgenre"):
                v = row.values
                if len(v) < 2:
                    continue
                book_id = to_int(v[0])
                if book_id not in self._book_ids:
                    continue
                batch.append((book_id, to_int(v[1])))
                total += 1
                if len(batch) >= 10000:
                    self.conn.executemany("INSERT OR IGNORE INTO book_genres VALUES (?,?)", batch)
                    batch.clear()
            if batch:
                self.conn.executemany("INSERT OR IGNORE INTO book_genres VALUES (?,?)", batch)
            self.stats.book_genres = total
        self.conn.commit()

    # -- FTS ----------------------------------------------------------------

    def _build_fts(self, progress: Callable[[str], None] | None) -> None:
        assert self.conn is not None
        if progress:
            progress("строю полнотекстовый индекс (FTS5)")
        self.conn.execute("DELETE FROM books_fts")
        self.conn.execute(
            """
            INSERT INTO books_fts(book_id, title, authors, series)
            SELECT b.book_id,
                   b.title_norm,
                   COALESCE((
                       SELECT group_concat(a.name_norm, ' ')
                       FROM book_authors ba JOIN authors a ON a.author_id = ba.author_id
                       WHERE ba.book_id = b.book_id
                   ), ''),
                   COALESCE((
                       SELECT group_concat(s.name_norm, ' ')
                       FROM book_series bs JOIN series s ON s.seq_id = bs.seq_id
                       WHERE bs.book_id = b.book_id
                   ), '')
            FROM books b
            """
        )
        self.conn.execute("INSERT INTO books_fts(books_fts) VALUES('optimize')")
        self.conn.commit()

    def _refresh_counts(self) -> None:
        assert self.conn is not None
        self.stats.books = self._count("books")
        self.stats.authors = self._count("authors")
        self.stats.series = self._count("series")
        self.stats.book_authors = self._count("book_authors")
        self.stats.book_series = self._count("book_series")

    def _count(self, table: str) -> int:
        assert self.conn is not None
        row = self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
        return int(row[0]) if row else 0


# --------------------------------------------------------------------------- #
# Доступ к готовому индексу
# --------------------------------------------------------------------------- #


def open_readonly(db_path: str | Path) -> sqlite3.Connection:
    """Открывает индекс только на чтение (безопасно для нескольких процессов)."""
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"нет файла индекса {path}; сначала соберите его sql_index build")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def is_index_ready(db_path: str | Path) -> bool:
    """Проверяет, что индекс собран и версия схемы совпадает."""
    path = Path(db_path)
    if not path.exists() or path.stat().st_size == 0:
        return False
    try:
        conn = open_readonly(path)
        try:
            row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            return bool(row) and int(row[0]) == SCHEMA_VERSION
        finally:
            conn.close()
    except (sqlite3.Error, ValueError, OSError):
        return False


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def _cli() -> int:
    parser = argparse.ArgumentParser(description="Индекс Флибусты: дампы -> SQLite (FTS5)")
    parser.add_argument("--log-level", default="INFO")
    sub = parser.add_subparsers(dest="command", required=True)

    dl = sub.add_parser("download", help="скачать gzip-дампы")
    dl.add_argument("--dumps", required=True)
    dl.add_argument("--base-url", default="https://flibusta.is")
    dl.add_argument("--force", action="store_true")

    build = sub.add_parser("build", help="собрать SQLite-индекс")
    build.add_argument("--db", required=True)
    build.add_argument("--dumps", required=True)
    build.add_argument("--download", action="store_true", help="сначала скачать дампы")
    build.add_argument("--force", action="store_true")
    build.add_argument("--all-formats", action="store_true", help="не фильтровать по fb2")

    args = parser.parse_args()
    logging.basicConfig(level=args.log_level.upper(), format="%(asctime)s %(levelname)s %(message)s")

    if args.command == "download":
        asyncio.run(
            download_dumps(args.dumps, base_url=args.base_url, force=args.force, progress=print)
        )
        return 0

    if args.command == "build":
        if args.download:
            asyncio.run(download_dumps(args.dumps, progress=print))
        builder = IndexBuilder(args.db, args.dumps, only_fb2=not args.all_formats)
        stats = builder.build(force=args.force, progress=print)
        print(stats.as_text())
        return 0
    return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_cli())
