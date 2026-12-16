"""Тесты настроек: списки из окружения приходят строкой, а не JSON."""

from __future__ import annotations

from bot.config import Settings


def test_csv_env_lists_do_not_require_json(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "test")
    monkeypatch.setenv("FLIBUSTA_MIRRORS", "https://flibusta.site,https://flibusta.is")
    monkeypatch.setenv("ADMIN_IDS", "1, 2")

    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.flibusta_mirrors == ["https://flibusta.site", "https://flibusta.is"]
    assert settings.admin_ids == [1, 2]


def test_json_env_lists_still_supported(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "test")
    monkeypatch.setenv("FLIBUSTA_MIRRORS", '["https://flibusta.site"]')

    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.flibusta_mirrors == ["https://flibusta.site"]
