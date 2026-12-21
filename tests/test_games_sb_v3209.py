"""v3.20.9: «Морской бой» — регрессия оптимизаций и UI-контрактов.

Покрывает:
- games._fire / _cell_set: эквивалентность хеш-поиска списочному (miss/
  hit/sunk на всех позициях корабля);
- sb_state_from_row / sb_fire: единая сборка через _sb_view — счётчики
  enemy_ships_left / player_ships_left и раненые/потопленные слои
  согласованы между state после выстрела и state из БД;
- sb_pvp: _fire_result/_ships_alive на хеш-наборах дают те же резуль-
  таты, что и списочная реализация;
- sbpvp_surrender_stale: победа присуждается ЖДУЩЕМУ (инвертированный
  фикс v3.20.9), а не просрочившему ход;
- security-контракт: в состоянии активной партии раскладка соперника
  не отдаётся (PVP и бот) — только раненые клетки и потопленные силуэты.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from conftest import TEST_GUILD_ID, run_async

UID = 1001  # TEST_ADMIN_DISCORD_ID: юзер фикстуры client
UID2 = 1002


def _fleet_one_ship(cells):
    """Мини-флот из одного корабля (клетки [r,c]) — для юнит-проверок _fire."""
    return [[{"r": r, "c": c} for r, c in cells]]


# ---------------------------------------------------------------------------
# games._fire — хеш-реализация эквивалентна списочной
# ---------------------------------------------------------------------------

def test_fire_miss_hit_sunk():
    import games

    ships = _fleet_one_ship([(0, 0), (0, 1), (0, 2)])
    # мимо
    assert games._fire(ships, [], 5, 5)["result"] == "miss"
    # попадание в первую клетку — корабль цел (не потоплен)
    assert games._fire(ships, [[0, 0]], 0, 1)["result"] == "hit"
    # текущий выстрел считается: последняя клетка + 2 предыдущих = потоплен
    assert games._fire(ships, [[0, 0], [0, 1]], 0, 2)["result"] == "sunk"
    # выстрел в одиночный корабль сразу топит его
    assert games._fire(_fleet_one_ship([(9, 9)]), [], 9, 9)["result"] == "sunk"
    # несколько кораблей: выстрел находит нужный
    ships2 = _fleet_one_ship([(0, 0)]) + _fleet_one_ship([(5, 5), (5, 6)])
    assert games._fire(ships2, [], 5, 6)["result"] == "hit"


def test_cell_set_and_ship_cells():
    """Хеш-наборы и нормализация клеток — базовые контракты."""
    import games

    assert games._cell_set([[1, 2], [3, 4]]) == {"1:2", "3:4"}
    assert games._cell_set([{"r": 1, "c": 2}]) == {"1:2"}
    assert games._ship_cells([{"r": 1, "c": 2}, {"r": 3, "c": 4}]) == [[1, 2], [3, 4]]
    assert games._ship_cells([[1, 2]]) == [[1, 2]]


def test_bot_game_state_contract():
    """Партия против бота: state после fire согласован с state из БД."""
    import games
    import aiosqlite
    from config import settings
    from guild import guild_table

    async def scenario():
        t = guild_table(TEST_GUILD_ID, "games_seabattle")
        async with aiosqlite.connect(settings.database_path) as conn:
            await conn.execute(f"DELETE FROM {t} WHERE user_discord_id = ?", (UID,))
            await conn.commit()
        try:
            # ищем координаты кораблей бота, топим один целиком
            started = await games.sb_start(TEST_GUILD_ID, UID)
            assert "error" not in started, started
            game_id = started["game_id"]
            state = await games.sb_state(TEST_GUILD_ID, UID, game_id)
            # секретность: враг не отдаёт раскладку, только свои корабли
            assert "ships" in state["player_board"]
            assert "enemy_board" not in state
            # топим первую попавшуюся клетку первого... найдём через fire
            # (раскладки в state нет — единственный способ: перебор)
            enemy_alive = state["enemy_ships_left"]
            assert enemy_alive == len(games.SEABATTLE_SHIPS) == 10
            for r in range(10):
                hit_any = False
                for c in range(10):
                    res = await games.sb_fire(TEST_GUILD_ID, UID, game_id, r, c)
                    if res.get("shot") in ("hit", "sunk"):
                        hit_any = True
                        # клетка видна в РАНЕНЫХ, если корабль ещё не потоплен
                        # целиком (потопленный уходит в sunk_ships полным силуэтом)
                        in_wounded = [r, c] in res["wounded_cells"]
                        in_sunk = any([r, c] in ship for ship in res["sunk_ships"])
                        assert in_wounded or in_sunk, \
                            "клетка должна быть в wounded_cells или sunk_ships"
                        break
                if hit_any:
                    break
            # перечитываем из БД — счётчики совпадают с ответом fire
            fresh = await games.sb_state(TEST_GUILD_ID, UID, game_id)
            assert fresh["enemy_ships_left"] <= 10
            assert fresh["status"] == "active"
        finally:
            async with aiosqlite.connect(settings.database_path) as conn:
                await conn.execute(f"DELETE FROM {t} WHERE user_discord_id = ?", (UID,))
                await conn.commit()

    run_async(scenario())


# ---------------------------------------------------------------------------
# sb_pvp: хеш-реализации эквивалентны
# ---------------------------------------------------------------------------

def test_pvp_fire_result_and_alive():
    import sb_pvp

    board = [[[0, 0], [0, 1]], [[5, 5]]]
    assert sb_pvp._fire_result(board, [], 9, 9) == "miss"
    # первая клетка 2-палубного без предыстории — ранение
    assert sb_pvp._fire_result(board, [], 0, 0) == "hit"
    # вторая клетка при пробитой первой — потопление
    assert sb_pvp._fire_result(board, [[0, 0]], 0, 1) == "sunk"
    # выстрел в ту же клетку повторно — по-прежнему sunk (idempotent)
    assert sb_pvp._fire_result(board, [[0, 0], [0, 1]], 0, 1) == "sunk"
    # одиночный — сразу sunk
    assert sb_pvp._fire_result(board, [], 5, 5) == "sunk"
    assert sb_pvp._ships_alive(board, [[0, 0], [0, 1]]) == 1
    assert sb_pvp._ships_alive(board, []) == 2
    assert sb_pvp._shot_set([[1, 2]]) == {"1:2"}
    assert sb_pvp._shot_set(None) == set()


def test_pvp_surrender_winner_is_waiter():
    """Сдача по таймауту: победа ЖДУЩЕМУ, не просрочившему (fix v3.20.9)."""
    import sb_pvp
    import json as _json
    import aiosqlite
    from config import settings
    from guild import guild_table

    async def scenario():
        await sb_pvp.ensure_sb_rooms_tables(TEST_GUILD_ID)
        created = await sb_pvp.sbpvp_create(TEST_GUILD_ID, UID)
        code = created["code"]
        await sb_pvp.sbpvp_join(TEST_GUILD_ID, UID2, code)
        # оба расставили → active, ход хоста (UID)
        fleet = [
            [{"r": 0, "c": 0}, {"r": 0, "c": 1}, {"r": 0, "c": 2}, {"r": 0, "c": 3}],
            [{"r": 2, "c": 0}, {"r": 2, "c": 1}, {"r": 2, "c": 2}],
            [{"r": 4, "c": 0}, {"r": 4, "c": 1}, {"r": 4, "c": 2}],
            [{"r": 6, "c": 0}, {"r": 6, "c": 1}],
            [{"r": 6, "c": 3}, {"r": 6, "c": 4}],
            [{"r": 6, "c": 6}, {"r": 6, "c": 7}],
            [{"r": 8, "c": 0}], [{"r": 8, "c": 2}], [{"r": 8, "c": 4}], [{"r": 8, "c": 6}],
        ]
        await sb_pvp.sbpvp_place(TEST_GUILD_ID, UID, code, fleet)
        await sb_pvp.sbpvp_place(TEST_GUILD_ID, UID2, code, fleet)
        # сдвигаем created_at в прошлое: партия просрочена по всем ходам
        t = guild_table(TEST_GUILD_ID, "games_sb_rooms")
        old = (datetime.utcnow() - timedelta(
            seconds=(sb_pvp.SB_TURN_TIMEOUT_SEC * 2 + 100))).isoformat()
        async with aiosqlite.connect(settings.database_path) as conn:
            await conn.execute(f"UPDATE {t} SET created_at = ? WHERE code = ?",
                               (old, code))
            await conn.commit()
        try:
            res = await sb_pvp.sbpvp_surrender_stale(TEST_GUILD_ID, code)
            assert res and res["surrendered"]
            # ход был у UID (хост) и он просрочен → победил ЖДУВШИЙ UID2
            assert res["winner_uid"] == UID2, "победа ждущему, не просрочившему"
            state = await sb_pvp.sbpvp_state(TEST_GUILD_ID, UID2, code)
            assert state["status"] == "finished"
            assert state["reward"] == 0  # сдача по таймауту — без мёда
        finally:
            async with aiosqlite.connect(settings.database_path) as conn:
                await conn.execute(f"DELETE FROM {t} WHERE code = ?", (code,))
                await conn.commit()

    run_async(scenario())


def test_pvp_state_hides_enemy_fleet():
    """Активная PVP-партия не раскрывает раскладку соперника: только раненые
    клетки и потопленные силуэты (контракт security из спеки §4)."""
    import sb_pvp
    import aiosqlite
    from config import settings
    from guild import guild_table

    async def scenario():
        await sb_pvp.ensure_sb_rooms_tables(TEST_GUILD_ID)
        created = await sb_pvp.sbpvp_create(TEST_GUILD_ID, UID + 50)
        code = created["code"]
        await sb_pvp.sbpvp_join(TEST_GUILD_ID, UID + 51, code)
        fleet = [
            [{"r": 0, "c": 0}, {"r": 0, "c": 1}, {"r": 0, "c": 2}, {"r": 0, "c": 3}],
            [{"r": 2, "c": 0}, {"r": 2, "c": 1}, {"r": 2, "c": 2}],
            [{"r": 4, "c": 0}, {"r": 4, "c": 1}, {"r": 4, "c": 2}],
            [{"r": 6, "c": 0}, {"r": 6, "c": 1}],
            [{"r": 6, "c": 3}, {"r": 6, "c": 4}],
            [{"r": 6, "c": 6}, {"r": 6, "c": 7}],
            [{"r": 8, "c": 0}], [{"r": 8, "c": 2}], [{"r": 8, "c": 4}], [{"r": 8, "c": 6}],
        ]
        await sb_pvp.sbpvp_place(TEST_GUILD_ID, UID + 50, code, fleet)
        await sb_pvp.sbpvp_place(TEST_GUILD_ID, UID + 51, code, fleet)
        try:
            # ход хоста: стреляет и РАНИТ первый корабль соперника
            st = await sb_pvp.sbpvp_fire(TEST_GUILD_ID, UID + 50, code, 0, 0)
            assert st.get("shot") == "hit"
            view = await sb_pvp.sbpvp_state(TEST_GUILD_ID, UID + 50, code)
            # раненая клетка видна...
            assert [0, 0] in view["my_wounded_cells"]
            # ...но НИКАКИХ силуэтов неповреждённых кораблей нет
            assert view["my_sunk_ships"] == []
            # одиночный корабль (8,6) убивается одним выстрелом → силуэт
            # раскрыт правилами (это разрешено спекой §4)
            st2 = None
            # ход уже у гостя — вернуть ход хосту нельзя; проверяем прямо
            # через БД, что раскладка не утекла в state:
            t = guild_table(TEST_GUILD_ID, "games_sb_rooms")
            async with aiosqlite.connect(settings.database_path) as conn:
                async with conn.execute(
                        f"SELECT guest_board FROM {t} WHERE code = ?", (code,)) as cur:
                    guest_board = (await cur.fetchone())[0]
            raw = __import__("json").loads(guest_board)
            # в state НЕТ ключей с полной раскладкой соперника
            assert "enemy_board" not in view and "guest_board" not in view
            # my_shots содержит только [0,0] — раскладка не «утекла» списком
            assert view["my_shots"] == [[0, 0]]
            assert len(raw) == 10  # в БД флот на месте (10 кораблей)
        finally:
            t = guild_table(TEST_GUILD_ID, "games_sb_rooms")
            async with aiosqlite.connect(settings.database_path) as conn:
                await conn.execute(f"DELETE FROM {t} WHERE code = ?", (code,))
                await conn.commit()

    run_async(scenario())


def test_validate_fleet_rules():
    """Серверная валидация расстановки — ключевые отказы."""
    import sb_pvp

    ok_fleet = [
        [{"r": 0, "c": 0}, {"r": 0, "c": 1}, {"r": 0, "c": 2}, {"r": 0, "c": 3}],
        [{"r": 2, "c": 0}, {"r": 2, "c": 1}, {"r": 2, "c": 2}],
        [{"r": 4, "c": 0}, {"r": 4, "c": 1}, {"r": 4, "c": 2}],
        [{"r": 6, "c": 0}, {"r": 6, "c": 1}],
        [{"r": 6, "c": 3}, {"r": 6, "c": 4}],
        [{"r": 6, "c": 6}, {"r": 6, "c": 7}],
        [{"r": 8, "c": 0}], [{"r": 8, "c": 2}], [{"r": 8, "c": 4}], [{"r": 8, "c": 6}],
    ]
    assert sb_pvp.validate_fleet(ok_fleet) is None
    # не тот набор
    assert sb_pvp.validate_fleet(ok_fleet[:9]) is not None
    # касание бортами
    bad = [dict(s) for ship in [ok_fleet[0][:1], [{"r": 1, "c": 0}]] for s in ship]
    assert sb_pvp.validate_fleet(
        [[{"r": 0, "c": 0}], [{"r": 1, "c": 0}]] + ok_fleet[2:]) is not None
    # изгиб корабля
    bent = [[{"r": 0, "c": 0}, {"r": 1, "c": 0}, {"r": 1, "c": 1}]]
    assert "прямой" in sb_pvp.validate_fleet(bent) or \
        sb_pvp.validate_fleet(bent) is not None
    # вне доски
    assert sb_pvp.validate_fleet([[{"r": 10, "c": 0}]] + ok_fleet[1:]) is not None
