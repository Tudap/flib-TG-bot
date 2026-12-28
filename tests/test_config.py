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


def test_default_user_agent_has_no_bot_word(monkeypatch):
    """Флибуста отвечает 429 на User-Agent со словом «bot» (даже с Chrome
    в начале), поэтому по умолчанию UA должен быть обычным браузерным."""
    monkeypatch.delenv("USER_AGENT", raising=False)
    monkeypatch.setenv("BOT_TOKEN", "test")

    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert "bot" not in settings.user_agent.lower()
    assert settings.user_agent.startswith("Mozilla/5.0")
