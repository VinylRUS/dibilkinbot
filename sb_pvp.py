"""v3.20.2 «Морской бой» PVP ⚓ — комнаты по коду приглашения.

Пользователь создаёт комнату → получает 6-значный код → другие вводят
код на /games/sb (форма) → попадают на /games/sb/<код> — каждое
соединение открывает отдельную страницу комнаты.

Правила расстановки (стандартные, валидация на сервере):
- доска 10×10, флот: 1×4, 2×3, 3×2, 4×1 (10 кораблей, 20 клеток);
- корабль — прямая линия (горизонталь или вертикаль), без изгибов;
- корабли НЕ касаются друг друга ни боками, ни углами (охранная зона 1
  клетка вокруг каждого корабля должна быть свободна от других кораблей).

Ходы: строго по очереди (turn_uid). Попадание НЕ даёт доп. хода —
упрощение против «зависших» партий при офлайне соперника (см. ниже).
Ход с таймаутом: если соперник не выстрелил за SB_TURN_TIMEOUT сек,
партия сдаётся в пользу ждущего (анти-зависание, требование 3.20.2 №6).

Экономика: победа +SB_PVP_WIN_REWARD мёда победителю (150). Хозяин
комнаты платит вступительный взнос? НЕТ — по сценарию просто награда
победителю, взносов нет (ставки — отдельно на колесе).

Страницы/ роуты (games_routes.py):
- GET  /games/sb                     — лобби: список открытых комнат + форма кода
- POST /api/games/sbpvp/create       — создать комнату (host)
- POST /api/games/sbpvp/join         — войти по коду (guest)
- POST /api/games/sbpvp/place        — расстановка host/guest
- POST /api/games/sbpvp/fire         — выстрел
- GET  /api/games/sbpvp/state?code=  — состояние комнаты (поллинг/WS fallback)
"""
from __future__ import annotations

import json
import logging
import random
from datetime import datetime, timedelta

import aiosqlite

import guild as _guild
from config import settings

log = logging.getLogger("sb_pvp")

# === Константы ===
SB_BOARD = 10
SB_FLEET_SIZES = (4, 3, 3, 2, 2, 2, 1, 1, 1, 1)   # стандартный флот
SB_PVP_WIN_REWARD = 150                            # мёд победителю
SB_CODE_LEN = 6                                    # код приглашения: 6 цифр
SB_ROOM_TTL_HOURS = 48                             # авто-сдача зависших комнат
SB_TURN_TIMEOUT_SEC = 600                          # ход: 10 минут, потом сдача
SB_STALE_MOVE_HOURS = 48                           # сдача партии без хода

_ready: set[int] = set()


def _connect() -> aiosqlite.Connection:
    return aiosqlite.connect(settings.database_path)


def _now() -> datetime:
    return datetime.utcnow()


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except Exception:
        return None


async def ensure_sb_rooms_tables(guild_id: int) -> None:
    """Ленивое создание таблицы комнат (идемпотентно)."""
    gid = int(guild_id)
    if gid in _ready:
        return
    import guild as guild_mod
    async with _connect() as conn:
        table = _guild.guild_table(gid, "games_sb_rooms")
        schema = guild_mod.GUILD_SCHEMA_TEMPLATES["games_sb_rooms"].format(table=table)
        await conn.executescript(schema)
        await conn.commit()
    _ready.add(gid)


# ============================================================
# Валидация расстановки — стандартные правила
# ============================================================

def validate_fleet(ships: list[list[dict]]) -> str | None:
    """Проверить расстановку по стандартным правилам.

    Возвращает None (ок) или строку с описанием нарушения:
    - количество кораблей и их размеры (4,3,3,2,2,2,1,1,1,1);
    - клетки в границах доски 10×10, без дублей;
    - корабль — прямая линия (все клетки в одном ряду/колонке подряд);
    - корабли не касаются (охранная зона 1 клетка, включая диагонали).
    """
    if not isinstance(ships, list):
        return "Расстановка должна быть списком кораблей"
    if len(ships) != len(SB_FLEET_SIZES):
        return f"Нужно ровно {len(SB_FLEET_SIZES)} кораблей, получено {len(ships)}"
    sizes = sorted(len(s) for s in ships)
    if sizes != sorted(SB_FLEET_SIZES):
        return "Неверный набор кораблей: нужны 1×4, 2×3, 3×2, 4×1"

    occupied: dict[tuple[int, int], int] = {}  # клетка → индекс корабля
    for i, ship in enumerate(ships):
        if not isinstance(ship, list) or not ship:
            return f"Корабль #{i + 1}: пустой"
        cells: list[tuple[int, int]] = []
        for cell in ship:
            try:
                r, c = int(cell["r"]), int(cell["c"])
            except (KeyError, TypeError, ValueError):
                return f"Корабль #{i + 1}: некорректная клетка"
            if not (0 <= r < SB_BOARD and 0 <= c < SB_BOARD):
                return f"Корабль #{i + 1}: клетка вне доски (10×10)"
            if (r, c) in occupied:
                return f"Клетка ({r},{c}) занята несколькими кораблями"
            occupied[(r, c)] = i
            cells.append((r, c))
        # прямая линия: все клетки в одной строке или одном столбце
        rows = {r for r, _ in cells}
        cols = {c for _, c in cells}
        if len(rows) > 1 and len(cols) > 1:
            return f"Корабль #{i + 1}: должен быть прямой линией"
        if len(rows) == 1:
            cs = sorted(c for _, c in cells)
            if cs != list(range(cs[0], cs[0] + len(cs))):
                return f"Корабль #{i + 1}: клетки должны идти подряд"
        else:
            rs = sorted(r for r, _ in cells)
            if rs != list(range(rs[0], rs[0] + len(rs))):
                return f"Корабль #{i + 1}: клетки должны идти подряд"
    # охранная зона: корабли не касаются даже углами
    for (r, c), owner in occupied.items():
        for dr in (-1, 0, 1):
            for dc in (-1, 0, 1):
                if dr == 0 and dc == 0:
                    continue
                other = occupied.get((r + dr, c + dc))
                if other is not None and other != owner:
                    return "Корабли не должны касаться друг друга (даже углами)"
    return None


def _ships_to_cells(ships: list[list[dict]]) -> list[list[list[int]]]:
    """[[{r,c},...], ...] → [[[r,c],...], ...] — компактный JSON для БД."""
    return [[[int(c["r"]), int(c["c"])] for c in ship] for ship in ships]


def _fire_result(board: list[list[list[int]]], shots: list[list[int]],
                 r: int, c: int) -> str:
    """miss | hit | sunk — результат выстрела по полю (клетки кораблей).

    v3.20.9: проверки через хеш-набор "r:c" — O(1) на клетку вместо
    перебора списка выстрелов (было O(выстрелы) на каждую клетку корабля).
    """
    shot_set = _shot_set(shots)
    key = f"{int(r)}:{int(c)}"
    for ship in board:
        if key not in {f"{s[0]}:{s[1]}" for s in ship}:
            continue
        return "sunk" if all(f"{s[0]}:{s[1]}" in shot_set or s == [r, c] for s in ship) \
            else "hit"
    return "miss"


def _shot_set(shots: list[list[int]]) -> set[str]:
    """Список [r,c] → хеш-набор "r:c"."""
    return {f"{s[0]}:{s[1]}" for s in (shots or [])}


def _ships_alive(board: list[list[list[int]]], shots: list[list[int]]) -> int:
    """Сколько кораблей не потоплено (хеш-набор — O(1) на клетку)."""
    shot_set = _shot_set(shots)
    return sum(1 for ship in board
               if not all(f"{s[0]}:{s[1]}" in shot_set for s in ship))


# ============================================================
# Комнаты
# ============================================================

async def _room_row(conn, table: str, code: str):
    async with conn.execute(
            f"SELECT * FROM {table} WHERE code = ? ORDER BY id DESC LIMIT 1",
            (code,)) as cur:
        row = await cur.fetchone()
    if not row:
        return None, None
    cols = [d[0] for d in cur.description]
    return row, dict(zip(cols, row))


def _gen_code() -> str:
    return "".join(random.choices("0123456789", k=SB_CODE_LEN))


async def sbpvp_create(guild_id: int, host_uid: int) -> dict:
    """Создать комнату. Хост попадает в статус waiting → сразу placing
    (расставляет флот на своей странице комнаты). Код — 6 цифр."""
    await ensure_sb_rooms_tables(guild_id)
    if await _unfinished_room(guild_id, host_uid):
        return {"error": "room_exists"}
    table = _guild.guild_table(guild_id, "games_sb_rooms")
    async with _connect() as conn:
        # уникальный код среди незавершённых (частичный UNIQUE-индекс)
        for _ in range(50):
            code = _gen_code()
            row, _ = await _room_row(conn, table, code)
            if not row:
                break
        else:
            return {"error": "code_exhausted"}
        cur = await conn.execute(
            f"INSERT INTO {table} (code, status, host_uid, turn_uid, created_at) "
            f"VALUES (?, 'placing', ?, ?, ?)",
            (code, int(host_uid), int(host_uid), _iso(_now())))
        await conn.commit()
        room_id = cur.lastrowid
    return await sbpvp_state(guild_id, host_uid, code, room_id=room_id)


async def sbpvp_join(guild_id: int, guest_uid: int, code: str) -> dict:
    """Войти в комнату по коду (guest)."""
    await ensure_sb_rooms_tables(guild_id)
    code = (code or "").strip()
    if len(code) != SB_CODE_LEN or not code.isdigit():
        return {"error": "bad_code"}
    table = _guild.guild_table(guild_id, "games_sb_rooms")
    async with _connect() as conn:
        row, d = await _room_row(conn, table, code)
        if not row:
            return {"error": "room_not_found"}
        if int(d["host_uid"]) == int(guest_uid):
            return {"error": "own_room"}  # хост уже в комнате — это его страница
        if d["guest_uid"]:
            if int(d["guest_uid"]) == int(guest_uid):
                pass  # гость уже вошёл — ок, отдаём состояние
            else:
                return {"error": "room_full"}
        elif d["status"] in ("waiting", "placing"):
            await conn.execute(
                f"UPDATE {table} SET guest_uid = ? WHERE id = ?",
                (int(guest_uid), d["id"]))
            await conn.commit()
        else:
            return {"error": "room_not_joinable"}
    return await sbpvp_state(guild_id, guest_uid, code)


async def sbpvp_place(guild_id: int, uid: int, code: str,
                      ships: list[list[dict]]) -> dict:
    """Сохранить расстановку игрока (host/guest). Когда оба расставили —
    статус active, первым ходит хост."""
    await ensure_sb_rooms_tables(guild_id)
    err = validate_fleet(ships)
    if err:
        return {"error": "invalid_fleet", "detail": err}
    table = _guild.guild_table(guild_id, "games_sb_rooms")
    async with _connect() as conn:
        row, d = await _room_row(conn, table, (code or "").strip())
        if not row:
            return {"error": "room_not_found"}
        uid = int(uid)
        if uid not in (int(d["host_uid"]), int(d["guest_uid"] or 0)):
            return {"error": "not_participant"}
        if d["status"] not in ("placing", "active"):
            return {"error": "room_not_joinable"}
        compact = json.dumps(_ships_to_cells(ships))
        if uid == int(d["host_uid"]):
            await conn.execute(
                f"UPDATE {table} SET host_board = ? WHERE id = ?",
                (compact, d["id"]))
        else:
            await conn.execute(
                f"UPDATE {table} SET guest_board = ? WHERE id = ?",
                (compact, d["id"]))
        # оба расставили → активная партия, ход хоста
        row2, d2 = await _room_row(conn, table, (code or "").strip())
        if d2["host_board"] and d2["guest_board"] and d2["status"] == "placing":
            await conn.execute(
                f"UPDATE {table} SET status = 'active', turn_uid = ? WHERE id = ?",
                (int(d2["host_uid"]), d2["id"]))
        await conn.commit()
    return await sbpvp_state(guild_id, uid, (code or "").strip())


async def sbpvp_fire(guild_id: int, uid: int, code: str, r: int, c: int) -> dict:
    """Выстрел. Ходы строго чередуются; победа = все корабли соперника
    потоплены. Победителю +150 мёда, партия finished."""
    await ensure_sb_rooms_tables(guild_id)
    code = (code or "").strip()
    table = _guild.guild_table(guild_id, "games_sb_rooms")
    uid = int(uid)
    async with _connect() as conn:
        row, d = await _room_row(conn, table, code)
        if not row:
            return {"error": "room_not_found"}
        if d["status"] != "active":
            return {"error": "room_not_active"}
        if d["turn_uid"] is None or int(d["turn_uid"]) != uid:
            return {"error": "not_your_turn"}
        if uid == int(d["host_uid"]):
            enemy_board = json.loads(d["guest_board"])
            my_shots = json.loads(d["host_shots"])
            enemy_shots_key, my_shots_key = "guest_shots", "host_shots"
        else:
            enemy_board = json.loads(d["host_board"])
            my_shots = json.loads(d["guest_shots"])
            enemy_shots_key, my_shots_key = "host_shots", "guest_shots"
        if not (0 <= int(r) < SB_BOARD and 0 <= int(c) < SB_BOARD):
            return {"error": "out_of_range"}
        if [int(r), int(c)] in my_shots:
            return {"error": "already_shot"}
        my_shots.append([int(r), int(c)])
        result = _fire_result(enemy_board, my_shots, int(r), int(c))
        enemy_alive = _ships_alive(enemy_board, my_shots)
        finished = enemy_alive == 0
        opponent = int(d["guest_uid"] if uid == int(d["host_uid"]) else d["host_uid"])
        if finished:
            await conn.execute(
                f"UPDATE {table} SET {my_shots_key} = ?, status = 'finished', "
                f"winner_uid = ?, reward = ?, turn_uid = NULL, finished_at = ? "
                f"WHERE id = ?",
                (json.dumps(my_shots), uid, SB_PVP_WIN_REWARD, _iso(_now()), d["id"]))
        else:
            # v3.20.2: ход строго переходит сопернику ПОСЛЕ КАЖДОГО выстрела —
            # попадание не даёт доп. хода (анти-зависание, честная очередь)
            await conn.execute(
                f"UPDATE {table} SET {my_shots_key} = ?, turn_uid = ? WHERE id = ?",
                (json.dumps(my_shots), opponent, d["id"]))
        await conn.commit()
    state = await sbpvp_state(guild_id, uid, code)
    if finished:
        # зачисление мёда победителю — после коммита партии
        import db
        await db.g_honey_grant(guild_id, uid, SB_PVP_WIN_REWARD,
                               reason="seabattle_pvp_won")
        state["reward"] = SB_PVP_WIN_REWARD
    state["shot"] = result
    state["last_shot"] = [int(r), int(c)]
    return state


async def _unfinished_room(guild_id: int, uid: int) -> dict | None:
    """Незавершённая комната, где uid — участник (нельзя создать вторую)."""
    table = _guild.guild_table(guild_id, "games_sb_rooms")
    async with _connect() as conn:
        async with conn.execute(
                f"SELECT * FROM {table} WHERE status IN ('waiting','placing','active') "
                f"AND (host_uid = ? OR guest_uid = ?) ORDER BY id DESC LIMIT 1",
                (int(uid), int(uid))) as cur:
            row = await cur.fetchone()
            if not row:
                return None
            cols = [d[0] for d in cur.description]
            return dict(zip(cols, row))


# ============================================================
# Состояние комнаты → фронтенд
# ============================================================

def _public_view(d: dict, uid: int) -> dict:
    """Состояние для игрока uid: своё поле видно, поле соперника — только
    свои выстрелы по нему (раскладка не отдаётся, пока партия идёт)."""
    uid = int(uid)
    is_host = int(d["host_uid"]) == uid
    is_guest = d["guest_uid"] is not None and int(d["guest_uid"]) == uid
    my_board = json.loads((d["host_board"] if is_host else d["guest_board"]) or "[]")
    my_shots = json.loads((d["host_shots"] if is_host else d["guest_shots"]) or "[]")
    enemy_shots = json.loads((d["guest_shots"] if is_host else d["host_shots"]) or "[]")
    enemy_board = json.loads((d["guest_board"] if is_host else d["host_board"]) or "[]")
    # v3.20.9: хеш-наборы для попаданий/потоплений — без списочных `in`
    my_shot_set = _shot_set(my_shots)
    # мои потопленные корабли соперника + попадания вне них (раненые клетки)
    my_sunk_ships = [ship for ship in enemy_board
                     if all(f"{s[0]}:{s[1]}" in my_shot_set for s in ship)]
    sunk_flat = {f"{s[0]}:{s[1]}" for ship in my_sunk_ships for s in ship}
    my_hits = [s for s in my_shots
               if any(f"{s[0]}:{s[1]}" in {f"{c[0]}:{c[1]}" for c in ship}
                      for ship in enemy_board)] if enemy_board else []
    my_wounded_cells = [s for s in my_hits if f"{s[0]}:{s[1]}" not in sunk_flat]
    my_alive = _ships_alive(my_board, enemy_shots) if my_board else 0
    enemy_alive = _ships_alive(enemy_board, my_shots) if enemy_board else 0
    return {
        "code": d["code"],
        "status": d["status"],
        "is_host": is_host,
        "my_role": "host" if is_host else ("guest" if is_guest else "spectator"),
        "my_board": my_board,
        "my_shots": my_shots,
        "my_hits": my_hits,
        "my_wounded_cells": my_wounded_cells,  # v3.20.3: раненые клетки
        "my_sunk_ships": my_sunk_ships,      # потопленные корабли соперника
        "enemy_shots": enemy_shots,           # куда стрелял соперник по мне
        "my_alive": my_alive,
        "enemy_alive": enemy_alive,
        "my_turn": d["status"] == "active" and d["turn_uid"] is not None
                   and int(d["turn_uid"]) == uid,
        "turn_uid": d["turn_uid"],
        "winner_uid": d["winner_uid"],
        "i_won": d["winner_uid"] is not None and int(d["winner_uid"]) == uid,
        "reward": int(d["reward"] or 0),
        "host_placed": bool(d["host_board"]),
        "guest_placed": bool(d["guest_board"]),
        "guest_joined": d["guest_uid"] is not None,
    }


async def sbpvp_state(guild_id: int, uid: int, code: str,
                      room_id: int | None = None) -> dict:
    """Состояние комнаты для игрока uid (с Perspectivе: чьё поле показывать)."""
    await ensure_sb_rooms_tables(guild_id)
    table = _guild.guild_table(guild_id, "games_sb_rooms")
    async with _connect() as conn:
        if room_id is not None:
            async with conn.execute(
                    f"SELECT * FROM {table} WHERE id = ?", (int(room_id),)) as cur:
                row = await cur.fetchone()
                cols = [d[0] for d in cur.description] if row else []
                d = dict(zip(cols, row)) if row else None
        else:
            row, d = await _room_row(conn, table, (code or "").strip())
    if not d:
        return {"error": "room_not_found"}
    return _public_view(d, uid)


async def sbpvp_my_room(guild_id: int, uid: int) -> dict | None:
    """Текущая незавершённая комната игрока — редирект с лобби на свою."""
    d = await _unfinished_room(guild_id, uid)
    if not d:
        return None
    return _public_view(d, uid)


async def sbpvp_open_rooms(guild_id: int) -> list[dict]:
    """Открытые комнаты лобби (waiting/placing) — код + участники."""
    await ensure_sb_rooms_tables(guild_id)
    table = _guild.guild_table(guild_id, "games_sb_rooms")
    async with _connect() as conn:
        async with conn.execute(
                f"SELECT r.code, r.status, r.host_uid, r.guest_uid, r.created_at, "
                f"COALESCE(u.display_name, u.username, 'User#' || r.host_uid) AS host_name "
                f"FROM {table} r LEFT JOIN users u ON u.discord_id = r.host_uid "
                f"WHERE r.status IN ('waiting','placing') ORDER BY r.id DESC LIMIT 20",
                ()) as cur:
            rows = await cur.fetchall()
    return [{"code": r[0], "status": r[1], "host_uid": r[2],
             "host_name": r[5], "guest_joined": r[3] is not None,
             "created_at": r[4]} for r in rows]


# ============================================================
# Анти-зависание (требование №6): сдача просроченных партий
# ============================================================

async def sbpvp_surrender_stale(guild_id: int, code: str,
                                now: datetime | None = None) -> dict | None:
    """Сдать партию, если ход просрочен на SB_TURN_TIMEOUT_SEC.

    Проверяется при чтении состояния комнаты (state/fire): если turn_uid
    не выстрелил вовремя, победа присуждается ждущему сопернику — приз
    НЕ начисляется (сдача по таймауту без награды: победа фармом таймаута
    не должна поощряться мёдом).
    """
    now = now or _now()
    table = _guild.guild_table(guild_id, "games_sb_rooms")
    d = None
    async with _connect() as conn:
        row, d = await _room_row(conn, table, (code or "").strip())
    if not d or d["status"] != "active" or d["turn_uid"] is None:
        return None
    # время последнего события в комнате: finished_at нет, берём created_at
    # + длину партий по выстрелам — проще: храним turn_deadline в turn_uid?
    # Нет: вычисляем по числу выстрелов (каждый ход ≤ SB_TURN_TIMEOUT_SEC —
    # это верхняя оценка; для сдачи нужен абсолютный потолок SB_STALE_MOVE_HOURS).
    host_shots = json.loads(d["host_shots"] or "[]")
    guest_shots = json.loads(d["guest_shots"] or "[]")
    created = _parse_iso(d["created_at"])
    if created is None:
        return None
    n_shots = len(host_shots) + len(guest_shots)
    deadline = created + timedelta(seconds=(n_shots + 1) * SB_TURN_TIMEOUT_SEC)
    if now <= deadline:
        return None
    # v3.20.9 fix: победил ЖДУЩИЙ — т.е. тот, чей ход НЕ просрочен.
    # Раньше сравнение d["turn_uid"] == d["host_uid"] отдаво победу
    # самому просрочившему (типы int/int сравнение верное, но выбор
    # стороны инвертирован) — фиксировано: winner = НЕ turn_uid.
    if int(d["turn_uid"]) == int(d["host_uid"]):
        winner = int(d["guest_uid"])
    else:
        winner = int(d["host_uid"])
    if not winner:  # guest ещё не вошёл — сдавать некому, закрываем abandoned
        async with _connect() as conn:
            await conn.execute(
                f"UPDATE {table} SET status = 'abandoned', turn_uid = NULL, "
                f"finished_at = ? WHERE id = ?",
                (_iso(now), d["id"]))
            await conn.commit()
        return None
    async with _connect() as conn:
        await conn.execute(
            f"UPDATE {table} SET status = 'finished', winner_uid = ?, "
            f"reward = 0, turn_uid = NULL, finished_at = ? WHERE id = ?",
            (winner, _iso(now), d["id"]))
        await conn.commit()
    return {"surrendered": True, "winner_uid": winner, "code": d["code"]}


async def sbpvp_cleanup_old_rooms(guild_id: int) -> int:
    """Пометить abandoned комнаты старше SB_ROOM_TTL_HOURS (без победителя,
    мёд не начисляется) — вызывается из on_ready бота и при открытии лобби."""
    await ensure_sb_rooms_tables(guild_id)
    table = _guild.guild_table(guild_id, "games_sb_rooms")
    cutoff = _iso(_now() - timedelta(hours=SB_ROOM_TTL_HOURS))
    async with _connect() as conn:
        cur = await conn.execute(
            f"UPDATE {table} SET status = 'abandoned', turn_uid = NULL, "
            f"finished_at = ? WHERE status IN ('waiting','placing') "
            f"AND created_at < ?",
            (_iso(_now()), cutoff))
        await conn.commit()
        return cur.rowcount
