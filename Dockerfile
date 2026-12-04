# syntax=docker/dockerfile:1
#
# Образ Telegram-бота «Библиотекарь» (поиск книг на Флибусте + сборка epub).
# Сборка:  docker build -t flibusta-books-bot .
# Запуск:  docker compose up -d
#
# Боту не нужны ни база данных, ни запись на диск: SQLite-индекс удалён,
# поиск идёт живыми HTTP-запросами, книги собираются в памяти. Поэтому образ
# максимально простой и работает от непривилегированного пользователя.

FROM python:3.12-slim

# PYTHONUNBUFFERED — логи сразу уходят в stdout (docker logs видит их без буфера).
# PYTHONDONTWRITEBYTECODE — не мусорим .pyc в контейнере.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Europe/Moscow \
    TMP_DIR=/tmp/books-bot

# tzdata — чтобы TZ=Europe/Moscow работал и время в логах было московским.
# ca-certificates — обязательны для HTTPS к flibusta.is и api.telegram.org.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Зависимости копируем отдельным слоем: пересборка после правок кода не
# переустанавливает пакеты (слой берётся из кэша).
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Только код приложения. tests/, data/, .venv/, .env в образ не попадают
# (см. .dockerignore).
COPY bot ./bot

# Непривилегированный пользователь: даже при RCE в боте процесс не root.
RUN useradd --create-dirs --uid 10001 --shell /usr/sbin/nologin appuser \
    && mkdir -p /tmp/books-bot \
    && chown -R appuser:appuser /app /tmp/books-bot

USER appuser

# Запуск через модуль: python -m bot (см. bot/__main__.py).
# Бот работает в режиме long polling — порты наружу не нужны.
CMD ["python", "-m", "bot"]
