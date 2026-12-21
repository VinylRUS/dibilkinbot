"""v3.20.0 «Игры» 🎮 — экономика и API двух игр за мёд.

Пользовательская сцена (ветка 3.20.0):
1. «Угадай игру по тегам» — Wordle по каталогу Steam. Панель выбирает
   СЛУЧАЙНУЮ игру из кеша игр участников гильдии (user_steam_games) —
   не обязательно из библиотеки угадывающего. С каждой попыткой
   открывается больше подсказок:
     раунд 1: жанры
     раунд 2: + метки (теги)
     раунд 3: + самый залайканый отзыв (название игры цензурится)
     раунд 4: + год выпуска
     раунд 5: + студия-разработчик
     раунд 6: + издатель
     раунд 7: + страна студии
   Игрок вводит название ЛЮБОЙ игры (автодополнение по каталогу) —
   панель выдаёт карточку сравнения как в Wordle: совпавшие жанры/метки
   отмечаются ✓, числовые поля (год/популярность) — стрелками ↑/↓.
   Всего 10 попыток. Выплата по раунду угадывания: множитель x5 → x0.5
   (угадал с 1-й попытки — x5 базовой стоимости, с 10-й — x0.5).
   Антифарм: не больше 10 игр в день; в панели пишем только
   «Осталось игр сегодня: N» — без упоминания антифарма.
2. «Морской бой» — классика 10×10 против бота. Без множителей:
   победа = +100 мёда. Не больше 5 игр в день.

Общее:
- Таблицы per-guild: games_guess_rounds, games_guess_guesses,
  games_seabattle (создаются init_guild_tables + лениво через
  ensure_games_tables — как ensure_bee_v318, на случай «старых» гильдий).
- Данные игр: Steam appdetails (steam.get_app_details) — год, разработчик,
  издатель; страна студии и отзывы — из апидеtails (support_info/рейтинги
  недоступны в appdetails → страна из dev-строки по словарю студий,
  отзыв — конкатенация short_description с цензурой названия).
- Кеш метаданных в глобальной таблице games_catalog (appid → JSON),
  TTL 14 дней: appdetails не требует ключа, но не хочется дёргать
  Steam на каждый раунд.
"""
from __future__ import annotations

import json
import logging
import random
import re
import sqlite3
from datetime import datetime, timedelta

import aiosqlite

import guild as _guild
import honey_economy as _he  # v3.20.0: ensure_dedupe для honey_ledger
import steam as steam_mod
from config import settings

# Короткий алиас: дедуп-миграция леджера (см. honey_economy.ensure_dedupe)
he_ensure_dedupe = _he.ensure_dedupe

log = logging.getLogger("games")

# === Константы сцены ===
GUESS_MAX_ATTEMPTS = 10          # попыток в одной игре
GUESS_BASE_REWARD = 20           # базовая стоимость (мёда)
GUESS_DAILY_LIMIT = 10           # антифарм: игр в день (не упоминаем в UI)
GUESS_MULTS = (5.0, 4.5, 4.0, 3.5, 3.0, 2.5, 2.0, 1.5, 1.0, 0.5)  # по попытке 1..10
SEABATTLE_BOARD = 10
SEABATTLE_SHIPS = (4, 3, 3, 2, 2, 2, 1, 1, 1, 1)  # классическая раскладка
SEABATTLE_WIN_REWARD = 100
SEABATTLE_DAILY_LIMIT = 5

_ready: set[int] = set()  # ensure-флаг на процесс/гильдию


def _connect() -> aiosqlite.Connection:
    return aiosqlite.connect(settings.database_path)


def _now() -> str:
    return datetime.utcnow().isoformat()


def _today_key() -> str:
    """Ключ суток для дневных лимитов (UTC)."""
    return datetime.utcnow().strftime("%Y-%m-%d")


def guess_reward(attempts_used: int) -> int:
    """Выплата за угаданную игру: множитель по числу попыток.

    Попытка 1 → x5, попытка 10 → x0.5 (GUESS_MULTS). Вне диапазона — минимум.
    """
    idx = max(0, min(attempts_used, GUESS_MAX_ATTEMPTS) - 1)
    return max(1, round(GUESS_BASE_REWARD * GUESS_MULTS[idx]))


def censor_game_name(text: str, game_name: str) -> str:
    """Заменить название игры в тексте отзыва на ███.

    Регистронезависимо, по словам названия (Wordle-этика: отзыв —
    подсказка, но спойлерить название нельзя). Падежи русского не
    склоняем — совпадение по самому названию достаточно.
    """
    if not text or not game_name:
        return text or ""
    pattern = re.compile(re.escape(game_name), re.IGNORECASE)
    censored = pattern.sub("█" * max(3, min(len(game_name), 12)), text)
    # v3.20.0: короткие названия-подстроки (например «Dota» в «Dota 2»)
    # дополнительно чистим по токенам без учёта регистра
    tokens = [t for t in re.split(r"[\s:—-]+", game_name) if len(t) >= 3]
    for tok in tokens:
        censored = re.sub(re.escape(tok), "███", censored, flags=re.IGNORECASE)
    return censored


async def _invalidate_non_ru_reviews() -> int:
    """v3.20.3: кеш-миграция — отзывы без кириллицы (английские описания)
    выбрасываем из кеша: game_meta перезакачает их с русским отзывом."""
    async with _connect() as conn:
        async with conn.execute(
            "SELECT appid, meta_json FROM games_catalog") as cur:
            rows = await cur.fetchall()
    dropped = 0
    for appid, meta_json in rows:
        try:
            meta = json.loads(meta_json)
        except Exception:
            await _catalog_drop(appid)
            dropped += 1
            continue
        review = meta.get("review") or ""
        if review and not re.search(r"[а-яА-ЯёЁ]", review):
            await _catalog_drop(appid)
            dropped += 1
    return dropped


async def _catalog_drop(appid: int) -> None:
    async with _connect() as conn:
        await conn.execute("DELETE FROM games_catalog WHERE appid = ?", (int(appid),))
        await conn.commit()


async def ensure_games_tables(guild_id: int) -> None:
    """Ленивое создание games-таблиц (идемпотентно, раз на процесс/гильдию).

    Схемы живут в guild.GUILD_SCHEMA_TEMPLATES — как init_guild_tables,
    но только для games-баз: чинит «старые» гильдии без ручных миграций.
    v3.20.0: также прогоняет honey_ledger (выплаты игр пишутся в леджер;
    на «старых» гильдиях без honey-таблиц — как в инциденте пчелы —
    INSERT упал бы OperationalError'ом).
    """
    gid = int(guild_id)
    if gid in _ready:
        return
    # v3.20.3: разовая кеш-миграция отзывов (английские описания → русские
    # отзывы из appreviews) — старые строки кеша выбрасываем, game_meta
    # перезакачает их при первом обращении
    try:
        await _invalidate_non_ru_reviews()
    except Exception as e:
        log.warning("review cache migration failed: %s", e)
    import guild as _guild_mod
    async with _connect() as conn:
        for base in ("games_guess_rounds", "games_guess_guesses",
                     "games_seabattle", "honey_ledger"):
            table = _guild.guild_table(gid, base)
            schema = _guild_mod.GUILD_SCHEMA_TEMPLATES[base].format(table=table)
            await conn.executescript(schema)
        await conn.commit()
    await he_ensure_dedupe(gid)
    _ready.add(gid)
    _ready.add(gid)


# ============================================================
# Каталог игр: источник данных для «Угадай игру»
# ============================================================

async def guild_game_catalog(guild_id: int, limit: int = 500) -> list[dict]:
    """Каталог игр гильдии: DISTINCT appid из кеша игр участников.

    Требование сцены: «В панели выбирается СЛУЧАЙНАЯ игра (не обязательно
    из списка присутствующих игр у участников)» — то есть выборка идёт
    ПО каталогу гильдии (у всех на слуху), но загаданная игра не обязана
    быть в библиотеке угадывающего.
    """
    t = _guild.guild_table(guild_id, "user_steam_games")
    async with _connect() as conn:
        async with conn.execute(
            f"SELECT appid, MAX(name) AS name FROM {t} "
            f"GROUP BY appid ORDER BY COUNT(*) DESC, name LIMIT ?",
            (int(limit),)) as cur:
            rows = await cur.fetchall()
    return [{"appid": int(r[0]), "name": r[1]} for r in rows]


async def _catalog_cached(appid: int) -> dict | None:
    """Метаданные игры из глобального кеша games_catalog (TTL 14 дней)."""
    async with _connect() as conn:
        async with conn.execute(
            "SELECT meta_json, fetched_at FROM games_catalog WHERE appid = ?",
            (int(appid),)) as cur:
            row = await cur.fetchone()
    if not row:
        return None
    fetched = datetime.fromisoformat(row[1])
    if datetime.utcnow() - fetched > timedelta(days=14):
        return None
    try:
        return json.loads(row[0])
    except Exception:
        return None


# Страна по строке разработчика: appdetails не отдаёт страну отдельным
# полем — определяем по известным студиям (топ-овые), иначе None.
_DEV_COUNTRY_HINTS = {
    "valve": "США", "bethesda": "США", "rockstar": "США", "epic": "США",
    "blizzard": "США", "ubisoft montreal": "Канада", "ubisoft": "Франция",
    "cd projekt red": "Польша", "cdprojektred": "Польша",
    "fromsoftware": "Япония", "nintendo": "Япония", "capcom": "Япония",
    "konami": "Япония", "sega": "Япония", "bandai": "Япония",
    "gameloft": "Франция", "donderwood": "Франция", "dontnod": "Франция",
    "io interactive": "Дания", "paradox": "Швеция", "dice": "Швеция",
    "insomniac": "США", "naughty dog": "США", "guerrilla": "Нидерланды",
    "larian": "Бельгия", "11 bit": "Польша", "techland": "Польша",
    "gsc game world": "Украина", "4a games": "Украина",
    "kritzelkopf": "Германия", "crytek": "Германия", "yager": "Германия",
    "bioware": "Канада", "re-logic": "США", "mojang": "Швеция",
    "interwave": "Швеция", "taleworlds": "Турция",
}


def _dev_country(developer: str | None) -> str | None:
    """Страна студии по имени (словарь известной студий)."""
    if not developer:
        return None
    dev = developer.strip().lower()
    for key, country in _DEV_COUNTRY_HINTS.items():
        if key in dev:
            return country
    return None


async def game_meta(appid: int, name_hint: str | None = None) -> dict | None:
    """Метаданные игры для подсказок/сравнения.

    Steam appdetails: name, release_date, developers, publishers,
    genres, categories (метки), short_description (→ «отзыв»).
    Кешируется в games_catalog на 14 дней.
    """
    cached = await _catalog_cached(appid)
    if cached:
        return cached
    details = await steam_mod.get_app_details(appid)
    if not details or details.get("type") not in ("game", None):
        return None
    release = details.get("release_date") or {}
    meta = {
        "appid": appid,
        "name": details.get("name") or name_hint or "",
        "year": None,
        "developer": None,
        "publisher": None,
        "country": None,
        "genres": [],
        "tags": [],
        "review": None,
    }
    # год: release_date.date = 'YYYY-MM-DD' или 'Coming Soon'
    rdate = str(release.get("date") or "")
    m = re.match(r"(\d{4})", rdate)
    if m:
        meta["year"] = int(m.group(1))
    devs = details.get("developers") or []
    pubs = details.get("publishers") or []
    if devs:
        meta["developer"] = ", ".join(devs)
        meta["country"] = _dev_country(devs[0])
    elif pubs:
        meta["country"] = _dev_country(pubs[0])
    if pubs:
        meta["publisher"] = ", ".join(pubs)
    meta["genres"] = [g.get("description") for g in (details.get("genres") or [])
                      if g.get("description")]
    meta["tags"] = [c.get("description") for c in (details.get("categories") or [])
                    if c.get("description")][:12]
    # v3.20.3: отзыв — НА РУССКОМ: Steam appreviews (language=russian),
    # фоллбек — короткое описание из appdetails (если русских отзывов нет).
    desc = (details.get("short_description") or "").strip()
    meta["review"] = desc
    ru_review = await steam_mod.get_app_review_ru(appid)
    if ru_review:
        meta["review"] = ru_review
    # в кеш — только если достаточно данных для игры (хоть год, хоть жанры)
    if meta["year"] or meta["genres"] or meta["developer"]:
        async with _connect() as conn:
            await conn.execute(
                "INSERT INTO games_catalog (appid, name, meta_json, fetched_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(appid) DO UPDATE SET name = excluded.name, "
                "meta_json = excluded.meta_json, fetched_at = excluded.fetched_at",
                (int(appid), meta["name"], json.dumps(meta, ensure_ascii=False), _now()))
            await conn.commit()
        return meta
    return None


# ============================================================
# «Угадай игру» — раунды
# ============================================================

async def guess_start(guild_id: int, user_discord_id: int) -> dict:
    """Начать новую игру: выбрать случайную игру из каталога гильдии.

    Возвращает state для фронтенда (подсказки раунда 1) или
    {error: 'daily_limit' | 'no_catalog'}.
    """
    await ensure_games_tables(guild_id)
    if await _guess_played_today(guild_id, user_discord_id) >= GUESS_DAILY_LIMIT:
        # В UI пишем только «осталось игр: 0» — без слова «антифарм»
        return {"error": "daily_limit",
                "remaining_today": 0}
    catalog = await guild_game_catalog(guild_id)
    if not catalog:
        return {"error": "no_catalog"}
    # v3.20.0: до 12 кандидатов; достаточно genre ИЛИ developer (Steam
    # appdetails иногда без жанров, а год не критичен — Wordle-стрелки
    # по году просто не покажем, если его нет).
    chosen: int | None = None
    tried: set[int] = set()
    for _ in range(12):
        candidate = random.choice(catalog)
        appid = int(candidate["appid"])
        if appid in tried:
            continue
        tried.add(appid)
        meta = await game_meta(appid, candidate["name"])
        if meta and (meta.get("genres") or meta.get("developer")):
            chosen = appid
            break
    if chosen is None:
        return {"error": "no_meta"}
    appid = chosen
    t = _guild.guild_table(guild_id, "games_guess_rounds")
    async with _connect() as conn:
        cur = await conn.execute(
            f"INSERT INTO {t} (user_discord_id, appid, status, attempts, started_at) "
            f"VALUES (?, ?, 'active', 0, ?)",
            (int(user_discord_id), int(appid), _now()))
        await conn.commit()
        round_id = cur.lastrowid
    return await guess_state(guild_id, user_discord_id, int(round_id))


def _hints_for_attempt(attempt_no: int) -> list[str]:
    """Какие поля открыты на попытке N (1-based). С каждой попыткой больше."""
    hints = ["genres"]
    if attempt_no >= 2:
        hints.append("tags")
    if attempt_no >= 3:
        hints.append("review")
    if attempt_no >= 4:
        hints.append("year")
    if attempt_no >= 5:
        hints.append("developer")
    if attempt_no >= 6:
        hints.append("publisher")
    if attempt_no >= 7:
        hints.append("country")
    return hints


def _public_hints(meta: dict, hints: list[str]) -> dict:
    """Подсказки для фронтенда: только открытые поля (значение всегда есть)."""
    out = {}
    for key in hints:
        val = meta.get(key)
        if key == "review" and val:
            val = censor_game_name(val, meta.get("name") or "")
        out[key] = val
    return out


def _compare(guess_meta: dict, target_meta: dict) -> dict:
    """Карточка сравнения Wordle: жанры/метки с ✓, числа со стрелками.

    Логика со скриншота: у обеих игр перечислены жанры и метки, совпавшие
    помечены ✓; числовые поля (год) — значение догадки + ↑/↓ относительно
    загаданной. Загаданная НЕ раскрывается, пока игра не закончена.
    """
    g_genres = set(guess_meta.get("genres") or [])
    t_genres = set(target_meta.get("genres") or [])
    g_tags = set(guess_meta.get("tags") or [])
    t_tags = set(target_meta.get("tags") or [])
    genre_hits = g_genres & t_genres
    tag_hits = g_tags & t_tags
    def _arrow(guess_v, target_v):
        if guess_v is None or target_v is None:
            return None
        return "↑" if int(guess_v) > int(target_v) else ("↓" if int(guess_v) < int(target_v) else "=")
    return {
        "genres": sorted(g_genres, key=lambda g: (g not in genre_hits, g)),
        "genres_hit": sorted(genre_hits),
        "tags": sorted(g_tags, key=lambda g: (g not in tag_hits, g))[:12],
        "tags_hit": sorted(tag_hits),
        "developer": guess_meta.get("developer"),
        "publisher": guess_meta.get("publisher"),
        "country": guess_meta.get("country"),
        "year": guess_meta.get("year"),
        "year_arrow": _arrow(guess_meta.get("year"), target_meta.get("year")),
    }


def _norm_name(s: str) -> str:
    """Нормализация имени для сравнения: lower, без пунктуации/артиклей."""
    s = (s or "").lower().strip()
    s = re.sub(r"[^\w\s]", " ", s)
    s = re.sub(r"\s+", " ", s)
    drop = ("the ", "a ")
    for d in drop:
        if s.startswith(d):
            s = s[len(d):]
    return s.strip()


async def guess_answer(guild_id: int, user_discord_id: int, round_id: int,
                       appid: int) -> dict:
    """Попытка угадать: сравнить догадку с загаданной, открыть подсказки.

    Догадка — appid игры из автодополнения (фронт отправляет appid).
    Совпадение по нормализованному имени (поймать алиасы вроде CS2).
    """
    await ensure_games_tables(guild_id)
    t_rounds = _guild.guild_table(guild_id, "games_guess_rounds")
    t_guesses = _guild.guild_table(guild_id, "games_guess_guesses")
    async with _connect() as conn:
        async with conn.execute(
            f"SELECT appid, status, attempts FROM {t_rounds} "
            f"WHERE id = ? AND user_discord_id = ?",
            (int(round_id), int(user_discord_id))) as cur:
            row = await cur.fetchone()
    if not row or row[1] != "active":
        return {"error": "round_not_active"}
    target_appid, attempts = int(row[0]), int(row[2])
    if attempts >= GUESS_MAX_ATTEMPTS:
        return {"error": "no_attempts"}
    target_meta = await game_meta(target_appid)
    guess_meta = await game_meta(appid)
    if not target_meta or not guess_meta:
        return {"error": "meta_missing"}
    attempts += 1
    correct = _norm_name(guess_meta["name"]) == _norm_name(target_meta["name"])
    won = correct
    finished = won or attempts >= GUESS_MAX_ATTEMPTS
    async with _connect() as conn:
        await conn.execute(
            f"INSERT INTO {t_guesses} (round_id, appid, correct, attempt_no, created_at) "
            f"VALUES (?, ?, ?, ?, ?)",
            (int(round_id), int(appid), 1 if correct else 0, attempts, _now()))
        if finished:
            await conn.execute(
                f"UPDATE {t_rounds} SET status = ?, attempts = ?, "
                f"finished_at = ? WHERE id = ?",
                ("won" if won else "lost", attempts, _now(), int(round_id)))
        else:
            await conn.execute(
                f"UPDATE {t_rounds} SET attempts = ? WHERE id = ?",
                (attempts, int(round_id)))
        await conn.commit()
    card = _compare(guess_meta, target_meta)
    hints = _hints_for_attempt(attempts + (1 if not finished else 0))
    state = {
        "round_id": int(round_id),
        "attempts": attempts,
        "max_attempts": GUESS_MAX_ATTEMPTS,
        "correct": correct,
        "finished": finished,
        "won": won,
        "card": card,
        "guess_name": guess_meta["name"],
        "hints": _public_hints(target_meta, hints),
        "hints_level": hints,
    }
    if won:
        import db
        reward = guess_reward(attempts)
        await db.g_honey_grant(guild_id, user_discord_id, reward,
                               reason=f"games_guess_won x{GUESS_MULTS[attempts-1]}")
        state["reward"] = reward
        state["multiplier"] = GUESS_MULTS[attempts - 1]
        state["target_name"] = target_meta["name"]
    if finished and not won:
        state["target_name"] = target_meta["name"]
    return state


async def _guess_played_today(guild_id: int, user_discord_id: int) -> int:
    """Сколько игр (раундов) начато сегодня — для антифарма."""
    t = _guild.guild_table(guild_id, "games_guess_rounds")
    since = f"{_today_key()}T00:00:00"
    async with _connect() as conn:
        async with conn.execute(
            f"SELECT COUNT(*) FROM {t} WHERE user_discord_id = ? "
            f"AND started_at >= ?",
            (int(user_discord_id), since)) as cur:
            return int((await cur.fetchone())[0])


async def guess_state(guild_id: int, user_discord_id: int, round_id: int) -> dict:
    """Текущее состояние раунда (для перезагрузки страницы)."""
    await ensure_games_tables(guild_id)
    t = _guild.guild_table(guild_id, "games_guess_rounds")
    async with _connect() as conn:
        async with conn.execute(
            f"SELECT appid, status, attempts FROM {t} "
            f"WHERE id = ? AND user_discord_id = ?",
            (int(round_id), int(user_discord_id))) as cur:
            row = await cur.fetchone()
    if not row:
        return {"error": "round_not_found"}
    target_appid, status, attempts = int(row[0]), row[1], int(row[2])
    meta = await game_meta(target_appid)
    if not meta:
        return {"error": "meta_missing"}
    finished = status != "active"
    # v3.20.0: подсказки = уровень следующей попытки (как в guess_answer) —
    # единая логика до/после перезагрузки страницы
    hints = _hints_for_attempt(min(attempts + 1, GUESS_MAX_ATTEMPTS)
                               if not finished else GUESS_MAX_ATTEMPTS)
    state = {
        "round_id": int(round_id),
        "attempts": attempts,
        "max_attempts": GUESS_MAX_ATTEMPTS,
        "finished": finished,
        "won": status == "won",
        "hints": _public_hints(meta, hints),
        "hints_level": hints,
        "remaining_today": GUESS_DAILY_LIMIT - await _guess_played_today(guild_id, user_discord_id),
    }
    if finished:
        state["target_name"] = meta["name"]
    return state


async def guess_active_round(guild_id: int, user_discord_id: int) -> dict | None:
    """Активный (незаконченный) раунд юзера — продолжить после перезагрузки."""
    await ensure_games_tables(guild_id)
    t = _guild.guild_table(guild_id, "games_guess_rounds")
    async with _connect() as conn:
        async with conn.execute(
            f"SELECT id FROM {t} WHERE user_discord_id = ? AND status = 'active' "
            f"ORDER BY id DESC LIMIT 1",
            (int(user_discord_id),)) as cur:
            row = await cur.fetchone()
    if not row:
        return None
    return await guess_state(guild_id, user_discord_id, int(row[0]))


# ============================================================
# «Морской бой» — доска 10×10, победа +100 мёда
# ============================================================

# v3.20.9: клетки в выстрелах хранятся списками [r,c] (контракт БД/фронта),
# но все проверки идут через хеш-наборы "r:c" — O(1) вместо O(n) на каждый
# `in shots` (раньше каждый выстрел перебирал список выстрелов целиком).


def _cell_set(cells: list[list[int]] | list[dict]) -> set[str]:
    """[r,c]-списки (или {r,c}-словари) → хеш-набор "r:c" для быстрых проверок."""
    out = set()
    for cell in cells:
        if isinstance(cell, dict):
            out.add(f"{cell['r']}:{cell['c']}")
        else:
            out.add(f"{cell[0]}:{cell[1]}")
    return out


def _ship_cells(ship: list[dict] | list[list[int]]) -> list[list[int]]:
    """Нормализовать клетки корабля к [[r,c], ...] (БД хранит оба формата)."""
    return [[c["r"], c["c"]] if isinstance(c, dict) else [int(c[0]), int(c[1])]
            for c in ship]


def _random_fleet() -> dict:
    """Расставить корабли SEABATTLE_SHIPS случайно (без пересечений).

    Классическая раскладка: 1×4, 2×3, 3×2, 4×1. Вокруг корабля — охранная
    зона (диагонали/бока), как в настольных правилах.
    """
    occupied: set[tuple[int, int]] = set()
    ships: list[list[dict]] = []
    for size in SEABATTLE_SHIPS:
        placed = False
        for _ in range(400):
            horizontal = random.random() < 0.5
            r = random.randint(0, SEABATTLE_BOARD - (1 if horizontal else size))
            c = random.randint(0, SEABATTLE_BOARD - (size if horizontal else 1))
            cells = []
            for i in range(size):
                rr = r + (0 if horizontal else i)
                cc = c + (i if horizontal else 0)
                # охранная зона: 3×3 вокруг клетки не должна пересекать корабли
                if any((rr + dr, cc + dc) in occupied
                       for dr in (-1, 0, 1) for dc in (-1, 0, 1)):
                    cells = []
                    break
                cells.append({"r": rr, "c": cc})
            if len(cells) == size:
                ships.append(cells)
                occupied.update((cell["r"], cell["c"]) for cell in cells)
                placed = True
                break
        if not placed:
            return _random_fleet()  # практически недостижимо — рекурсивный ретрай
    return {"ships": ships}


def _fire(board_ships: list[list[dict]], shots: list[list[int]], r: int, c: int) -> dict:
    """Выстрел по полю: miss | hit | sunk.

    Ходы: игрок стреляет, бот отвечает случайно; игра заканчивается при
    потоплении всех кораблей одной из сторон. «Продолжение хода при
    попадании» намеренно нет — упрощение сцены (см. sb_pvp для PVP).
    """
    shot_key = f"{r}:{c}"
    for ship in board_ships:
        if not any(f"{cell['r']}:{cell['c']}" == shot_key for cell in ship):
            continue
        # потоплен ли весь корабль: текущий выстрел уже в списке shots
        all_shot = all(
            f"{cell['r']}:{cell['c']}" in _cell_set(shots) or
            (cell["r"] == r and cell["c"] == c)
            for cell in ship)
        return {"result": "sunk" if all_shot else "hit"}
    return {"result": "miss"}


def sb_state_from_row(row: dict) -> dict:
    """Развернуть состояние игры из БД (JSON) для фронтенда.

    v3.20.0: принимает ТОЛЬКО сырые строки БД (все JSON-поля — str).
    Своя раскладка видна всегда (бот стреляет случайно — она не секрет);
    корабли БОТА не отдаются до конца игры: фронт получает только
    раненые клетки и ПОЛНЫЕ силуэты потопленных (v3.20.3, v3.20.9).
    """
    def _loads(v, default):
        if isinstance(v, str):
            try:
                return json.loads(v)
            except Exception:
                return default
        return v if v is not None else default

    player = _loads(row.get("player_board"), {"ships": []})
    enemy = _loads(row.get("enemy_board"), {"ships": []})
    player_shots = _loads(row.get("player_shots"), [])
    enemy_shots = _loads(row.get("enemy_shots"), [])
    hit_cells = _loads(row.get("hit_cells"), [])
    return _sb_view(player, enemy, player_shots, enemy_shots, hit_cells, row)


def _sb_view(player: dict, enemy: dict, player_shots: list, enemy_shots: list,
             hit_cells: list, row: dict) -> dict:
    """Общая сборка состояния: деление кораблей по состоянию (живой/ранен/
    потоплен) — единая точка для sb_state_from_row и sb_fire (раньше этот
    код дублировался и по-разному считал enemy_ships_left)."""
    my_shots_set = _cell_set(player_shots)
    enemy_shots_set = _cell_set(enemy_shots)
    # v3.20.3: корабли бота по состоянию — sunk (все клетки обстреляны) →
    # фронт рисует полный силуэт; wounded → крест-попадания; целый — невидим
    sunk_ships, wounded_cells, enemy_left = [], [], 0
    for ship in enemy.get("ships", []):
        cells = _ship_cells(ship)
        if all(f"{r}:{c}" in my_shots_set for r, c in cells):
            sunk_ships.append(cells)
        else:
            enemy_left += 1
            wounded_cells += [cell for cell in cells if f"{cell[0]}:{cell[1]}" in my_shots_set]
    # своё поле: то же деление для подсветки потопленных у себя
    my_sunk_ships, my_wounded_cells, player_left = [], [], 0
    for ship in player.get("ships", []):
        cells = _ship_cells(ship)
        if all(f"{r}:{c}" in enemy_shots_set for r, c in cells):
            my_sunk_ships.append(cells)
        else:
            player_left += 1
            my_wounded_cells += [cell for cell in cells if f"{cell[0]}:{cell[1]}" in enemy_shots_set]
    return {
        "game_id": row["id"],
        "status": row["status"],
        # v3.20.0: своё поле видно всегда (раскладка не секрет — бот
        # стреляет случайно); корабли БОТА не отдаются до конца игры.
        "player_board": player,
        "enemy_ships_left": enemy_left,
        "player_ships_left": player_left,
        "player_shots": player_shots,
        "enemy_shots": enemy_shots,
        "hit_cells": hit_cells,
        # v3.20.3: данные для рендера (сильвуэты и попадания)
        "sunk_ships": sunk_ships,          # потопленные корабли БОТА (полные клетки)
        "wounded_cells": wounded_cells,    # раненые клетки кораблей бота
        "my_sunk_ships": my_sunk_ships,    # мои потопленные целиком
        "my_wounded_cells": my_wounded_cells,  # мои раненые клетки
        "remaining_today": None,  # заполняется роутом
    }


async def sb_start(guild_id: int, user_discord_id: int) -> dict:
    """Новая игра морского боя. Лимит — 5 в день (UI: «Осталось игр сегодня»)."""
    await ensure_games_tables(guild_id)
    if await _sb_played_today(guild_id, user_discord_id) >= SEABATTLE_DAILY_LIMIT:
        return {"error": "daily_limit", "remaining_today": 0}
    t = _guild.guild_table(guild_id, "games_seabattle")
    player_board = _random_fleet()
    enemy_board = _random_fleet()
    async with _connect() as conn:
        cur = await conn.execute(
            f"INSERT INTO {t} (user_discord_id, status, player_board, enemy_board, "
            f"player_shots, enemy_shots, hit_cells, started_at) "
            f"VALUES (?, 'active', ?, ?, '[]', '[]', '[]', ?)",
            (int(user_discord_id),
             json.dumps(player_board), json.dumps(enemy_board), _now()))
        await conn.commit()
        game_id = cur.lastrowid
    return await sb_state(guild_id, user_discord_id, int(game_id))


async def _sb_played_today(guild_id: int, user_discord_id: int) -> int:
    t = _guild.guild_table(guild_id, "games_seabattle")
    since = f"{_today_key()}T00:00:00"
    async with _connect() as conn:
        async with conn.execute(
            f"SELECT COUNT(*) FROM {t} WHERE user_discord_id = ? AND started_at >= ?",
            (int(user_discord_id), since)) as cur:
            return int((await cur.fetchone())[0])


async def sb_state(guild_id: int, user_discord_id: int, game_id: int) -> dict:
    """Состояние игры (для перезагрузки)."""
    # v3.20.2: закрыть зависшие партии игрока до чтения состояния
    await sb_surrender_stale_games(guild_id, user_discord_id)
    t = _guild.guild_table(guild_id, "games_seabattle")
    async with _connect() as conn:
        async with conn.execute(
            f"SELECT * FROM {t} WHERE id = ? AND user_discord_id = ?",
            (int(game_id), int(user_discord_id))) as cur:
            row = await cur.fetchone()
            cols = [d[0] for d in cur.description]
    if not row:
        return {"error": "game_not_found"}
    d = dict(zip(cols, row))
    state = sb_state_from_row(d)
    state["remaining_today"] = SEABATTLE_DAILY_LIMIT - await _sb_played_today(
        guild_id, user_discord_id)
    return state


async def sb_active_game(guild_id: int, user_discord_id: int) -> dict | None:
    await ensure_games_tables(guild_id)
    t = _guild.guild_table(guild_id, "games_seabattle")
    async with _connect() as conn:
        async with conn.execute(
            f"SELECT id FROM {t} WHERE user_discord_id = ? AND status = 'active' "
            f"ORDER BY id DESC LIMIT 1", (int(user_discord_id),)) as cur:
            row = await cur.fetchone()
    if not row:
        return None
    return await sb_state(guild_id, user_discord_id, int(row[0]))


async def sb_fire(guild_id: int, user_discord_id: int, game_id: int,
                  r: int, c: int) -> dict:
    """Выстрел игрока + ответный ход бота. Победа = +100 мёда (без множителей).

    Выстрел в уже обстрелянную клетку — ошибка (фронт не должен давать).
    Бот стреляет случайно по необстрелянным клеткам игрока.
    """
    await ensure_games_tables(guild_id)
    # v3.20.2: анти-зависание — просроченные партии против бота закрываются
    # сдачей (мёд не начисляется) ДО любых операций с ними.
    await sb_surrender_stale_games(guild_id, user_discord_id)
    t = _guild.guild_table(guild_id, "games_seabattle")
    async with _connect() as conn:
        async with conn.execute(
            f"SELECT * FROM {t} WHERE id = ? AND user_discord_id = ?",
            (int(game_id), int(user_discord_id))) as cur:
            row = await cur.fetchone()
            cols = [d[0] for d in cur.description]
    if not row:
        return {"error": "game_not_found"}
    d = dict(zip(cols, row))
    if d["status"] != "active":
        return {"error": "game_not_active"}
    r, c = int(r), int(c)
    if not (0 <= r < SEABATTLE_BOARD and 0 <= c < SEABATTLE_BOARD):
        return {"error": "out_of_range"}
    player_shots = json.loads(d["player_shots"])
    enemy_shots = json.loads(d["enemy_shots"])
    enemy_board = json.loads(d["enemy_board"])
    player_board = json.loads(d["player_board"])
    if [r, c] in player_shots:
        return {"error": "already_shot"}

    # выстрел игрока
    player_shots.append([r, c])
    shot_res = _fire(enemy_board["ships"], player_shots, r, c)["result"]
    # v3.20.0: hit_cells — попадания игрока по кораблям бота (для рендера
    # hit/sunk после перезагрузки: раскладка бота из state не отдаётся)
    try:
        hit_cells = json.loads(d.get("hit_cells") or "[]")
    except Exception:
        hit_cells = []
    if shot_res in ("hit", "sunk") and [r, c] not in hit_cells:
        hit_cells.append([r, c])
    # все корабли бота потоплены? (v3.20.9: хеш-набор — O(1) на клетку)
    player_shot_set = _cell_set(player_shots)
    enemy_alive = sum(
        1 for ship in enemy_board["ships"]
        if not all(f"{cell['r']}:{cell['c']}" in player_shot_set for cell in ship))
    bot_res = None
    if enemy_alive > 0:
        # ход бота — случайная необстрелянная клетка
        shot_set = _cell_set(enemy_shots)
        free_cells = [[rr, cc] for rr in range(SEABATTLE_BOARD)
                      for cc in range(SEABATTLE_BOARD)
                      if f"{rr}:{cc}" not in shot_set]
        if free_cells:
            bot_shot = random.choice(free_cells)
            enemy_shots.append(bot_shot)
            bot_res = _fire(player_board["ships"], enemy_shots,
                            bot_shot[0], bot_shot[1])["result"]
    enemy_shot_set = _cell_set(enemy_shots)
    player_alive = sum(
        1 for ship in player_board["ships"]
        if not all(f"{cell['r']}:{cell['c']}" in enemy_shot_set for cell in ship))
    status = "active"
    reward = 0
    if enemy_alive == 0:
        status = "won"
        reward = SEABATTLE_WIN_REWARD
    elif player_alive == 0:
        status = "lost"
    async with _connect() as conn:
        await conn.execute(
            f"UPDATE {t} SET status = ?, player_shots = ?, enemy_shots = ?, "
            f"hit_cells = ?, finished_at = ? WHERE id = ?",
            (status, json.dumps(player_shots), json.dumps(enemy_shots),
             json.dumps(hit_cells),
             _now() if status != "active" else None, int(game_id)))
        await conn.commit()
    if status == "won":
        import db
        await db.g_honey_grant(guild_id, user_discord_id, reward,
                               reason="seabattle_won")
    # v3.20.9: сборка состояния через общий _sb_view (раньше дублировала
    # логику sb_state_from_row и могла разойтись с ней)
    state = _sb_view(player_board, enemy_board, player_shots, enemy_shots,
                     hit_cells, {"id": int(game_id), "status": status})
    state["shot"] = shot_res
    state["bot_shot"] = bot_res
    state["reward"] = reward
    state["remaining_today"] = SEABATTLE_DAILY_LIMIT - await _sb_played_today(
        guild_id, user_discord_id)
    return state


# ============================================================
# v3.20.2: анти-зависание «Морского боя» (против бота)
# ============================================================

SB_STALE_GAME_HOURS = 48  # партия без завершения дольше этого — сдаётся


async def sb_surrender_stale_games(guild_id: int, user_discord_id: int) -> int:
    """Закрыть зависшие партии юзера (started_at старше 48ч, status active).

    Партия помечается 'lost' (сдача), мёд не начисляется — закрывает
    сценарий «начал игру, ушёл, партия висит в active и держит
    sb_active_game навсегда». Возвращает число закрытых партий.
    """
    t = _guild.guild_table(guild_id, "games_seabattle")
    cutoff = f"{(datetime.utcnow() - timedelta(hours=SB_STALE_GAME_HOURS)).isoformat()}"
    async with _connect() as conn:
        cur = await conn.execute(
            f"UPDATE {t} SET status = 'lost', finished_at = ? "
            f"WHERE user_discord_id = ? AND status = 'active' AND started_at < ?",
            (_now(), int(user_discord_id), cutoff))
        await conn.commit()
        return cur.rowcount
