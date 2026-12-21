<div align="center">

<img src="static/bee.png" width="110" alt="DeeBeelkin — пчела-маскот" />

# 🐝 DeeBeelkin Bot

**Discord-бот + веб-панель для уютного сервера:** киновечера с колесом фортуны, цитатник, экономика «Мёд», мини-игры, ачивки и Тайный Санта — всё в одном процессе.

[![Version](https://img.shields.io/badge/version-v3.20.4-FFB703?style=flat-square)](CHANGELOG.md)
[![Python](https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)](requirements.txt)
[![Tests](https://img.shields.io/badge/tests-340%20passed%20%2B%201%20xfail-brightgreen?style=flat-square)](tests/)
[![Framework](https://img.shields.io/badge/discord.py-2.x-5865F2?style=flat-square&logo=discord&logoColor=white)](https://discordpy.readthedocs.io/)

**[Возможности](#-возможности) · [Веб-панель](#%EF%B8%8F-веб-панель) · [Команды](#-команды-discord) · [API](#-публичный-api-v1) · [Деплой](#-деплой-на-bothost-pro) · [Стек](#-стек) · [Структура](#-структура)**

</div>

---

## ✨ Возможности

### 🎬 Киновечера
- Сбор фильмов по личным спискам желаемого с открытыми ссылками-приглашениями
- Колесо Pointauc: классический режим и «на выбывание», real-time через WebSocket, постеры из Кинопоиска
- Запись просмотров с оценкой 1–10 → бэклог, статистика, ачивки за просмотры

### 🍯 Экономика «Мёд»
- Мёд начисляется за активность: цитаты, бэклог, победы в колесе
- Банк с процентами, лотерея, ставки, подарки другим участникам
- Кланы/гильдии, уровни, покупка и смена рамок аватара

### 🎮 Мини-игры
- **«Угадай игру»** — Wordle по тегам Steam, подсказки из свежих русских отзывов
- **Морской бой** — против бота или живой PVP по коду комнаты; потопленные корабли рисуются полными силуэтами

### 💬 Цитатник
- Ручной `/funword` и авто-захват реакцией-эмодзи
- Кросс-пост в Telegram, импорт из канала, экспорт в TXT

### 🏆 Мета-прогресс
- Ачивки с конструктором, закрепление в профиле, привязка к Discord-ролям и уведомлениями-колокольчиком
- Тайный Санта: розыгрыш + подтягивание Steam-wishlist, страница совместного раскрытия
- Дни рождения, публичные профили с рамками

### 📡 Интеграции
- Кросс-постинг в Telegram (цитаты, анонсы, победители) с форум-топиками
- Modrinth-мониторинг модпаков, Village Quest (Minecraft-мод, два транспорта)
- Публичный API v1 по Bearer-токенам — для внешних виджетов и скриптов

---

## 🖥️ Веб-панель

Один процесс: FastAPI слушает `0.0.0.0:$PORT`, discord.py живёт в том же event loop'е. Multi-tenant — каждый Discord-сервер изолирован по `guild_id`. Настройки хранятся в SQLite и подхватываются без рестарта (кеш ~30 сек).

| Страница | Что там |
|---|---|
| `/` | Дашборд: статус бота, пинги Discord/TG, лента, дни рождения |
| `/movienight` | Киновечера: сбор списков, турниры, управление |
| `/wheel` | Колесо Pointauc: вращение, режимы, загрузка из списков желаемого |
| `/winners` `/watched` | Победители с оценками · бэклог с пагинацией и редактированием |
| `/quotes` | Цитатник: импорт из канала, экспорт в TXT |
| `/honey` | Экономика: баланс, банк, лотерея, ставки, кланы, рамки, подарки |
| `/games` | Мини-игры: «Угадай игру» и морской бой (PVP-комнаты) |
| `/achievements` | Конструктор ачивок, выдача/отзыв, Discord-роли |
| `/santa` | Тайный Санта: розыгрыш, Steam-wishlist, раскрытие |
| `/profile` | Профиль: данные, wishlist, закреплённые ачивки, API-токены |
| `/u/{id}` | Публичный профиль с рамкой аватара |

**Админам** (`/adminpanel`): токены (Fernet-шифрование), каналы, тумблеры фич, юзеры, серверы, модерация, модпаки.

Тёмная/светлая тема — 🌙/☀️ в сайдбаре. Время везде по МСК (UTC+3). PWA: панель ставится как приложение.

---

## 🤖 Команды Discord

### Киновечера и списки
| Команда | Действие |
|---|---|
| `/addfilm <название>` | Добавить фильм в личный список желаемого (ephemeral) |
| `/delfilm <название\|#id>` | Удалить фильм из списка (ephemeral) |
| `/myfilms` | Посмотреть свой список (ephemeral) |
| `/movienight <дата> <время> [описание]` | Анонс киновечера + Scheduled Event + пинг роли |
| `/watched <название> [оценка 1-10]` | Пометить просмотренным → пост в TG-бэклог |

### Цитатник
| Команда | Действие |
|---|---|
| `/funword @автор <текст>` | Красивый embed в #цитатник |
| `/setquoteemoji <эмодзи>` | Эмодзи авто-захвата цитат |

Авто-захват: поставь настроенный эмодзи на любое сообщение — бот сохранит его как цитату.

### Прочее
| Команда | Действие |
|---|---|
| `/linktg` | Привязка Telegram для личных уведомлений |
| `/changelog` | Текущая версия и что нового |

---

## 🔌 Публичный API v1

Bearer-токены из профиля (секция «Внешние API»): до 10 на аккаунт, гранулярные scopes, в БД только SHA-256 хэш, rate-limit 60 req/min. Полная документация — [docs/API_HAZE.md](docs/API_HAZE.md).

```
GET  /api/v1/me                  # владелец токена + гильдия
GET  /api/v1/honey/balance       # баланс Мёда
GET  /api/v1/notifications       # лента оповещений (сбор фильмов, обновления панели, лотерея, ачивки)
POST /api/v1/notifications/read  # отметить прочитанными
POST /api/v1/movienight/start    # начать сбор фильмов (идемпотентно)
POST /api/v1/movienight/backlog  # фильм в бэклог
POST /api/v1/movienight/wishlist # фильм в список желаемого
POST /api/v1/quotes              # цитата в цитатник
```

GET-ручки также принимают токен в `?token=` (канал десктоп-виджета Haze). Панель и бот сами пишут события в ленту: старт сбора фильмов, обновление версии панели, напоминание о близком розыгрыше лотереи (только юзерам с купленными билетами), выдача ачивок, подарки мёда, победитель колеса.

---

## 🚀 Деплой на BotHost Pro

1. Создать бота в дашборде BotHost, выбрать Python, подключить Git-репозиторий.
2. Включить **«Использовать домен»** → получить `*.bothost.tech` поддомен.
3. Прописать env-переменные:
   ```env
   APP_SECRET=<Fernet-ключ>   # python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ADMIN_LOGIN=<логин>
   ADMIN_PASSWORD=<пароль>
   ADMIN_DISCORD_ID=<Discord ID главного админа>
   DATABASE_PATH=/app/data/bot.db
   ```
4. `PORT` подставит сам BotHost. Токены Discord/Telegram/Pointauc вводятся через веб-панель после первого запуска.
5. Деплой: `git push` → BotHost подтягивает. SQLite в `/app/data/` переживает редеплой.

В [Discord Developer Portal](https://discord.com/developers/applications) включить **Server Members Intent** и **Message Content Intent** (Privileged).

---

## 🧱 Стек

| Слой | Технологии |
|---|---|
| Бот | `discord.py` 2.x, slash-команды, реакции, long-polling Telegram |
| Панель | `FastAPI` + `uvicorn` + Jinja2, WebSocket для real-time колеса |
| Данные | `aiosqlite` (SQLite, миграции), `cryptography` (Fernet) для токенов |
| Интеграции | `httpx` (TG Bot API), kinopoiskapiunofficial.tech, Modrinth, Steam |

## 📁 Структура

```
dibilkinbot/
├── main.py                 # точка входа: uvicorn + discord.py + TG long-polling
├── config.py               # настройки из env
├── db.py                   # aiosqlite + миграции (multi-tenant)
├── bot.py                  # discord.py Bot + slash-команды + авто-захват цитат
├── web.py                  # FastAPI + Jinja2 (панель + API)
├── deps.py                 # зависимости панели (auth, templates)
├── wheel_routes.py + wheel_physics.py   # колесо Pointauc
├── movienight_routes.py    # киновечера (REST + страница)
├── honey_routes.py         # экономика Мёда (банк, лотерея, ставки, кланы)
├── games_routes.py         # мини-игры (Угадай игру, морской бой)
├── achievements_routes.py  # ачивки (конструктор, роли, уведомления)
├── santa_routes.py + steam.py           # Тайный Санта + Steam wishlist
├── cosmetics_routes.py     # рамки аватаров
├── moderation_routes.py    # муты/роли/оверрайты каналов
├── api_routes_v1.py        # публичный API v1 (Bearer-токены)
├── api_tokens.py           # токены API: scopes, SHA-256, отзыв
├── api_notifications.py    # лента оповещений API (сбор, панель, лотерея, ачивки)
├── modrinth*.py            # мониторинг модпаков (polling 30 мин)
├── vq_*.py                 # Village Quest (Minecraft-мод, 2 транспорта)
├── github_monitor.py, perf_monitor.py, log_buffer.py   # мониторинги/логи
├── telegram.py, kinopoisk.py, crypto.py, avatar_cache.py
├── changelog_parser.py     # парсер CHANGELOG.md
├── timezone_utils.py       # MSK (UTC+3)
├── templates/              # 35 HTML-страниц панели
├── static/                 # style.css, иконки, JS, bee.png
├── docs/API_HAZE.md        # документация публичного API v1
├── tests/                  # pytest (340 тестов)
├── requirements.txt · Dockerfile · .env.example
```

## 🗺️ TODO

- ✅ ~~Ачивки за просмотры/оценки/цитаты~~ — реализовано
- Годовая/месячная статистика по оценкам
- «Цитата дня» — случайная цитата в заданное время
- Напоминания: `/remind <время> <текст>`
- Игровечера: `/game <ссылка>` с embed + сбор участников реакцией
