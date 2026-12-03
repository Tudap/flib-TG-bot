"""Простой TTL-кэш в памяти с ограничением размера (LRU).

Нужен, чтобы повторный поиск по тому же запросу не ходил в базу/сеть заново:
пользователь жмёт «назад», листает варианты, открывает серию — всё это не
должно каждый раз пересчитываться.

Реализация намеренно без внешних зависимостей: ``OrderedDict`` + время
истечения. Асинхронности внутри нет — операции атомарны на уровне event loop.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import logging
import time
from collections import OrderedDict
from typing import Any, Awaitable, Callable, Generic, Hashable, TypeVar

__all__ = ["TTLCache", "cached"]

log = logging.getLogger(__name__)

K = TypeVar("K", bound=Hashable)
V = TypeVar("V")


class TTLCache(Generic[K, V]):
    """Кэш «ключ → значение» с временем жизни и вытеснением LRU."""

    def __init__(self, maxsize: int = 512, ttl: float = 900.0) -> None:
        self.maxsize = maxsize
        self.ttl = ttl
        self._data: OrderedDict[K, tuple[float, V]] = OrderedDict()
        self.hits = 0
        self.misses = 0

    def get(self, key: K) -> V | None:
        entry = self._data.get(key)
        if entry is None:
            self.misses += 1
            return None
        expires_at, value = entry
        if expires_at < time.monotonic():
            # Просроченную запись удаляем, чтобы не занимала место.
            self._data.pop(key, None)
            self.misses += 1
            return None
        self._data.move_to_end(key)
        self.hits += 1
        return value

    def set(self, key: K, value: V, *, ttl: float | None = None) -> None:
        expires_at = time.monotonic() + (self.ttl if ttl is None else ttl)
        self._data[key] = (expires_at, value)
        self._data.move_to_end(key)
        while len(self._data) > self.maxsize:
            self._data.popitem(last=False)

    def pop(self, key: K) -> None:
        self._data.pop(key, None)

    def clear(self) -> None:
        self._data.clear()

    def __len__(self) -> int:
        return len(self._data)

    def stats(self) -> dict[str, Any]:
        total = self.hits + self.misses
        return {
            "size": len(self._data),
            "maxsize": self.maxsize,
            "hits": self.hits,
            "misses": self.misses,
            "hit_rate": round(self.hits / total, 3) if total else 0.0,
        }


def cache_key(*parts: Any) -> str:
    """Стабильный строковый ключ из произвольных частей."""
    raw = "\x1f".join(str(p) for p in parts)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def cached(
    cache: TTLCache[str, Any],
    *,
    prefix: str = "",
    ttl: float | None = None,
) -> Callable[[Callable[..., Awaitable[V]]], Callable[..., Awaitable[V]]]:
    """Декоратор для async-функций: кэширует результат по аргументам.

    ``None`` и исключения не кэшируются — иначе одна сетевая ошибка «залипнет»
    в кэше до истечения TTL.
    """

    def decorator(func: Callable[..., Awaitable[V]]) -> Callable[..., Awaitable[V]]:
        @functools.wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> V:
            key = cache_key(prefix, func.__name__, args[1:], sorted(kwargs.items()))
            hit = cache.get(key)
            if hit is not None:
                return hit  # type: ignore[return-value]
            result = await func(*args, **kwargs)
            if result is not None:
                cache.set(key, result, ttl=ttl)
            return result

        wrapper.cache = cache  # type: ignore[attr-defined]
        return wrapper

    return decorator


async def gather_limited(
    factories: list[Callable[[], Awaitable[V]]],
    limit: int = 4,
) -> list[V | BaseException]:
    """Выполняет корутины с ограничением параллелизма, не роняя всю пачку.

    Возвращает результаты в исходном порядке; исключение элемента попадает в
    список как объект ``BaseException``, чтобы вызывающий сам решил, что с ним
    делать (например, пропустить одну книгу из десяти).
    """
    if not factories:
        return []
    semaphore = asyncio.Semaphore(max(1, limit))
    results: list[V | BaseException | None] = [None] * len(factories)

    async def run(index: int, factory: Callable[[], Awaitable[V]]) -> None:
        async with semaphore:
            try:
                results[index] = await factory()
            except BaseException as exc:  # noqa: BLE001 - намеренно ловим всё
                results[index] = exc

    await asyncio.gather(*(run(i, f) for i, f in enumerate(factories)))
    return [r if r is not None else RuntimeError("пустой результат") for r in results]
