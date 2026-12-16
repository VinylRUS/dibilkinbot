"""v3.20.4: публичный API v1 (Bearer-токены) — токены + эндпоинты + профиль UI.

Покрывает:
- api_tokens: формат dib_xxx_xxx, хэш вместо токена в БД, лимит 10,
  отзыв, scopes, rate-limit 60/мин;
- роуты профиля: создание/список/отзыв (только свои токены);
- /api/v1/*: me, honey/balance (только свой), movienight/start,
  backlog, wishlist, quotes — с проверкой 401/403/429 и scope-гранулярности.
"""
from __future__ import annotations

import json
import time

import pytest

from conftest import TEST_GUILD_ID, TEST_ADMIN_DISCORD_ID, run_async


# ---------------------------------------------------------------------------
# api_tokens: генерация и хранилище
# ---------------------------------------------------------------------------

def test_token_format():
    """Формат dib_<20 символов>_<20 символов>, алфавит без 0/O/1/l/I."""
    import api_tokens
    token, token_hash, suffix = api_tokens.generate_token()
    parts = token.split("_")
    assert parts[0] == "dib"
    assert len(parts) == 3
    assert len(parts[1]) == 20 and len(parts[2]) == 20
    alphabet = api_tokens._ALPHABET
    assert all(c in alphabet for c in parts[1] + parts[2])
    assert not any(c in "0O1lI" for c in parts[1] + parts[2])
    assert suffix == parts[2][-4:]
    # хэш стабильный и отличается от токена
    assert token_hash == api_tokens.hash_token(token)
    assert token_hash != token
    # два токена не совпадают
    t2, _, _ = api_tokens.generate_token()
    assert t2 != token


def test_scopes_registry():
    """Реестр scope'ов: все заявленные фичи имеют свой scope (расширяемость)."""
    import api_tokens
    for scope in ("honey:balance", "movienight:manage", "movienight:backlog",
                  "movienight:wishlist", "quotes:add"):
        assert scope in api_tokens.SCOPES
    # новые scopes по умолчанию включены в токен
    assert set(api_tokens.DEFAULT_SCOPES) == set(api_tokens.SCOPES.keys())


def test_create_list_revoke_token():
    """Жизненный цикл: create (максимум 10) → list (без токена!) → revoke."""
    import api_tokens

    async def scenario():
        await api_tokens.ensure_table()
        uid = TEST_ADMIN_DISCORD_ID + 500  # отдельный юзер, не мешаем другим тестам
        # чистим хвосты прошлых прогонов
        import aiosqlite
        from config import settings
        async with aiosqlite.connect(settings.database_path) as conn:
            await conn.execute("DELETE FROM api_tokens WHERE discord_id = ?", (uid,))
            await conn.commit()

        created = []
        for i in range(10):
            t = await api_tokens.create_token(uid, f"Виджет {i}", list(api_tokens.DEFAULT_SCOPES))
            assert t is not None, f"токен {i} должен создаться"
            created.append(t)
        # 11-й — лимит
        assert await api_tokens.create_token(uid, "Лишний", []) is None

        # список: БЕЗ самих токенов, только suffix
        tokens = await api_tokens.list_tokens(uid)
        assert len(tokens) == 10
        assert all("token" not in t and t.get("suffix") for t in tokens)
        assert all(set(t["scopes"]) == set(api_tokens.DEFAULT_SCOPES) for t in tokens)

        # отзыв своего
        assert await api_tokens.revoke_token(uid, created[0]["id"]) is True
        # повторный отзыв — уже нечего отзывать
        assert await api_tokens.revoke_token(uid, created[0]["id"]) is False
        # отзыв ЧУЖОГО — False
        assert await api_tokens.revoke_token(uid + 1, created[1]["id"]) is False
        # отозванный исчез из списка, лимит освободился
        tokens = await api_tokens.list_tokens(uid)
        assert len(tokens) == 9
        assert await api_tokens.create_token(uid, "Новый после отзыва", []) is not None

        # unknown scope отбрасывается; пустой scopes → дефолтные
        # (перед этим освобождаем слот — лимит 10 уже заполнен)
        assert await api_tokens.revoke_token(uid, created[2]["id"]) is True
        t2 = await api_tokens.create_token(uid, "Фильтр scopes", ["hacker:all"])
        assert t2["scopes"] == list(api_tokens.DEFAULT_SCOPES)

        # уборка
        async with aiosqlite.connect(settings.database_path) as conn:
            await conn.execute("DELETE FROM api_tokens WHERE discord_id = ?", (uid,))
            await conn.commit()

    run_async(scenario())


def test_authenticate_invalid_and_rate_limit():
    """401 на мусор, 401 на отозванный, 429 на 61-й запрос в минуту."""
    import api_tokens

    async def scenario():
        await api_tokens.ensure_table()
        # rate-limit кеш чистим (окна между тестами)
        api_tokens._rate.clear()
        uid = TEST_ADMIN_DISCORD_ID + 501

        # мусор
        r = await api_tokens.authenticate("nope", "honey:balance")
        assert r["error"] == "invalid_token" and r["status"] == 401
        r = await api_tokens.authenticate("dib_fake_fake", "honey:balance")
        assert r["error"] == "invalid_token" and r["status"] == 401

        # валидный (юзер должен существовать в users — токен без аккаунта мёртв)
        import db as db_mod
        await db_mod.upsert_user(uid, username="rate-tester", display_name="Rate Tester")
        created = await api_tokens.create_token(uid, "rate test", ["honey:balance"])
        assert created is not None
        r = await api_tokens.authenticate(created["token"], "honey:balance")
        assert "error" not in r and r["discord_id"] == uid
        # токен без нужного scope
        r = await api_tokens.authenticate(created["token"], "quotes:add")
        assert r["error"] == "insufficient_scope" and r["status"] == 403

        # rate-limit: 60 ок, 61-й — 429
        api_tokens._rate.clear()
        for i in range(60):
            r = await api_tokens.authenticate(created["token"], "honey:balance")
            assert "error" not in r
        r = await api_tokens.authenticate(created["token"], "honey:balance")
        assert r["error"] == "rate_limited" and r["status"] == 429

        # отзыв → 401
        assert await api_tokens.revoke_token(uid, created["id"]) is True
        api_tokens._rate.clear()
        r = await api_tokens.authenticate(created["token"], "honey:balance")
        assert r["error"] == "invalid_token" and r["status"] == 401

        # уборка
        import aiosqlite
        from config import settings
        async with aiosqlite.connect(settings.database_path) as conn:
            await conn.execute("DELETE FROM api_tokens WHERE discord_id = ?", (uid,))
            await conn.commit()

    run_async(scenario())


# ---------------------------------------------------------------------------
# Роуты профиля (сессионная cookie)
# ---------------------------------------------------------------------------

def test_profile_tokens_routes(client):
    """Создание/список/отзыв токена через профиль; в списке НЕТ самих токенов."""
    r = client.post("/api/profile/tokens", data={"name": "Haze виджет", "scopes": json.dumps(["honey:balance"])})
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] and data["token"].startswith("dib_")
    token_value = data["token"]
    token_id = data["id"]

    # список — токен не светится
    r = client.get("/api/profile/tokens")
    tokens = r.json()["tokens"]
    assert any(t["id"] == token_id for t in tokens)
    assert all("token" not in t for t in tokens)
    mine = [t for t in tokens if t["id"] == token_id][0]
    assert mine["name"] == "Haze виджет"
    assert mine["scopes"] == ["honey:balance"]

    # отзыв
    r = client.post("/api/profile/tokens/revoke", data={"id": token_id})
    assert r.status_code == 200 and r.json()["ok"]
    # повторный отзыв — 404
    r = client.post("/api/profile/tokens/revoke", data={"id": token_id})
    assert r.status_code == 404
    # отозванный не работает в API
    r = client.get("/api/v1/me", headers={"Authorization": f"Bearer {token_value}"})
    assert r.status_code == 401


def test_profile_page_shows_api_section(client):
    """Страница /profile рендерит секцию «Внешние API» со списком scope'ов."""
    r = client.get("/profile")
    assert r.status_code == 200
    assert "Внешние API" in r.text
    assert "honey:balance" in r.text
    assert "api-token-name" in r.text


# ---------------------------------------------------------------------------
# /api/v1/* эндпоинты
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Изоляция мёда (v3.20.4): баланс мёда в панели ПРОИЗВОДНЫЙ от счётчиков
# (g_honey_breakdown: цитаты×2, бэклог×N, рейтинги×N, ачивки×N + леджер).
# Наши тесты создают цитаты/бэклог/вишлист от имени админа → чужие тесты
# (test_bets_v318*) с точными балансами падают. Чистим за собой.
# ---------------------------------------------------------------------------

def _purge_entities(titles_quotes, titles_backlog, titles_watchlist):
    """Удалить созданные нами строки напрямую из guild-таблиц."""
    import aiosqlite
    from config import settings
    from guild import guild_table
    gid = TEST_GUILD_ID

    async def purge():
        async with aiosqlite.connect(settings.database_path) as conn:
            for t in titles_quotes:
                await conn.execute(
                    f"DELETE FROM {guild_table(gid, 'quotes')} WHERE text = ?", (t,))
            for t in titles_backlog:
                await conn.execute(
                    f"DELETE FROM {guild_table(gid, 'watched')} WHERE title = ?", (t,))
            for t in titles_watchlist:
                await conn.execute(
                    f"DELETE FROM {guild_table(gid, 'watchlist')} WHERE title = ?", (t,))
            await conn.commit()
    run_async(purge())


def _make_token(scopes):
    import api_tokens
    async def _make():
        await api_tokens.ensure_table()
        return await api_tokens.create_token(TEST_ADMIN_DISCORD_ID, "тест", scopes)
    return run_async(_make())


@pytest.fixture()
def full_token():
    t = _make_token(list(__import__("api_tokens").DEFAULT_SCOPES))
    yield t
    run_async(__import__("api_tokens").revoke_token(TEST_ADMIN_DISCORD_ID, t["id"]))


def _auth(t):
    return {"Authorization": f"Bearer {t['token']}"}


def test_v1_me_and_honey_balance(client, full_token):
    """/me отвечает владельцем; /honey/balance — только СВОЙ баланс."""
    r = client.get("/api/v1/me", headers=_auth(full_token))
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] and data["discord_id"] == str(TEST_ADMIN_DISCORD_ID)
    assert data["guild_id"] == str(TEST_GUILD_ID)

    r = client.get("/api/v1/honey/balance", headers=_auth(full_token))
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] and "balance" in data and isinstance(data["balance"], int)
    # чужой баланс получить НЕЛЬЗЯ — эндпоинта с user_id просто нет
    r2 = client.get("/api/v1/honey/balance?user_id=123", headers=_auth(full_token))
    assert r2.json()["balance"] == data["balance"], "query-параметр игнорируется"


def test_v1_no_auth_401(client):
    """Без токена и с кривым заголовком — 401."""
    r = client.get("/api/v1/me")
    assert r.status_code == 401
    r = client.get("/api/v1/me", headers={"Authorization": "Basic abc"})
    assert r.status_code == 401
    r = client.get("/api/v1/honey/balance", headers={"Authorization": "Bearer wrong_token"})
    assert r.status_code == 401


def test_v1_scope_granularity(client):
    """Токен только с honey:balance не может запускать сбор и добавлять цитаты."""
    t = _make_token(["honey:balance"])
    try:
        r = client.post("/api/v1/movienight/start", headers=_auth(t),
                        data={"max_per_user": "5", "mode": "wheel"})
        assert r.status_code == 403
        r = client.post("/api/v1/quotes", headers=_auth(t),
                        data={"author": "Кто", "text": "Что"})
        assert r.status_code == 403
        # а баланс — может
        r = client.get("/api/v1/honey/balance", headers=_auth(t))
        assert r.status_code == 200
    finally:
        run_async(__import__("api_tokens").revoke_token(TEST_ADMIN_DISCORD_ID, t["id"]))


def test_v1_movienight_backlog_and_wishlist(client, full_token):
    """Бэклог и вишлист: 200/409-дубликаты, запись реально появляется в БД.

    ВАЖНО: чистим за собой (finally) — баланс мёда производный от счётчиков,
    бэклог-фильмы дают +мёд их добавившему (см. g_honey_breakdown).
    """
    import aiosqlite
    from config import settings
    from guild import guild_table

    title_backlog = f"API-бэклог {time.time_ns() % 1000000}"
    title_wish = f"API-вишлист {time.time_ns() % 1000000}"
    try:
        r = client.post("/api/v1/movienight/backlog", headers=_auth(full_token),
                        data={"title": title_backlog})
        assert r.status_code == 200 and r.json()["ok"]
        # дубликат — 409
        r = client.post("/api/v1/movienight/backlog", headers=_auth(full_token),
                        data={"title": title_backlog})
        assert r.status_code == 409
        # пустой title — 400
        r = client.post("/api/v1/movienight/backlog", headers=_auth(full_token),
                        data={"title": "  "})
        assert r.status_code == 400

        r = client.post("/api/v1/movienight/wishlist", headers=_auth(full_token),
                        data={"title": title_wish})
        assert r.status_code == 200 and r.json()["ok"]
        # повторно себе — 409 already_yours
        r = client.post("/api/v1/movienight/wishlist", headers=_auth(full_token),
                        data={"title": title_wish})
        assert r.status_code == 409

        # данные реально в guild-таблицах
        async def check():
            async with aiosqlite.connect(settings.database_path) as conn:
                async with conn.execute(
                    f"SELECT COUNT(*) FROM {guild_table(TEST_GUILD_ID, 'watched')} "
                    f"WHERE title = ?", (title_backlog,)) as cur:
                    backlog_cnt = (await cur.fetchone())[0]
                async with conn.execute(
                    f"SELECT COUNT(*) FROM {guild_table(TEST_GUILD_ID, 'watchlist')} "
                    f"WHERE title = ?", (title_wish,)) as cur:
                    wl_cnt = (await cur.fetchone())[0]
            return backlog_cnt, wl_cnt
        backlog_cnt, wl_cnt = run_async(check())
        assert backlog_cnt == 1
        assert wl_cnt == 1
    finally:
        _purge_entities([], [title_backlog], [title_wish])


def test_v1_quotes(client, full_token):
    """Цитата создаётся; без author/text — 400. За собой чистим (мёд!)."""
    import aiosqlite
    from config import settings
    from guild import guild_table
    text = f"API-цитата {time.time_ns() % 1000000}"
    try:
        r = client.post("/api/v1/quotes", headers=_auth(full_token),
                        data={"author": "Тестер", "text": text})
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] and data["id"]

        r = client.post("/api/v1/quotes", headers=_auth(full_token),
                        data={"author": "", "text": text})
        assert r.status_code == 400
        r = client.post("/api/v1/quotes", headers=_auth(full_token),
                        data={"author": "X", "text": ""})
        assert r.status_code == 400

        # запись в БД
        async def check():
            async with aiosqlite.connect(settings.database_path) as conn:
                async with conn.execute(
                    f"SELECT text FROM {guild_table(TEST_GUILD_ID, 'quotes')} "
                    f"WHERE id = ?", (data["id"],)) as cur:
                    row = await cur.fetchone()
            return row
        row = run_async(check())
        assert row and row[0] == text
    finally:
        _purge_entities([text], [], [])


def test_v1_movienight_start(client, full_token):
    """Запуск сбора: 200, лимиты клампятся, активный сбор не дублируется."""
    # чистим активные сборы тестовой гильдии
    import aiosqlite
    from config import settings
    from guild import guild_table

    async def purge():
        async with aiosqlite.connect(settings.database_path) as conn:
            await conn.execute(
                f"DELETE FROM {guild_table(TEST_GUILD_ID, 'collections')}")
            await conn.commit()
    run_async(purge())

    r = client.post("/api/v1/movienight/start", headers=_auth(full_token),
                    data={"max_per_user": "99", "mode": "hack"})
    assert r.status_code == 200
    data = r.json()
    assert data["ok"]
    assert data["max_per_user"] == 10, "клампится сверху до 10"
    assert data["mode"] == "wheel", "неизвестный mode → wheel"
    # повторный запуск — возвращает ТОТ ЖЕ активный сбор (идемпотентность)
    r2 = client.post("/api/v1/movienight/start", headers=_auth(full_token),
                     data={"max_per_user": "3", "mode": "wheel"})
    assert r2.json()["collection_id"] == data["collection_id"]

    run_async(purge())
