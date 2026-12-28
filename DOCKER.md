# Установка и запуск на сервере в Docker

Пошаговая инструкция: от чистого VPS до работающего Telegram-бота в контейнере.

Бот работает через **long polling** — сам подключается к `api.telegram.org`,
входящие соединения ему не нужны. Поэтому **порты наружу не открываются**, а
nginx/домен/HTTPS-сертификат не требуются. Это сильно упрощает деплой.

---

## Содержание

1. [Что понадобится](#1-что-понадобится)
2. [Подготовка сервера](#2-подготовка-сервера)
3. [Код на сервере](#3-код-на-сервере)
4. [Настройка `.env`](#4-настройка-env)
5. [Сборка и запуск](#5-сборка-и-запуск)
6. [Проверка работоспособности](#6-проверка-работоспособности)
7. [Повседневное управление](#7-повседневное-управление)
8. [Обновление версии](#8-обновление-версии)
9. [Автозапуск после перезагрузки](#9-автозапуск-после-перезагрузки)
10. [Логи](#10-логи)
11. [Диагностика проблем](#11-диагностика-проблем)
12. [Безопасность](#12-безопасность)
13. [Ресурсы и лимиты](#13-ресурсы-и-лимиты)
14. [Резервная копия и перенос](#14-резервная-копия-и-перенос)
15. [Особенности работы бота](#15-особенности-работы-бота)
16. [Чеклист](#16-чеклист)
17. [Приложение А. Без compose: `docker run`](#приложение-а-без-compose-docker-run)
18. [Приложение Б. Systemd вместо compose](#приложение-б-systemd-вместо-compose)

---

## 1. Что понадобится

**Сервер (VPS):**

| Параметр | Минимум | Комфортно |
|---|---|---|
| CPU | 1 vCPU | 1–2 vCPU |
| RAM | 512 МБ | 1 ГБ |
| Диск | 2 ГБ | 5 ГБ |
| ОС | Ubuntu 22.04 / 24.04, Debian 12 | те же |

Подойдёт любой провайдер (Hetzner, Timeweb, Aeza, VDSina, Selectel и т. п.).
Бот почти не нагружает сервер: в простое — около 0 % CPU и 150–250 МБ RAM.

> **Важно про локацию сервера.** Флибуста периодически отдаёт `403`/`502`
> на зарубежные IP. Если поиск стабильно падает с ошибками HTTP — попробуйте
> сервер в РФ/ЕС или настройте прокси (см. [§15](#15-особенности-работы-бота)).
> Telegram Bot API, наоборот, из некоторых стран недоступен без прокси.

**Аккаунты и доступы:**

- токен бота от [@BotFather](https://t.me/BotFather) (команда `/newbot`);
- SSH-доступ к серверу (root или пользователь с `sudo`).

**Локально (не на сервере):**

- репозиторий проекта или архив с кодом.

---

## 2. Подготовка сервера

Все команды — на сервере, по SSH.

### 2.1. Обновление системы

```bash
sudo apt update && sudo apt upgrade -y
```

### 2.2. Установка Docker Engine + Compose

Официальный скрипт ставит Docker Engine и плагин Compose v2 одной командой:

```bash
curl -fsSL https://get.docker.com | sudo sh
```

Затем добавьте своего пользователя в группу `docker`, чтобы не писать `sudo`
перед каждой командой:

```bash
sudo usermod -aG docker "$USER"
newgrp docker
```

> Если `newgrp` не сработал — просто переподключитесь по SSH.

### 2.3. Проверка установки

```bash
docker --version          # ожидается: Docker version 24.x или новее
docker compose version    # ожидается: Docker Compose version v2.x
docker run --rm hello-world
```

Если все три команды отработали — Docker готов.

### 2.4. Файрвол (если включён)

Боту **не нужны** открытые порты. Достаточно оставить SSH:

```bash
sudo ufw allow OpenSSH
sudo ufw enable
sudo ufw status
```

> Если вы уже открывали порты под другие сервисы — их это не затрагивает.
> Для этого бота ничего дополнительно открывать не надо.

---

## 3. Код на сервере

### Вариант А — из Git (рекомендуется)

```bash
cd /opt
sudo git clone https://github.com/Tudap/flib-TG-bot.git books-bot
sudo chown -R "$USER":"$USER" /opt/books-bot
cd /opt/books-bot
```

Если репозиторий приватный, используйте токен доступа:

```bash
git clone https://<TOKEN>@github.com/Tudap/flib-TG-bot.git books-bot
```

(после клонирования токен лучше убрать из remote: `git remote set-url origin <url-без-токена>`)

### Вариант Б — архивом с локальной машины

На **локальной** машине, из папки проекта:

```bash
# .venv, data/ и .env исключаем — на сервере они не нужны
rsync -av --exclude '.venv' --exclude 'data' --exclude '.env' \
      --exclude '__pycache__' --exclude '.git' \
      ./ user@SERVER_IP:/opt/books-bot/
```

Или одним архивом:

```bash
tar --exclude='.venv' --exclude='data' --exclude='.env' --exclude='__pycache__' \
    -czf books-bot.tar.gz .
scp books-bot.tar.gz user@SERVER_IP:/tmp/
# на сервере:
mkdir -p /opt/books-bot && tar -xzf /tmp/books-bot.tar.gz -C /opt/books-bot
```

### Что должно быть в каталоге

```
/opt/books-bot/
├── Dockerfile
├── docker-compose.yml
├── .dockerignore
├── requirements.txt
├── pyproject.toml
├── bot/                 ← код приложения
├── tests/               ← в образ не попадает, но полезно иметь
├── README.md
└── .env                 ← создаётся на шаге 4, в git не хранится
```

> `data/` с SQLite-дампами (сотни мегабайт) **больше не нужна**: поиск идёт
> живыми запросами к сайту. Если она осталась от старой версии — удалите.

---

## 4. Настройка `.env`

### 4.1. Создание файла

```bash
cd /opt/books-bot
cp .env.example .env
chmod 600 .env          # читать может только владелец
nano .env
```

### 4.2. Минимально необходимый `.env`

```dotenv
BOT_TOKEN=1234567890:AAH...ваш_токен_от_BotFather
```

Этого достаточно для запуска — остальные параметры имеют рабочие значения по
умолчанию.

> **Без кавычек.** Значение пишется как есть, после `=`. Токен содержит
> двоеточие — это нормально. Кавычки попадут в значение и бот не запустится.

### 4.3. Полный список переменных

Все переменные читает `bot/config.py`. Регистр не важен.

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `BOT_TOKEN` | — | **Обязательно.** Токен бота от @BotFather |
| `ADMIN_IDS` | пусто | ID администраторов через запятую; им доступна диагностика |
| `FLIBUSTA_BASE_URL` | `https://flibusta.is` | Зеркало для поиска и страниц `/a`, `/s`, `/b` |
| `FLIBUSTA_MIRRORS` | `https://flibusta.site` | Запасные зеркала через запятую; полное зеркало — `.site`. `.club` — старая разметка, ищет только авторов |
| `FLIBUSTA_DOWNLOAD_HOST` | `https://flibusta.site` | Хост раздачи fb2-файлов (часто отличается от поиска) |
| `RATE_LIMIT_INTERVAL` | `2.0` | Пауза между запросами к Флибусте, сек |
| `REQUEST_TIMEOUT` | `30` | Таймаут одного запроса, сек |
| `DOWNLOAD_TIMEOUT` | `120` | Таймаут скачивания книги, сек |
| `REQUEST_RETRIES` | `3` | Число попыток на один запрос |
| `USER_AGENT` | Chrome-подобный | User-Agent для запросов. Не добавляйте в него «bot»: Флибуста отвечает на такой UA `429 Too Many Requests` |
| `MAX_EPUB_MB` | `50` | Максимальный размер собранного epub, МБ |
| `MAX_BOOKS_PER_REQUEST` | `1000` | Максимум книг в одной выборке |
| `BOOKS_PER_PAGE` | `30` | Книг на странице списка |
| `MAX_MERGE_BOOKS` | `30` | Максимум книг в одном «сборном» epub |
| `MAX_SEARCH_PAGES` | `3` | Сколько страниц поиска просматривать |
| `CACHE_TTL` | `900` | Время жизни кэша, сек |
| `CACHE_MAX_ENTRIES` | `512` | Максимум записей в кэше |
| `CONCURRENCY` | `4` | Параллельных загрузок при сборке epub |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `LOG_JSON` | `false` | `true` — логи в JSON (для Loki/ELK) |
| `TMP_DIR` | `/tmp/books-bot` | Временный каталог |
| `PROXY_URL` | пусто | Объявлен в конфиге, но **в HTTP-клиент не передаётся**; для прокси используйте `HTTPS_PROXY` (см. [§15](#15-особенности-работы-бота)) |

### 4.4. Пример «спокойного» `.env` для слабого канала

Если Флибуста часто отвечает `500/502/503`, стоит сбавить темп:

```dotenv
BOT_TOKEN=1234567890:AAH...ваш_токен
RATE_LIMIT_INTERVAL=3
REQUEST_RETRIES=5
REQUEST_TIMEOUT=45
LOG_LEVEL=INFO
```

### 4.5. Права на файл

```bash
chmod 600 .env
ls -l .env     # -rw------- 1 user user ... .env
```

---

## 5. Сборка и запуск

```bash
cd /opt/books-bot
docker compose up -d --build
```

Что происходит:

1. `--build` — собирается образ `flibusta-books-bot:latest` из `Dockerfile`
   (первый раз 1–3 минуты: скачивается базовый образ и ставятся зависимости);
2. `-d` — контейнер уходит в фон;
3. `env_file: .env` — переменные попадают внутрь контейнера, сам файл в образ
   **не копируется**.

Проверить, что контейнер поднялся:

```bash
docker compose ps
```

Ожидаемый вывод — `State: running`, `Status: Up ...`:

```
NAME        IMAGE                      COMMAND           SERVICE   STATUS         PORTS
books-bot   flibusta-books-bot:latest  "python -m bot"   bot       Up 10 seconds
```

Сразу посмотреть логи:

```bash
docker compose logs -f
```

---

## 6. Проверка работоспособности

### 6.1. Логи при успешном старте

```
14:31:26 | INFO  | bot.flibusta.flibusta_api | FlibustaAPI подключён к https://flibusta.is
14:31:26 | INFO  | __main__                  | бот запущен
14:31:26 | INFO  | aiogram.dispatcher        | Start polling
14:31:35 | INFO  | aiogram.dispatcher        | Run polling for bot @имя_вашего_бота id=1234567890 - 'Имя бота'
```

Ключевая строка — **`Run polling for bot @…`** (имя и `id` будут вашими).
Если она есть, бот подключился к Telegram и принимает сообщения.

Выход из просмотра логов — `Ctrl+C` (контейнер продолжает работать).

### 6.2. Проверка в Telegram

1. Откройте своего бота по адресу `https://t.me/<имя_бота>`.
2. Нажмите **Start** (или отправьте `/start`).
3. Отправьте запрос, например `Оченков` — должен прийти список книг
   с кнопками.

Если бот молчит — смотрите [§11](#11-диагностика-проблем).

### 6.3. Проверка, что секреты не попали в образ

```bash
docker run --rm flibusta-books-bot:latest ls -a /app
```

В списке **не должно быть** `.env`. Также полезно убедиться, что переменные
внутри контейнера заданы:

```bash
docker compose exec bot python -c \
  "from bot.config import get_settings; s=get_settings(); print('token length:', len(s.bot_token.get_secret_value()))"
```

Длина должна быть больше нуля (обычно ~46 символов). Токен при этом не
печатается.

---

## 7. Повседневное управление

Все команды — из каталога `/opt/books-bot`.

| Задача | Команда |
|---|---|
| Запустить / обновить контейнер | `docker compose up -d` |
| Пересобрать после правок кода | `docker compose up -d --build` |
| Остановить | `docker compose stop` |
| Запустить снова | `docker compose start` |
| Перезапустить | `docker compose restart` |
| Удалить контейнер (образ остаётся) | `docker compose down` |
| Удалить всё, включая образ | `docker compose down --rmi local` |
| Статус | `docker compose ps` |
| Логи в реальном времени | `docker compose logs -f` |
| Последние 200 строк | `docker compose logs --tail=200` |
| Логи за последний час | `docker compose logs --since 1h` |
| Потребление ресурсов | `docker stats books-bot` |
| Зайти внутрь контейнера | `docker compose exec bot bash` |
| Проверить `.env` внутри | `docker compose exec bot env \| grep -c .` |

> `docker compose stop` останавливает контейнер и **не** перезапускает его
> при перезагрузке — это ожидаемо (`restart: unless-stopped`).

---

## 8. Обновление версии

```bash
cd /opt/books-bot

# 1. Забрать новый код (если деплой через git)
git pull

# 2. Пересобрать и перезапустить — простой ~10 секунд
docker compose up -d --build

# 3. Убедиться, что поднялось
docker compose ps
docker compose logs --tail=50
```

`.env` при обновлении не трогается. Если в новой версии появились новые
переменные — сверьтесь с `.env.example`:

```bash
diff <(grep -o '^[A-Z_]*' .env.example | sort) <(grep -o '^[A-Z_]*' .env | sort)
```

Откат на предыдущую версию:

```bash
git log --oneline -5
git checkout <нужный_коммит>
docker compose up -d --build
```

Старые образы копятся; чистка:

```bash
docker image prune -f          # удалить неиспользуемые образы
docker system df               # посмотреть, сколько занимает Docker
```

---

## 9. Автозапуск после перезагрузки

Отдельно настраивать ничего не нужно — это уже сделано в `docker-compose.yml`:

```yaml
restart: unless-stopped
```

Проверьте только, что сам Docker стартует при загрузке системы:

```bash
sudo systemctl is-enabled docker     # ожидается: enabled
```

Если `disabled`:

```bash
sudo systemctl enable --now docker
```

Проверка автозапуска «вживую»:

```bash
sudo reboot
# после перезагрузки:
docker compose -f /opt/books-bot/docker-compose.yml ps
```

> `docker compose` привязан к каталогу проекта. Если запускаете не из
> `/opt/books-bot`, указывайте `-f /opt/books-bot/docker-compose.yml`.

---

## 10. Логи

Логи пишутся в **stdout** контейнера — файлов на диске бот не создаёт.
Docker сохраняет их в json-file с ротацией (10 МБ × 3 файла = максимум ~30 МБ),
это настроено в `docker-compose.yml`.

**Просмотр:**

```bash
docker compose logs -f                    # live
docker compose logs --tail=200            # последние 200 строк
docker compose logs --since 2h            # за 2 часа
docker compose logs bot > /tmp/bot.log    # выгрузить в файл
```

**JSON-логи** (удобно для Loki, ELK, Vector) — включите в `.env`:

```dotenv
LOG_JSON=true
```

и перезапустите: `docker compose up -d`.

Пример строки:

```json
{"ts": "2026-12-04T10:04:34+0300", "level": "INFO", "logger": "__main__", "msg": "бот запущен"}
```

**Ротация:** если логи нужны дольше, увеличьте `max-size`/`max-file`
в `docker-compose.yml` или настройте драйвер `journald`.

---

## 11. Диагностика проблем

### 11.1. Быстрый алгоритм

```bash
cd /opt/books-bot
docker compose ps                  # 1. контейнер вообще запущен?
docker compose logs --tail=100     # 2. что в логах?
docker compose exec bot env | grep -c BOT_TOKEN   # 3. переменные дошли? (1 = да)
docker stats books-bot --no-stream # 4. не съел ли память?
```

### 11.2. Типовые проблемы

#### `TelegramConflictError: Conflict: terminated by other getUpdates request`

**Причина:** с одним токеном работает **больше одного** экземпляра бота.
Telegram разрешает только один `getUpdates`.

**Проверка:**

```bash
docker compose ps                              # не запущен ли контейнер дважды
docker ps -a --filter ancestor=flibusta-books-bot:latest
# на этом сервере — не осталось ли «голого» процесса:
pgrep -af 'python -m bot'
```

И самое частое: **бот уже запущен на другой машине** (локальный ноутбук,
старый сервер). Остановите его там — или здесь.

**Решение:** оставить ровно один экземпляр.

```bash
docker compose down            # на этом сервере
# и выключить локальный запуск: Ctrl+C или kill <pid>
docker compose up -d
```

#### `HTTP 500 / 502 / 503` и таймауты в логах на `/booksearch`

```
WARNING | bot.flibusta.flibusta_api | запрос booksearch?ask=... не удался (попытка 1/3): HTTP 503
ERROR   | bot.ui.handlers | поиск 'оченков' не удался
```

**Причина:** перегрузка или защита Флибусты, либо основное зеркало недоступно
с этого сервера по сети (частая ситуация: `flibusta.is` не пускает IP
VPS, а `flibusta.site` отвечает). Бот сам перебирает зеркала из
`FLIBUSTA_MIRRORS`, запоминает рабочее и пропускает упавшее по сети. Если не
ответило ни одно, пользователь увидит «Не удалось связаться с Флибустой»,
а не «ничего не нашлось».

**Решение — сбавить темп** в `.env` и перезапустить:

```dotenv
RATE_LIMIT_INTERVAL=3
REQUEST_RETRIES=5
REQUEST_TIMEOUT=45
```

Проверить доступность зеркал с сервера:

```bash
for u in https://flibusta.is https://flibusta.site; do
  echo -n "$u "
  curl -sS -m 10 -o /dev/null -w '%{http_code}\n' \
    -A 'Mozilla/5.0' "$u/booksearch?ask=test"
done
```

Если рабочее — `flibusta.site`, а `flibusta.is` отдаёт `000`, рабочее зеркало
можно сделать основным в `FLIBUSTA_BASE_URL` (или просто оставить: бот сам
переключится и запомнит его). `flibusta.club` для поиска книг и серий не
подходит — там старая разметка и только авторы. Если недоступны оба зеркала,
нужен прокси ([§15](#15-особенности-работы-бота)).

#### `Не задан BOT_TOKEN — добавьте его в .env или окружение`

`.env` не найден или переменная пустая.

```bash
ls -l /opt/books-bot/.env
grep -c '^BOT_TOKEN=.\+' /opt/books-bot/.env     # должно быть 1
```

Частые причины: файл называется `.env.txt`; значение в кавычках; запуск
не из каталога проекта (`env_file` в compose ищется относительно
`docker-compose.yml`); файл не читается пользователем.

#### Контейнер перезапускается по кругу (`Restarting`)

```bash
docker compose logs --tail=200
docker inspect --format '{{.State.ExitCode}} {{.State.Error}}' books-bot
```

| В логах | Причина | Что делать |
|---|---|---|
| `Unauthorized` / `401` | неверный или отозванный токен | перевыпустить у @BotFather, обновить `.env` |
| `Не задан BOT_TOKEN` | см. пункт выше | проверить `.env` |
| `Temporary failure in name resolution` | нет DNS/сети в контейнере | `docker run --rm alpine ping -c1 api.telegram.org`, проверить `/etc/resolv.conf` |
| `ModuleNotFoundError` | образ собран из неполного кода | `docker compose build --no-cache` |
| `OOMKilled` (в `docker inspect`) | не хватает памяти | поднять `memory` в compose до `768M`/`1G` |

#### Бот работает, но не отвечает на сообщения

```bash
docker compose logs -f          # видно ли входящие апдейты и ошибки?
```

- в логах тишина → нет polling-подключения, см. `TelegramConflictError`;
- в логах `ERROR ... Cause exception while process update` → ошибка в
  обработчике (часто сетевые `500/502` от Флибусты), смотрите трейсбек;
- бот отвечает «нет доступа» → ваш ID не в `ADMIN_IDS` (для диагностических
  команд), обычный поиск от этого не страдает.

#### Время в логах не московское

```yaml
environment:
  TZ: Europe/Moscow
```

в `docker-compose.yml`, затем `docker compose up -d`. Список зон:
`docker compose exec bot ls /usr/share/zoneinfo/Europe`.

#### `no space left on device`

```bash
df -h
docker system df
docker image prune -f
docker builder prune -f
docker compose logs --tail=0    # проверить, не разрослись ли логи
```

#### `permission denied while trying to connect to the Docker daemon`

```bash
sudo usermod -aG docker "$USER" && newgrp docker
```

#### Сборка падает на `lxml`

Для `python:3.12-slim` на amd64/arm64 готовые wheel-пакеты есть, компилятор не
нужен. Если pip всё же собирает из исходников (экзотическая архитектура),
добавьте в `Dockerfile` перед `pip install`:

```dockerfile
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential libxml2-dev libxslt1-dev \
    && rm -rf /var/lib/apt/lists/*
```

#### Книга не скачивается, бот пишет про djvu/pdf

Это не ошибка Docker: у книги на Флибусте просто нет fb2, а epub собирается
только из fb2. Поведение штатное.

---

## 12. Безопасность

- **Токен = полный доступ к боту.** Не коммитьте `.env`, не пересылайте его в
  чатах. Права: `chmod 600 .env`, владелец — пользователь деплоя.
- `.env` исключён из контекста сборки через `.dockerignore` — в образ не
  попадает. Проверка: `docker run --rm flibusta-books-bot:latest ls -a /app`.
- Контейнер работает **не от root** (пользователь `appuser`, UID 10001).
- `security_opt: no-new-privileges:true` — запрет на повышение привилегий.
- Порты не публикуются: снаружи контейнер недоступен, атаковать нечего.
- Обновляйте базовый образ и зависимости:

  ```bash
  docker compose build --pull --no-cache && docker compose up -d
  ```

- Если бот публичный, ограничьте круг пользователей на стороне кода/`ADMIN_IDS`
  и следите за логами: `docker compose logs -f | grep -i error`.

---

## 13. Ресурсы и лимиты

Фактическое потребление:

| Ресурс | Значение |
|---|---|
| Размер образа | ~180–250 МБ |
| RAM в простое | ~150–250 МБ |
| RAM при сборке epub (30 книг) | до ~400 МБ |
| CPU | почти 0 % в простое |

В `docker-compose.yml` уже стоит лимит `512M` — с запасом для сборки
epub. Если сервер на 512 МБ и наблюдаются `OOMKilled`, поставьте `768M`.

Ограничить CPU (например, на общем сервере):

```yaml
deploy:
  resources:
    limits:
      cpus: "0.50"
      memory: 512M
```

Посмотреть текущее потребление:

```bash
docker stats books-bot --no-stream
```

---

## 14. Резервная копия и перенос

Бот **не хранит состояние на диске**: выборки живут в памяти
(`MemoryStorage`), кэш — в памяти процесса. После перезапуска пользователям
достаточно повторить поиск.

Поэтому бэкапить нужно ровно один файл — `.env`:

```bash
cp /opt/books-bot/.env ~/books-bot.env.backup
chmod 600 ~/books-bot.env.backup
```

**Перенос на другой сервер:**

```bash
# на старом сервере
docker compose down
tar -czf books-bot-deploy.tar.gz Dockerfile docker-compose.yml .dockerignore \
    requirements.txt pyproject.toml bot .env

# скопировать и развернуть на новом
scp books-bot-deploy.tar.gz user@NEW_SERVER:/tmp/
# на новом:
mkdir -p /opt/books-bot && tar -xzf /tmp/books-bot-deploy.tar.gz -C /opt/books-bot
cd /opt/books-bot && docker compose up -d --build
```

> Перед запуском на новом сервере **обязательно** остановите бота на старом —
> иначе `TelegramConflictError`.

---

## 15. Особенности работы бота

### Один экземпляр на токен

Telegram отдаёт апдейты только одному процессу. Два контейнера (или контейнер
плюс локальный `python -m bot`) с одним токеном будут бесконечно выбивать друг
друга с ошибкой `Conflict: terminated by other getUpdates request`.

### SQLite-дампа больше нет

Старая версия требовала скачанный дамп Флибусты (`data/flibusta.db`, ~130 МБ)
и индекс. Сейчас поиск идёт напрямую по HTTP-страницам сайта. Каталог `data/`
не нужен, тома в контейнер не монтируются — это упрощает деплой и экономит
диск.

### Прокси

Нужен, если сервер не достаёт до Флибусты (или до Telegram).

- **Для Флибусты** — переменная `HTTPS_PROXY` (httpx читает её сам):

  ```yaml
  environment:
    HTTPS_PROXY: http://user:pass@proxy.example:3128
  ```

- **Для Telegram** — `HTTPS_PROXY` **не** сработает: aiogram работает через
  `aiohttp`, который по умолчанию игнорирует переменные окружения. Если
  Telegram недоступен напрямую, поднимите на сервере туннель (например,
  `wireguard`/`ssh -D`) или запускайте контейнер в сети с прозрачным прокси
  (`network_mode: service:<vpn-контейнер>`).

- Переменная `PROXY_URL` из `bot/config.py` объявлена, но в HTTP-клиент не
  передаётся — используйте `HTTPS_PROXY`.

### Зеркала и переключение при сбое

Поиск и страницы `/a`, `/s`, `/b` берутся с `FLIBUSTA_BASE_URL`; если зеркало
не отвечает по сети (таймаут/обрыв), запрос автоматически уходит на
`FLIBUSTA_MIRRORS`. Рабочее зеркало запоминается и используется первым,
упавшее на 5 минут исключается из перебора, но через это время снова
проверяется. На `429` бот выдерживает паузу (и учитывает `Retry-After`).

По умолчанию запасным указан `https://flibusta.site` — это полная копия сайта
с той же разметкой. `https://flibusta.club` оставлена на старой разметке и
умеет искать только авторов, поэтому для поиска книг/серий не подходит.

Если с сервера `flibusta.is` резолвится, но TCP/443 не открывается
(`curl` возвращает `000` и ждёт таймаут), это нормальная ситуация для части
хостингов: поставьте основным `https://flibusta.site` в `.env` и перезапустите
контейнер. Проверить оба зеркала:

```bash
for u in https://flibusta.is https://flibusta.site; do
  echo -n "$u "
  curl -sS -m 10 -o /dev/null -w '%{http_code}\n' \
    -A 'Mozilla/5.0' "$u/booksearch?ask=test"
done
```

### Переменные меняются только рестартом

Конфигурация читается один раз при старте (`get_settings()` кэшируется).
После правки `.env` выполните:

```bash
docker compose up -d
```

---

## 16. Чеклист

Разворачивание с нуля:

- [ ] Docker установлен: `docker --version`, `docker compose version`
- [ ] Код в `/opt/books-bot`
- [ ] `.env` создан, `BOT_TOKEN` вписан, `chmod 600 .env`
- [ ] `docker compose up -d --build` завершился без ошибок
- [ ] `docker compose ps` → `Up`
- [ ] В логах есть `Run polling for bot @имя_вашего_бота`
- [ ] Бот отвечает в Telegram на `/start` и на поисковый запрос
- [ ] `docker run --rm flibusta-books-bot:latest ls -a /app` не показывает `.env`
- [ ] Локальный экземпляр бота остановлен (нет второго `getUpdates`)
- [ ] `sudo systemctl is-enabled docker` → `enabled`
- [ ] Проверено после `reboot`, что контейнер поднялся сам

---

## Приложение А. Без compose: `docker run`

Если compose не нужен:

```bash
cd /opt/books-bot
docker build -t flibusta-books-bot:latest .

docker run -d \
  --name books-bot \
  --restart unless-stopped \
  --env-file /opt/books-bot/.env \
  -e TZ=Europe/Moscow \
  --security-opt no-new-privileges:true \
  --memory 512m \
  --log-driver json-file \
  --log-opt max-size=10m \
  --log-opt max-file=3 \
  flibusta-books-bot:latest
```

Управление:

```bash
docker logs -f books-bot
docker restart books-bot
docker stop books-bot && docker rm books-bot
```

Обновление:

```bash
git pull
docker build -t flibusta-books-bot:latest .
docker stop books-bot && docker rm books-bot
# затем повторить docker run из блока выше
```

---

## Приложение Б. Systemd вместо compose

Compose уже даёт автозапуск (`restart: unless-stopped`), поэтому systemd-юнит
нужен только если вы хотите управлять ботом через `systemctl`.

`/etc/systemd/system/books-bot.service`:

```ini
[Unit]
Description=Flibusta Telegram bot (Docker Compose)
Requires=docker.service
After=docker.service network-online.target
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
WorkingDirectory=/opt/books-bot
ExecStart=/usr/bin/docker compose up -d
ExecStop=/usr/bin/docker compose down
TimeoutStartSec=300

[Install]
WantedBy=multi-user.target
```

Активация:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now books-bot
sudo systemctl status books-bot
```

> При использовании юнита уберите `restart: unless-stopped` из
> `docker-compose.yml`, чтобы политики не конфликтовали.

---

## Итог

```bash
# всё вместе, для копирования
cd /opt/books-bot
cp .env.example .env && chmod 600 .env
nano .env                                  # вписать BOT_TOKEN
docker compose up -d --build
docker compose logs -f
```
