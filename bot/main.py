"""Совместимая точка входа ``python -m bot.main``."""

from __future__ import annotations

import asyncio

from bot.__main__ import main

if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(asyncio.run(main()))
