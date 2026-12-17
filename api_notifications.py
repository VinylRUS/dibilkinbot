"""v3.20.8: Оповещения для публичного API v1 (канал внешних клиентов: виджет Haze).

Идея: события, происходящие в панели/боте, складываются в пер-юзерную ленту
api_notifications — внешние клиенты забирают их через
GET /api/v1/notifications (poll) и отмечают прочитанными.

Схема (глобальная таблица, не guild — уведомление принадлежит юзеру):

- discord_id — кому адресовано (0 = broadcast всем, раздаётся при чтении);
- kind — тип события (см. KIND_*);
- dedupe_key — уникальность события: повторный пуш с тем же ключом
  НЕ дублирует строку (например, «панель обновилась» при рестартах,
  напоминание о лотерее на тот же раунд);
- data — JSON с деталями события (title, url, draw_at, my_tickets...);
- read_at — NULL пока клиент не подтвердил прочтение.

Лимит: 100 последних на юзера (старые подрезаются при пуше) — лента
веджетовая, а не архив: клиент обязан забирать быстро (poll раз в минуту).

Напоминания о лотерее НЕ пишутся при пуше событий — их генерирует
honey_cog.maintenance_loop по расписанию (см. push_lottery_reminder):
- до розыгрыша < 24 ч и у юзера куплены билеты → «розыгрыш скоро»;
- «в других случаях тишина»: нет билетов / розыгрыш далёк — уведомлений нет.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta

import aiosqlite

from config import settings
from guild import guild_table

log = logging.getLogger("api_notifications")

# Типы событий (контракт для клиентов — см. docs/API_HAZE.md)
KIND_MOVIE_COLLECTION = "movienight_collection_started"
KIND_PANEL_UPDATE = "panel_update"
KIND_LOTTERY_REMINDER = "honey_lottery_reminder"
KIND_ACHIEVEMENT = "achievement_granted"
KIND_HONEY_GIFT = "honey_gift_received"
KIND_WHEEL_WINNER = "wheel_winner"

# сколько последних строк храним на юзера
_KEEP_PER_USER = 100
# за сколько до розыгрыша напоминать о лотерее
LOTTERY_REMIND_HOURS = 24


def _connect() -> aiosqlite.Connection:
    return aiosqlite.connect(settings.database_path)


def _now() -> str:
    return datetime.utcnow().isoformat()


async def ensure_table() -> None:
    """Создать таблицу api_notifications (идемпотентно)."""
    async with _connect() as db:
        await db.execute(
            "CREATE TABLE IF NOT EXISTS api_notifications ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "discord_id INTEGER NOT NULL, "
            "kind TEXT NOT NULL, "
            "title TEXT NOT NULL, "
            "data TEXT NOT NULL DEFAULT '{}', "
            "dedupe_key TEXT, "
            "created_at TEXT NOT NULL, "
            "read_at TEXT)")
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_api_notifications_user "
            "ON api_notifications (discord_id, id)")
        await db.commit()


async def push(discord_id: int, kind: str, title: str,
               data: dict | None = None, dedupe_key: str | None = None) -> int | None:
    """Записать уведомление в ленту юзера. Возвращает id новой строки или None.

    dedupe_key: если у юзера уже есть непрочитанное уведомление с тем же
    kind+dedupe_key — дубль НЕ пишется, возвращается None (ничего не
    записано). Существующий id наружу не отдаём: дедуп — это no-op.

    Все падения глотаются вызывающим кодом? НЕТ — здесь бросаем, а
    хуки оборачивают в try/except: уведомление не должно ломать основную
    операцию, но ошибку надо видеть в логах.
    """
    discord_id = int(discord_id)
    async with _connect() as db:
        if dedupe_key:
            async with db.execute(
                "SELECT id FROM api_notifications "
                "WHERE discord_id = ? AND kind = ? AND dedupe_key = ? AND read_at IS NULL",
                (discord_id, kind, dedupe_key)) as cur:
                row = await cur.fetchone()
            if row:
                return None
        cur = await db.execute(
            "INSERT INTO api_notifications "
            "(discord_id, kind, title, data, dedupe_key, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (discord_id, kind, title[:200],
             json.dumps(data or {}, ensure_ascii=False), dedupe_key, _now()))
        await db.commit()
        new_id = cur.lastrowid
        # подрезка ленты: держим последние N строк юзера
        await db.execute(
            "DELETE FROM api_notifications WHERE discord_id = ? AND id NOT IN ("
            "SELECT id FROM api_notifications WHERE discord_id = ? "
            "ORDER BY id DESC LIMIT ?)",
            (discord_id, discord_id, _KEEP_PER_USER))
        await db.commit()
        return new_id


async def push_many(discord_ids: list[int], kind: str, title: str,
                    data: dict | None = None, dedupe_key: str | None = None) -> int:
    """Пуш одному списку юзеров (broadcast-событие по выборке).

    dedupe_key при этом должен включать то, что делает ключ уникальным
    для КАЖДОГО юзера — он подставляется автоматически: dedupe_key:{uid}.
    Возвращает число реально ЗАПИСАННЫХ строк (дедуп-дубли не считаются).
    """
    written = 0
    for uid in discord_ids:
        try:
            key = f"{dedupe_key}:{int(uid)}" if dedupe_key else None
            if await push(int(uid), kind, title, data, key) is not None:
                written += 1
        except Exception as e:
            log.warning("push_many uid=%s failed: %s", uid, e)
    return written


async def fetch(discord_id: int, limit: int = 20, unread_only: bool = False) -> list[dict]:
    """Лента юзера, новые сверху. Каждая строка: id, kind, title, data,
    created_at, read_at."""
    limit = max(1, min(50, int(limit)))
    cond = "AND read_at IS NULL" if unread_only else ""
    async with _connect() as db:
        async with db.execute(
            f"SELECT id, kind, title, data, created_at, read_at "
            f"FROM api_notifications WHERE discord_id = ? {cond} "
            f"ORDER BY id DESC LIMIT ?",
            (int(discord_id), limit)) as cur:
            rows = await cur.fetchall()
    out = []
    for r in rows:
        try:
            data = json.loads(r[3])
        except Exception:
            data = {}
        out.append({"id": r[0], "kind": r[1], "title": r[2], "data": data,
                    "created_at": r[4], "read": r[5] is not None})
    return out


async def mark_read(discord_id: int, ids: list[int]) -> int:
    """Отметить уведомления прочитанными (только свои). Возвращает сколько."""
    if not ids:
        return 0
    ids = [int(i) for i in ids[:100]]
    async with _connect() as db:
        placeholders = ",".join("?" * len(ids))
        cur = await db.execute(
            f"UPDATE api_notifications SET read_at = ? "
            f"WHERE discord_id = ? AND id IN ({placeholders}) AND read_at IS NULL",
            (_now(), int(discord_id), *ids))
        await db.commit()
        return cur.rowcount


async def push_panel_update(version: str, commit: str | None = None) -> None:
    """«Панель обновилась» — всем юзерам с активными API-токенами.

    Только тем, у кого есть активный токен: это канал API-оповещений,
    юзеры без внешних клиентов не получат мусор в ленту (иначе лента
    бессмысленно пишется для всех, хотя её никто не читает).
    Вызывается при старте приложения (main.py) — каждая версия панели
    даёт ОДНО уведомление благодаря dedupe_key = version.
    """
    import api_tokens
    async with _connect() as db:
        async with db.execute(
            "SELECT DISTINCT discord_id FROM api_tokens "
            "WHERE revoked_at IS NULL") as cur:
            rows = await cur.fetchall()
    if not rows:
        return
    title = f"Панель обновилась до {version}"
    data = {"version": version}
    if commit:
        data["commit"] = commit
    await push_many([int(r[0]) for r in rows], KIND_PANEL_UPDATE, title, data,
                    dedupe_key=f"panel_update:{version}")


# ---------------------------------------------------------------------------
# Лотерея: напоминания по расписанию (вызывается из honey_cog раз в 5 мин)
# ---------------------------------------------------------------------------

async def push_lottery_reminder(guild_id: int, now: datetime | None = None) -> int:
    """Напомнить о близком розыгрыше лотереи — ТОЛЬКО юзерам с билетами.

    «В других случаях тишина»:
    - розыгрыш дальше LOTTERY_REMIND_HOURS — никому ничего;
    - у юзера нет билетов текущего раунда — ничего;
    - уже напомнили на этот раунд (dedupe_key с round_id) — ничего.

    Возвращает число записанных уведомлений.
    """
    import honey_economy as he
    now = now or datetime.utcnow()
    gid = int(guild_id)

    try:
        rnd = await he.he_lottery_ensure(gid, now)
    except Exception as e:
        log.warning("lottery reminder: ensure failed guild=%s: %s", gid, e)
        return 0
    if rnd.get("status") != "open":
        return 0
    try:
        draw_at = datetime.fromisoformat(rnd["draw_at"])
    except (TypeError, ValueError):
        return 0
    # «скоро» — меньше суток до розыгрыша (и ещё не наступил)
    if not (timedelta(0) <= draw_at - now <= timedelta(hours=LOTTERY_REMIND_HOURS)):
        return 0

    t_tickets = guild_table(gid, "honey_lottery_tickets")
    async with _connect() as db:
        async with db.execute(
            f"SELECT user_discord_id, SUM(qty) FROM {t_tickets} "
            f"WHERE round_id = ? GROUP BY user_discord_id",
            (rnd["id"],)) as cur:
            rows = await cur.fetchall()
    if not rows:
        return 0

    title = (f"🎟️ Лотерея «Улей»: розыгрыш через менее чем сутки "
             f"({rnd['prize']} мёда). У вас билеты — не пропустите!")
    written = 0
    for uid, qty in rows:
        data = {"round_id": rnd["id"], "week_key": rnd["week_key"],
                "draw_at": rnd["draw_at"], "prize": rnd["prize"],
                "my_tickets": int(qty)}
        try:
            r = await push(int(uid), KIND_LOTTERY_REMINDER, title, data,
                           dedupe_key=f"lottery_remind:{gid}:{rnd['id']}")
            if r is not None:
                written += 1
        except Exception as e:
            log.warning("lottery reminder push uid=%s failed: %s", uid, e)
    return written
