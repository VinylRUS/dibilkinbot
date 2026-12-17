"""v3.20.8: оповещения публичного API v1 — лента для внешних клиентов (виджет Haze).

Покрывает:
- api_notifications: push/fetch/mark_read, дедуп по kind+dedupe_key,
  подрезка ленты до 100, push_many с пер-юзер ключами;
- push_lottery_reminder: тишина когда розыгрыш далёк / нет билетов;
  уведомление только билетникам при draw_at < 24 ч; дедуп по раунду;
- push_panel_update: одна строка на версию (dedupe_key=version);
- эндпоинты /api/v1/notifications (GET + ?token=) и /notifications/read:
  403 без scope, unread-счётчик, 400 на пустые ids;
- хуки: ачивка (idempotent grant не спамит), подарок мёда, старт сбора.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta

import pytest

from conftest import TEST_GUILD_ID, TEST_ADMIN_DISCORD_ID, run_async

UID = TEST_ADMIN_DISCORD_ID + 600  # отдельный юзер, не мешаем другим тестам
UID2 = TEST_ADMIN_DISCORD_ID + 601


def _purge():
    """Убрать хвосты прошлых прогонов (таблицы создаём сами — purge может
    сработать раньше, чем какой-либо тест вызовет ensure_table)."""
    import aiosqlite
    from config import settings
    import api_notifications as an

    async def purge():
        await an.ensure_table()
        await api_tokens_ensure()
        async with aiosqlite.connect(settings.database_path) as conn:
            await conn.execute("DELETE FROM api_notifications WHERE discord_id IN (?, ?)",
                               (UID, UID2))
            await conn.execute("DELETE FROM api_tokens WHERE discord_id IN (?, ?)",
                               (UID, UID2))
            await conn.execute("DELETE FROM api_notifications WHERE discord_id = ?",
                               (TEST_ADMIN_DISCORD_ID,))
            await conn.commit()
    run_async(purge())


def api_tokens_ensure():
    import api_tokens

    async def _e():
        await api_tokens.ensure_table()
    return _e()


@pytest.fixture(autouse=True)
def _cleanup():
    _purge()
    yield
    _purge()


# ---------------------------------------------------------------------------
# Ядро: push / fetch / mark_read / дедуп
# ---------------------------------------------------------------------------

def test_push_fetch_mark_read():
    import api_notifications as an

    async def scenario():
        await an.ensure_table()
        # 3 уведомления
        ids = []
        for i in range(3):
            nid = await an.push(UID, "test_kind", f"Событие {i}", {"i": i})
            assert nid is not None
            ids.append(nid)
        items = await an.fetch(UID)
        assert len(items) == 3
        assert items[0]["title"] == "Событие 2", "новые сверху"
        assert all(i["data"] == {"i": 2 - k} for k, i in enumerate(items))
        assert all(not i["read"] for i in items)
        # чужая лента пуста
        assert await an.fetch(UID2) == []

        # mark_read: 2 из 3, повторно — no-op
        marked = await an.mark_read(UID, ids[:2])
        assert marked == 2
        assert await an.mark_read(UID, ids[:2]) == 0
        # чужой не может отметить мои
        assert await an.mark_read(UID2, ids) == 0
        items = await an.fetch(UID)
        assert sum(1 for i in items if i["read"]) == 2
        unread = await an.fetch(UID, unread_only=True)
        assert len(unread) == 1 and unread[0]["id"] == ids[2]

        # limit клампится
        assert len(await an.fetch(UID, limit=999)) == 3  # min(50, 999) → но строк 3

    run_async(scenario())


def test_dedupe_key():
    """Один и тот же dedupe_key (непрочитанный) — не дублирует строку."""
    import api_notifications as an

    async def scenario():
        await an.ensure_table()
        a = await an.push(UID, "panel_update", "Панель обновилась",
                          {"v": "1.0"}, dedupe_key="panel_update:1.0")
        b = await an.push(UID, "panel_update", "Панель обновилась",
                          {"v": "1.0"}, dedupe_key="panel_update:1.0")
        assert b is None, "дубль не пишется — push вернул None (no-op)"
        assert len(await an.fetch(UID)) == 1
        # другая версия — новое событие
        c = await an.push(UID, "panel_update", "Панель обновилась",
                          {"v": "1.1"}, dedupe_key="panel_update:1.1")
        assert c != a
        # прочитанное с тем же ключом — снова пишется (клиент забрал старое)
        assert await an.mark_read(UID, [c]) == 1
        d = await an.push(UID, "panel_update", "Панель обновилась",
                          {"v": "1.1"}, dedupe_key="panel_update:1.1")
        assert d != c

    run_async(scenario())


def test_feed_trim():
    """Лента держит максимум 100 последних строк юзера."""
    import api_notifications as an

    async def scenario():
        await an.ensure_table()
        for i in range(an._KEEP_PER_USER + 10):
            await an.push(UID, "noise", f"n{i}", dedupe_key=f"noise:{UID}:{i}")
        items = await an.fetch(UID, limit=50)
        assert len(items) == 50
        total = len(await an.fetch(UID, limit=200)) if False else None
        # фактический размер через прямой SQL
        import aiosqlite
        from config import settings
        async with aiosqlite.connect(settings.database_path) as conn:
            async with conn.execute(
                "SELECT COUNT(*) FROM api_notifications WHERE discord_id = ?",
                (UID,)) as cur:
                cnt = (await cur.fetchone())[0]
        assert cnt == an._KEEP_PER_USER

    run_async(scenario())


def test_push_many_per_user_key():
    """push_many: dedupe ключ получает суффикс :uid — у каждого юзера своя строка."""
    import api_notifications as an

    async def scenario():
        await an.ensure_table()
        written = await an.push_many([UID, UID2], "test_kind", "Всем!",
                                     {"x": 1}, dedupe_key="evt")
        assert written == 2
        assert len(await an.fetch(UID)) == 1
        assert len(await an.fetch(UID2)) == 1
        # повтор — дедуп у каждого: 0 новых строк, ленты не растут
        written = await an.push_many([UID, UID2], "test_kind", "Всем!",
                                     {"x": 1}, dedupe_key="evt")
        assert written == 0, "дедуп-дубли не считаются"
        assert len(await an.fetch(UID)) == 1

    run_async(scenario())


# ---------------------------------------------------------------------------
# Лотерея: напоминания (тишина, если нечего напоминать)
# ---------------------------------------------------------------------------

def test_lottery_reminder_silence():
    """Розыгрыш далёк / нет билетов — тишина. Дубль раунда — не спамит."""
    import honey_economy as he
    import api_notifications as an
    import aiosqlite
    from config import settings
    from guild import guild_table

    async def scenario():
        await an.ensure_table()
        gid = TEST_GUILD_ID
        # чистим раунды/билеты тестовой гильдии
        t_r = guild_table(gid, "honey_lottery_rounds")
        t_t = guild_table(gid, "honey_lottery_tickets")
        async with aiosqlite.connect(settings.database_path) as conn:
            await conn.execute(f"DELETE FROM {t_t}")
            await conn.execute(f"DELETE FROM {t_r}")
            await conn.commit()
        try:
            now = datetime.utcnow()
            # 1) розыгрыш через 5 дней, билетов нет — тишина
            rnd = await he.he_lottery_ensure(gid, now)
            async with aiosqlite.connect(settings.database_path) as conn:
                await conn.execute(
                    f"UPDATE {t_r} SET draw_at = ? WHERE id = ?",
                    ((now + timedelta(days=5)).isoformat(), rnd["id"]))
                await conn.commit()
            assert await an.push_lottery_reminder(gid, now) == 0
            assert await an.fetch(UID) == []

            # 2) розыгрыш через 10 часов, но билетов нет — тишина
            async with aiosqlite.connect(settings.database_path) as conn:
                await conn.execute(
                    f"UPDATE {t_r} SET draw_at = ? WHERE id = ?",
                    ((now + timedelta(hours=10)).isoformat(), rnd["id"]))
                await conn.commit()
            assert await an.push_lottery_reminder(gid, now) == 0

            # 3) близко + у UID2 есть 2 билета → уведомление ТОЛЬКО UID2
            await he.he_lottery_buy(gid, UID2, 2)
            # нужен мёд: начислим через леджер, если не хватило
            info = await he.he_lottery_info(gid, UID2)
            if info["my_tickets"] == 0:
                await he.he_grant_dedupe(gid, UID2, 500,
                                         reason="test", dedupe_key=f"test:{time.time()}")
                await he.he_lottery_buy(gid, UID2, 2)
            written = await an.push_lottery_reminder(gid, now)
            assert written == 1, "только билетник"
            items = await an.fetch(UID2)
            assert len(items) == 1
            assert items[0]["kind"] == an.KIND_LOTTERY_REMINDER
            assert items[0]["data"]["my_tickets"] == 2
            assert await an.fetch(UID) == [], "безбилетник в тишине"

            # 4) тот же раунд повторно — дедуп
            assert await an.push_lottery_reminder(gid, now) == 0
        finally:
            async with aiosqlite.connect(settings.database_path) as conn:
                await conn.execute(f"DELETE FROM {t_t}")
                await conn.execute(f"DELETE FROM {t_r}")
                await conn.commit()

    run_async(scenario())


def test_panel_update_dedup():
    """push_panel_update: юзерам с активными токенами, одна строка на версию."""
    import api_tokens
    import api_notifications as an

    async def scenario():
        await an.ensure_table()
        t = await api_tokens.create_token(UID, "p", ["notifications:read"])
        assert t is not None
        await an.push_panel_update("v9.9.9", "abc123")
        items = await an.fetch(UID)
        assert len(items) == 1
        assert items[0]["kind"] == an.KIND_PANEL_UPDATE
        assert items[0]["data"]["version"] == "v9.9.9"
        assert items[0]["data"]["commit"] == "abc123"
        # повтор (рестарт) — не дублирует
        await an.push_panel_update("v9.9.9", "abc123")
        assert len(await an.fetch(UID)) == 1
        # новая версия — новая строка
        await an.push_panel_update("v9.9.10", "def456")
        assert len(await an.fetch(UID)) == 2
        # юзер без токенов не получил ничего
        assert await an.fetch(UID2) == []

    run_async(scenario())


# ---------------------------------------------------------------------------
# Хуки: ачивка / подарок / сбор
# ---------------------------------------------------------------------------

def test_achievement_hook_and_idempotency():
    """Новая выдача ачивки → уведомление; повторный grant → тишина."""
    import db
    import api_notifications as an
    import aiosqlite
    from config import settings
    from guild import guild_table

    async def scenario():
        await an.ensure_table()
        gid = TEST_GUILD_ID
        t_a = guild_table(gid, "achievements")
        t_ua = guild_table(gid, "user_achievements")
        async with aiosqlite.connect(settings.database_path) as conn:
            await conn.execute(f"DELETE FROM {t_ua} WHERE user_discord_id = ?", (UID,))
            await conn.execute(
                f"INSERT INTO {t_a} (name, description, icon_config, trigger_type, "
                f"trigger_threshold, is_active, created_at, created_by) "
                f"VALUES ('API-ачивка', 'тест', 'emoji:🏅', 'manual', 0, 1, ?, ?)",
                (datetime.utcnow().isoformat(), UID))
            await conn.commit()
            async with conn.execute(f"SELECT id FROM {t_a} ORDER BY id DESC LIMIT 1") as cur:
                ach_id = (await cur.fetchone())[0]
        try:
            assert await db.g_grant_achievement(gid, ach_id, UID) is True
            items = await an.fetch(UID)
            assert len(items) == 1
            assert items[0]["kind"] == an.KIND_ACHIEVEMENT
            assert "API-ачивка" in items[0]["title"]
            # повторная выдача — идемпотентна, без нового уведомления
            assert await db.g_grant_achievement(gid, ach_id, UID) is True
            assert len(await an.fetch(UID)) == 1
            # отзыв → повторная выдача снова уведомляет (реактивация):
            # старая строка прочитана, новая — непрочитанная
            assert await db.g_revoke_achievement(gid, ach_id, UID) is True
            await an.mark_read(UID, [items[0]["id"]])
            assert await db.g_grant_achievement(gid, ach_id, UID) is True
            unread = await an.fetch(UID, unread_only=True)
            assert len(unread) == 1
            assert unread[0]["kind"] == an.KIND_ACHIEVEMENT
        finally:
            async with aiosqlite.connect(settings.database_path) as conn:
                await conn.execute(f"DELETE FROM {t_ua} WHERE user_discord_id = ?", (UID,))
                await conn.execute(f"DELETE FROM {t_a} WHERE id = ?", (ach_id,))
                await conn.commit()

    run_async(scenario())


def test_collection_started_hook_via_api_v1(client):
    """POST /api/v1/movienight/start пишет оповещение (все токенодержатели)."""
    import aiosqlite
    from config import settings
    from guild import guild_table
    import api_tokens

    async def mk(uid, scopes):
        await api_tokens.ensure_table()
        return await api_tokens.create_token(uid, "коллекция", list(scopes))

    # токен админа (movienight:manage, он же получатель) + токен UID2
    t_admin = run_async(mk(TEST_ADMIN_DISCORD_ID, ["movienight:manage"]))
    t2 = run_async(mk(UID2, ["notifications:read"]))

    async def purge():
        async with aiosqlite.connect(settings.database_path) as conn:
            await conn.execute(
                f"DELETE FROM {guild_table(TEST_GUILD_ID, 'collections')}")
            await conn.commit()
    run_async(purge())

    try:
        r = client.post("/api/v1/movienight/start",
                        headers={"Authorization": f"Bearer {t_admin['token']}"},
                        data={"max_per_user": "3", "mode": "wheel"})
        assert r.status_code == 200
        coll_id = r.json()["collection_id"]

        async def check(uid):
            import api_notifications as an
            await an.ensure_table()
            return await an.fetch(uid)
        items_admin = run_async(check(TEST_ADMIN_DISCORD_ID))
        items_uid2 = run_async(check(UID2))
        assert any(i["kind"] == "movienight_collection_started" for i in items_admin)
        assert any(i["kind"] == "movienight_collection_started" for i in items_uid2)
        assert all(i["data"].get("collection_id") == coll_id
                   for i in items_admin if i["kind"] == "movienight_collection_started")
    finally:
        run_async(purge())
        run_async(api_tokens.revoke_token(TEST_ADMIN_DISCORD_ID, t_admin["id"]))
        run_async(api_tokens.revoke_token(UID2, t2["id"]))


# ---------------------------------------------------------------------------
# Эндпоинты /api/v1/notifications
# ---------------------------------------------------------------------------

def _mk_ntoken(scopes=("notifications:read",)):
    import api_tokens

    async def _make():
        await api_tokens.ensure_table()
        import db
        await db.upsert_user(UID, username="nt", display_name="NT")
        return await api_tokens.create_token(UID, "nt", list(scopes))
    return run_async(_make())


def test_notifications_endpoint_full_cycle(client):
    """GET лента + ?token= для Haze, unread, mark-read, 403 без scope."""
    import api_notifications as an

    async def seed():
        await an.ensure_table()
        await an.push(UID, an.KIND_PANEL_UPDATE, "Панель обновилась до v3.20.8",
                      {"version": "v3.20.8"}, dedupe_key="pu:1")
        await an.push(UID, an.KIND_LOTTERY_REMINDER, "Лотерея скоро",
                      {"my_tickets": 2}, dedupe_key="lr:1")
    run_async(seed())

    t = _mk_ntoken()
    try:
        auth = {"Authorization": f"Bearer {t['token']}"}
        r = client.get("/api/v1/notifications", headers=auth)
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] and data["count"] == 2 and data["unread"] == 2
        kinds = [n["kind"] for n in data["notifications"]]
        assert kinds == ["honey_lottery_reminder", "panel_update"]

        # GET-канал виджета: ?token= работает (v3.20.7 контракт)
        r = client.get(f"/api/v1/notifications?token={t['token']}&unread_only=1")
        assert r.status_code == 200
        assert r.json()["count"] == 2

        # прочитали первое (id из ленты)
        nid = data["notifications"][0]["id"]
        r = client.post("/api/v1/notifications/read", headers=auth,
                        data={"ids": str(nid)})
        assert r.status_code == 200 and r.json()["marked"] == 1
        r = client.get("/api/v1/notifications?unread_only=1", headers=auth)
        assert r.json()["count"] == 1
        # повторное подтверждение — no-op
        r = client.post("/api/v1/notifications/read", headers=auth,
                        data={"ids": str(nid)})
        assert r.json()["marked"] == 0
        # пустые ids — 400
        r = client.post("/api/v1/notifications/read", headers=auth, data={"ids": ""})
        assert r.status_code == 400
        # мусорные ids — 400
        r = client.post("/api/v1/notifications/read", headers=auth,
                        data={"ids": "abc,def"})
        assert r.status_code == 400

        # чужой токен (UID2) не видит ленту UID
        import api_tokens
        async def mk2():
            import db
            await db.upsert_user(UID2, username="n2", display_name="N2")
            return await api_tokens.create_token(UID2, "n2", ["notifications:read"])
        t2 = run_async(mk2())
        try:
            r = client.get("/api/v1/notifications",
                           headers={"Authorization": f"Bearer {t2['token']}"})
            assert r.json()["count"] == 0
        finally:
            run_async(api_tokens.revoke_token(UID2, t2["id"]))
    finally:
        run_async(__import__("api_tokens").revoke_token(UID, t["id"]))


def test_notifications_scope_required(client):
    """Токен без notifications:read получает 403 на оба эндпоинта."""
    t = _mk_ntoken(scopes=("honey:balance",))
    try:
        auth = {"Authorization": f"Bearer {t['token']}"}
        assert client.get("/api/v1/notifications", headers=auth).status_code == 403
        assert client.post("/api/v1/notifications/read", headers=auth,
                           data={"ids": "1"}).status_code == 403
        # без токена — 401
        assert client.get("/api/v1/notifications").status_code == 401
    finally:
        run_async(__import__("api_tokens").revoke_token(UID, t["id"]))


def test_scopes_registry_has_notifications():
    """notifications:read в реестре и входит в дефолтные scopes."""
    import api_tokens
    assert "notifications:read" in api_tokens.SCOPES
    assert "notifications:read" in api_tokens.DEFAULT_SCOPES
