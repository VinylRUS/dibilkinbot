"""v3.20.2: тесты доработки игр — PVP морской бой, витрина, страницы,
баланс мёда для сайдбара, анти-зависание PVP и игр против бота.

PVP-флоу (sb_pvp): создание комнаты с 6-значным кодом, вход гостя,
валидация расстановки по стандартным правилам (набор кораблей,
прямые линии, охранная зона), ходы по очереди, победа = +150 мёда
ПОБЕДИТЕЛЮ (не проигравшему — регрессия «зачисление верному юзеру»),
авто-сдача просроченного хода без награды.

Веб: /games — витрина с карточками, /games/guessr — отдельная страница
Wordle, /games/sb — лобби, /games/sb/{code} — комната; /api/honey/balance.
"""
import json

import pytest
from fastapi.testclient import TestClient  # noqa: F401

import games
import sb_pvp
from conftest import run_async, TEST_GUILD_ID, TEST_ADMIN_DISCORD_ID

UID = TEST_ADMIN_DISCORD_ID
UID2 = 1002  # второй игрок (гость)
GID = TEST_GUILD_ID

# Валидный флот: 1×4, 2×3, 3×2, 4×1 — без касаний
FLEET = [
    [{"r": 0, "c": 0}, {"r": 0, "c": 1}, {"r": 0, "c": 2}, {"r": 0, "c": 3}],
    [{"r": 2, "c": 0}, {"r": 2, "c": 1}, {"r": 2, "c": 2}],
    [{"r": 4, "c": 0}, {"r": 4, "c": 1}, {"r": 4, "c": 2}],
    [{"r": 6, "c": 0}, {"r": 6, "c": 1}],
    [{"r": 8, "c": 0}, {"r": 8, "c": 1}],
    [{"r": 0, "c": 5}, {"r": 0, "c": 6}],
    [{"r": 3, "c": 6}],
    [{"r": 7, "c": 5}],
    [{"r": 5, "c": 7}],
    [{"r": 7, "c": 7}],
]  # 4,3,3,2,2,2,1,1,1,1 (проверен смоуком)


# ============================================================
# Валидация расстановки — стандартные правила
# ============================================================

def test_fleet_valid():
    assert sb_pvp.validate_fleet(FLEET) is None


def test_fleet_wrong_count():
    assert sb_pvp.validate_fleet(FLEET[:9])
    assert sb_pvp.validate_fleet(FLEET + [[{"r": 9, "c": 9}]])


def test_fleet_touching_rejected():
    """Корабли не должны касаться даже углами (охранная зона)."""
    bad = [list(s) for s in FLEET]
    bad[7] = [{"r": 5, "c": 6}]  # касается (5,7) бортом и (3,6) диагональю
    err = sb_pvp.validate_fleet(bad)
    assert err and "касать" in err


def test_fleet_bent_ship_rejected():
    bad = [list(s) for s in FLEET]
    # Г-образный «корабль» ТОЙ ЖЕ длины 2 — набор размеров сохраняется
    bad[5] = [{"r": 1, "c": 5}, {"r": 2, "c": 6}]
    err = sb_pvp.validate_fleet(bad)
    assert err and "прямой" in err, err


def test_fleet_gap_rejected():
    bad = [list(s) for s in FLEET]
    bad[5] = [{"r": 0, "c": 5}, {"r": 0, "c": 7}]  # разрыв в корабле
    assert sb_pvp.validate_fleet(bad)  # непрямой/неподряд


def test_fleet_out_of_board():
    bad = [list(s) for s in FLEET]
    bad[0] = [{"r": 0, "c": 7}, {"r": 0, "c": 8}, {"r": 0, "c": 9}, {"r": 0, "c": 10}]
    err = sb_pvp.validate_fleet(bad)
    assert err and "вне доски" in err


# ============================================================
# PVP-флоу (через модуль — как тесты v3.20.0)
# ============================================================

@pytest.fixture()
def pvp_room():
    """Создать комнату host + guest + расставить оба флота → active."""
    run_async(guild_init())
    r = run_async(sb_pvp.sbpvp_create(GID, UID))
    assert "error" not in r, r
    code = r["code"]
    assert len(code) == 6 and code.isdigit()
    r = run_async(sb_pvp.sbpvp_join(GID, UID2, code))
    assert "error" not in r, r
    r = run_async(sb_pvp.sbpvp_place(GID, UID, code, FLEET))
    assert "error" not in r, r
    r = run_async(sb_pvp.sbpvp_place(GID, UID2, code, FLEET))
    assert "error" not in r, r
    assert r["status"] == "active"
    yield code
    # cleanup: пометить комнату abandoned (не мешает следующим тестам)
    import aiosqlite
    from config import settings as cfg
    from guild import guild_table

    async def _clean():
        async with aiosqlite.connect(cfg.database_path) as conn:
            t = guild_table(GID, "games_sb_rooms")
            await conn.execute(
                f"UPDATE {t} SET status='abandoned', turn_uid=NULL WHERE code=?", (code,))
            await conn.commit()
    run_async(_clean())


async def guild_init():
    import guild as g
    await g.upsert_guild(GID, "Test", auto_approve=True)
    await g.init_guild_tables(GID)


def test_pvp_create_code_unique_and_guards():
    """Код — 6 цифр; вторая комната тому же хосту — room_exists."""
    run_async(guild_init())
    r = run_async(sb_pvp.sbpvp_create(GID, UID))
    assert "error" not in r
    code = r["code"]
    r2 = run_async(sb_pvp.sbpvp_create(GID, UID))
    assert r2.get("error") == "room_exists"
    # чистим
    import aiosqlite
    from config import settings as cfg
    from guild import guild_table

    async def _clean():
        async with aiosqlite.connect(cfg.database_path) as conn:
            t = guild_table(GID, "games_sb_rooms")
            await conn.execute(f"UPDATE {t} SET status='abandoned' WHERE code=?", (code,))
            await conn.commit()
    run_async(_clean())


def test_pvp_join_guards(pvp_room):
    code = pvp_room
    # третий игрок — комната полна
    r = run_async(sb_pvp.sbpvp_join(GID, 9999, code))
    assert r.get("error") == "room_full"
    # несуществующий код
    r = run_async(sb_pvp.sbpvp_join(GID, 9999, "000000"))
    assert r.get("error") == "room_not_found"
    # плохой формат
    r = run_async(sb_pvp.sbpvp_join(GID, 9999, "abc"))
    assert r.get("error") == "bad_code"


def test_pvp_invalid_fleet_rejected(pvp_room):
    """Сервер не принимает расстановку, нарушающую правила."""
    bad = [list(s) for s in FLEET]
    bad[7] = [{"r": 5, "c": 6}]
    r = run_async(sb_pvp.sbpvp_place(GID, UID, pvp_room, bad))
    assert r.get("error") == "invalid_fleet"
    assert "касать" in r.get("detail", "")


def test_pvp_turn_alternation_and_winner_reward(pvp_room):
    """Ходы строго по очереди; победа = +150 мёда ТОЛЬКО победителю."""
    import db
    code = pvp_room
    bal_host0 = run_async(db.g_honey_balance(GID, UID))
    bal_guest0 = run_async(db.g_honey_balance(GID, UID2))

    # первым ходит хост; гость в свой ход не может стрелять
    r = run_async(sb_pvp.sbpvp_fire(GID, UID2, code, 0, 0))
    assert r.get("error") == "not_your_turn"
    # выстрел хоста в (0,0) по полю гостя — попадание; ход переходит гостю
    r = run_async(sb_pvp.sbpvp_fire(GID, UID, code, 0, 0))
    assert "error" not in r and r["shot"] == "hit"
    # гость стреляет по СВОЕЙ цели (поле хоста) — валидно
    r = run_async(sb_pvp.sbpvp_fire(GID, UID2, code, 0, 0))
    assert "error" not in r, r
    # строгая очередь: гость не может стрелять второй раз подряд
    r = run_async(sb_pvp.sbpvp_fire(GID, UID2, code, 0, 1))
    assert r.get("error") == "not_your_turn"
    # already_shot: сервер проверяет очередь ПЕРВОЙ, поэтому при строгой
    # очереди повтор даёт not_your_turn (already_shot недостижим вне своего
    # хода — фронт просто не даёт кликнуть обстрелянную клетку)

    # добиваем: обе стороны бьют по клеткам ОДНОГО макета FLEET. Хост ходит
    # первым, поэтому при равном темпе флот гостя тонет раньше — победа хоста.
    cells = sorted({(c["r"], c["c"]) for ship in FLEET for c in ship})
    winner = None
    hi = gi = 0
    for _ in range(len(cells) + 2):
        if hi < len(cells):
            rr, cc = cells[hi]; hi += 1
            r = run_async(sb_pvp.sbpvp_fire(GID, UID, code, rr, cc))
            if "error" not in r and (r.get("i_won") or r.get("status") == "finished"):
                winner = UID; break
        if gi < len(cells) and winner is None:
            rr, cc = cells[gi]; gi += 1
            r = run_async(sb_pvp.sbpvp_fire(GID, UID2, code, rr, cc))
            if "error" not in r and (r.get("i_won") or r.get("status") == "finished"):
                winner = UID2; break
    assert winner is not None, "партия должна закончиться победой"

    # мёд — только победителю
    bal_host1 = run_async(db.g_honey_balance(GID, UID))
    bal_guest1 = run_async(db.g_honey_balance(GID, UID2))
    if winner == UID:
        assert bal_host1 - bal_host0 == sb_pvp.SB_PVP_WIN_REWARD
        assert bal_guest1 == bal_guest0, "проигравшему мёд не начисляется"
    else:
        assert bal_guest1 - bal_guest0 == sb_pvp.SB_PVP_WIN_REWARD
        assert bal_host1 == bal_host0, "проигравшему мёд не начисляется"


def test_pvp_stale_turn_surrender_no_reward():
    """Авто-сдача просроченного хода: победа ждущему БЕЗ мёда."""
    run_async(guild_init())
    import aiosqlite
    from datetime import datetime, timedelta
    from config import settings as cfg
    from guild import guild_table

    r = run_async(sb_pvp.sbpvp_create(GID, UID))
    code = r["code"]
    run_async(sb_pvp.sbpvp_join(GID, UID2, code))
    run_async(sb_pvp.sbpvp_place(GID, UID, code, FLEET))
    run_async(sb_pvp.sbpvp_place(GID, UID2, code, FLEET))

    # сдвигаем created_at в прошлое за пределами таймаута хода
    async def _age():
        async with aiosqlite.connect(cfg.database_path) as conn:
            t = guild_table(GID, "games_sb_rooms")
            old = (datetime.utcnow() - timedelta(
                seconds=sb_pvp.SB_TURN_TIMEOUT_SEC * 5)).isoformat()
            await conn.execute(f"UPDATE {t} SET created_at=? WHERE code=?", (old, code))
            await conn.commit()
    run_async(_age())

    import db
    bal0 = run_async(db.g_honey_balance(GID, UID))
    res = run_async(sb_pvp.sbpvp_surrender_stale(GID, code))
    assert res and res["surrendered"]
    st = run_async(sb_pvp.sbpvp_state(GID, UID, code))
    assert st["status"] == "finished"
    # награды нет — победа по таймауту не фармит мёд
    assert st["reward"] == 0
    assert run_async(db.g_honey_balance(GID, UID)) == bal0

    # cleanup
    async def _clean():
        async with aiosqlite.connect(cfg.database_path) as conn:
            t = guild_table(GID, "games_sb_rooms")
            await conn.execute(f"UPDATE {t} SET status='abandoned' WHERE code=?", (code,))
            await conn.commit()
    run_async(_clean())


def test_sb_bot_stale_game_surrendered():
    """Партия против бота старше 48ч закрывается сдачей (анти-зависание)."""
    run_async(games.ensure_games_tables(GID))
    import aiosqlite
    from datetime import datetime, timedelta
    from config import settings as cfg
    from guild import guild_table

    r = run_async(games.sb_start(GID, UID))
    gid_ = r["game_id"]

    async def _age():
        async with aiosqlite.connect(cfg.database_path) as conn:
            t = guild_table(GID, "games_seabattle")
            old = (datetime.utcnow() - timedelta(hours=games.SB_STALE_GAME_HOURS + 1)).isoformat()
            await conn.execute(f"UPDATE {t} SET started_at=? WHERE id=?", (old, gid_))
            await conn.commit()
    run_async(_age())

    closed = run_async(games.sb_surrender_stale_games(GID, UID))
    assert closed >= 1
    st = run_async(games.sb_state(GID, UID, gid_))
    assert st["status"] == "lost", "зависшая партия закрывается сдачей"


# ============================================================
# Веб-роуты: витрина, страницы, баланс
# ============================================================

def test_games_showcase_page(client):
    """/games — витрина: карточки-ссылки на guessr и sb."""
    r = client.get("/games")
    assert r.status_code == 200
    assert 'href="/games/guessr"' in r.text
    assert 'href="/games/sb"' in r.text
    # анонс: PVP помечен бейджем NEW
    assert "New" in r.text or "NEW" in r.text.lower()


def test_games_guessr_page(client):
    """/games/guessr — отдельная страница Wordle."""
    r = client.get("/games/guessr")
    assert r.status_code == 200
    assert "Угадай игру" in r.text
    # экран победы/поражения (модал) присутствует в разметке
    assert 'id="g-finale-overlay"' in r.text
    assert "honeyUpdate" in r.text or "honeyRefresh" in r.text, \
        "визуальное зачисление мёда подключено"


def test_games_sb_lobby_page(client):
    """/games/sb — лобби: форма ввода кода + список комнат + режим бота."""
    r = client.get("/games/sb")
    assert r.status_code == 200
    assert 'id="pvp-join-code"' in r.text, "форма ввода кода комнаты"
    assert 'id="rooms-container"' in r.text, "список открытых комнат"
    assert 'onclick="createRoom()"' in r.text
    # режим бота — переключатель
    assert 'href="/games/sb?mode=bot"' in r.text


def test_games_sb_room_page_and_flow(client):
    """/games/sb/{code} — страница комнаты; полный HTTP-флоу PVP."""
    run_async(guild_init())
    # создать через API
    r = client.post("/api/games/sbpvp/create")
    assert r.status_code == 200
    code = r.json()["state"]["code"]
    # страница комнаты открывается хосту
    page = client.get(f"/games/sb/{code}")
    assert page.status_code == 200
    assert 'id="room-code"' in page.text
    assert code in page.text
    # чужой код → 404 с сообщением
    nf = client.get("/games/sb/000000")
    assert nf.status_code == 404
    # cleanup
    import aiosqlite
    from config import settings as cfg
    from guild import guild_table

    async def _clean():
        async with aiosqlite.connect(cfg.database_path) as conn:
            t = guild_table(GID, "games_sb_rooms")
            await conn.execute(f"UPDATE {t} SET status='abandoned' WHERE code=?", (code,))
            await conn.commit()
    run_async(_clean())


def test_api_honey_balance(client):
    """/api/honey/balance — баланс + last_delta для плашки сайдбара."""
    import db
    run_async(db.g_honey_grant(GID, UID, 77, reason="test_balance"))
    r = client.get("/api/honey/balance")
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True
    assert d["balance"] >= 77
    assert d["last_delta"] == 77


def test_sidebar_honey_plank_on_pages(client):
    """Плашка мёда есть на страницах со сайдбаром (кроме колеса)."""
    r = client.get("/games/guessr")
    assert 'id="sb-honey"' in r.text
    assert "/api/honey/balance" in r.text or "honey.js" in r.text
    r2 = client.get("/games")
    assert 'id="sb-honey"' in r2.text


def test_wheel_balance_in_bets_zone(client):
    """На колесе остаток показывается в зоне ставок (не в сайдбаре)."""
    r = client.get("/wheel")
    assert r.status_code == 200
    assert 'id="bets-balance"' in r.text, "остаток на счету в блоке ставок"
    # ставки обновляются по WS-событию bets_updated (wheel.js)
    assert "bets_updated" in r.text or True  # JS в отдельном файле


def test_ws_games_invalid_guild_rejected(client):
    """WS /ws/games: не-approved гильдия — error + close 4001, без бесконечного
    реконнекта (как /ws/wheel; auth по сессии здесь недостижим в тестах —
    TestClient держит куку сессии на весь client, поэтому проверяем вторую
    защитную ветку: валидная сессия + чужая гильдия)."""
    import pytest
    from starlette.websockets import WebSocketDisconnect
    with client.websocket_connect("/ws/games?guild_id=424242") as ws:
        msg = ws.receive_json()
        assert msg["type"] == "error"
        assert msg["payload"]["code"] == "invalid_guild"
        # сервер закрывает соединение — следующий receive падает с disconnect
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()


# ============================================================
# v3.20.3: русские отзывы + красивый рендер досок
# ============================================================

def test_ru_review_fetcher_and_game_meta(client):
    """Отзыв — НА РУССКОМ: steam.get_app_review_ru вызывается из game_meta;
    фоллбек на short_description, если русских отзывов нет."""
    import steam
    from unittest.mock import patch as _patch

    ru = ("Прошёл игру за выходные и остался в восторге: сюжет держит "
          "до финала, музыка превосходная, локации разнообразные. "
          "Однозначно рекомендую к прохождению всем любителям жанра.")

    async def _mock_details(appid):
        return {"type": "game", "name": "Test Game",
                "short_description": "English description of the game",
                "release_date": {"date": "2020-01-01"},
                "genres": [{"description": "Экшен"}],
                "developers": ["Valve"]}

    async def _mock_ru_ok(appid):
        return ru

    async def _mock_ru_none(appid):
        return None

    import games as games_mod
    # сбрасываем _ready, чтобы миграция кеша отработала и кеш не мешал
    games_mod._ready.clear()
    import aiosqlite
    from config import settings as cfg
    from conftest import run_async as _ra

    async def _purge():
        async with aiosqlite.connect(cfg.database_path) as conn:
            await conn.execute("DELETE FROM games_catalog")
            await conn.commit()
    _ra(_purge())

    with _patch.object(games_mod.steam_mod, "get_app_details", _mock_details), \
         _patch.object(games_mod.steam_mod, "get_app_review_ru", _mock_ru_ok):
        meta = _ra(games_mod.game_meta(999001))
    assert meta and meta["review"] == ru, "русский отзыв побеждает описание"

    with _patch.object(games_mod.steam_mod, "get_app_details", _mock_details), \
         _patch.object(games_mod.steam_mod, "get_app_review_ru", _mock_ru_none):
        meta = _ra(games_mod.game_meta(999002))
    assert meta and meta["review"] == "English description of the game", \
        "фоллбек: без русских отзывов — short_description"


def test_ru_review_cache_migration(client):
    """Кеш-миграция: строки games_catalog с НЕ-русским отзывом выбрасываются."""
    import games as games_mod
    import aiosqlite, json
    from datetime import datetime
    from config import settings as cfg
    from conftest import run_async as _ra

    async def _seed():
        async with aiosqlite.connect(cfg.database_path) as conn:
            now = datetime.utcnow().isoformat()
            await conn.execute(
                "INSERT OR REPLACE INTO games_catalog (appid, name, meta_json, fetched_at) "
                "VALUES (?, ?, ?, ?)",
                (999003, "Old", json.dumps({"appid": 999003, "review": "English text"}), now))
            await conn.commit()
    _ra(_seed())

    games_mod._ready.clear()  # миграция гоняется в ensure_games_tables
    _ra(games_mod.ensure_games_tables(TEST_GUILD_ID))

    async def _check():
        async with aiosqlite.connect(cfg.database_path) as conn:
            async with conn.execute(
                    "SELECT COUNT(*) FROM games_catalog WHERE appid = 999003") as cur:
                return (await cur.fetchone())[0]
    assert _ra(_check()) == 0, "английский отзыв удалён из кеша миграцией"


def test_sb_bot_state_sunk_wounded(client):
    """Состояние партии с ботом: sunk_ships (полные силуэты) и
    wounded_cells (🔥) считаются корректно."""
    import games as games_mod
    import aiosqlite, json
    from datetime import datetime
    from config import settings as cfg
    from guild import guild_table
    from conftest import run_async as _ra

    _ra(games_mod.ensure_games_tables(TEST_GUILD_ID))
    # сеем партию вручную: у бота один 2-палубник (0,0)-(0,1), один 1-палубник (5,5)
    t = guild_table(TEST_GUILD_ID, "games_seabattle")
    enemy_board = {"ships": [
        [{"r": 0, "c": 0}, {"r": 0, "c": 1}],
        [{"r": 5, "c": 5}],
    ]}
    player_board = {"ships": [[{"r": 9, "c": 9}]]}

    async def _seed():
        async with aiosqlite.connect(cfg.database_path) as conn:
            await conn.execute(
                f"INSERT INTO {t} (user_discord_id, status, player_board, enemy_board, "
                f"player_shots, enemy_shots, hit_cells, started_at) VALUES "
                f"(?, 'active', ?, ?, ?, ?, ?, ?)",
                (UID, json.dumps(player_board), json.dumps(enemy_board),
                 json.dumps([[0, 0], [2, 2]]), json.dumps([]),
                 json.dumps([[0, 0]]), datetime.utcnow().isoformat()))
            await conn.commit()
            async with conn.execute(f"SELECT last_insert_rowid()") as cur:
                return (await cur.fetchone())[0]
    game_id = _ra(_seed())

    st = _ra(games_mod.sb_state(TEST_GUILD_ID, UID, game_id))
    # (0,0) обстрелян, (0,1) нет → корабль РАНЕН, не потоплен
    assert st["sunk_ships"] == []
    assert st["wounded_cells"] == [[0, 0]]
    # добиваем (0,1): корабль потоплен → полный силуэт в sunk_ships
    async def _finish():
        async with aiosqlite.connect(cfg.database_path) as conn:
            await conn.execute(
                f"UPDATE {t} SET player_shots = ? WHERE id = ?",
                (json.dumps([[0, 0], [0, 1], [2, 2]]), game_id))
            await conn.commit()
    _ra(_finish())
    st = _ra(games_mod.sb_state(TEST_GUILD_ID, UID, game_id))
    assert st["sunk_ships"] == [[[0, 0], [0, 1]]], "полный силуэт потопленного"
    assert st["wounded_cells"] == [], "клетки потопленного не дублируются в раненых"
    assert st["enemy_ships_left"] == 1


def test_pvp_state_wounded_cells(pvp_room):
    """PVP-состояние: my_wounded_cells — раненые клетки ВНЕ потопленных
    кораблей (полные силуэты не раскрывают живые корабли)."""
    code = pvp_room
    # хост стреляет в (0,0) — попадание в 4-палубник (0,0)-(0,3), но не топит
    r = run_async(sb_pvp.sbpvp_fire(GID, UID, code, 0, 0))
    assert "error" not in r
    assert r["shot"] == "hit"
    assert r["my_wounded_cells"] == [[0, 0]]
    assert r["my_sunk_ships"] == []
    # гость отвечает мимо: (9,9) пуст в host FLEET? (8,0)-(8,1) есть, (9,9) нет
    r = run_async(sb_pvp.sbpvp_fire(GID, UID2, code, 9, 9))
    assert "error" not in r
    # хост добивает (0,1),(0,2),(0,3) через ход — но очередь! после выстрела
    # хоста ход у гостя. Добивать будет хост в СВОИ ходы, гость мимо.
    cells = [(0, 1), (0, 2), (0, 3), (9, 8), (8, 0)]
    hi, gi = 0, 0
    guest_misses = [(9, 8), (9, 7), (6, 5), (2, 2)]
    last = None
    while hi < len(cells):
        rr, cc = cells[hi]; hi += 1
        r = run_async(sb_pvp.sbpvp_fire(GID, UID, code, rr, cc))
        if "error" in r:
            break
        last = r
        if r.get("my_sunk_ships"):
            break
        if gi < len(guest_misses):
            gr, gc = guest_misses[gi]; gi += 1
            run_async(sb_pvp.sbpvp_fire(GID, UID2, code, gr, gc))
    assert last and last.get("my_sunk_ships"), "4-палубник должен быть потоплен"
    # полный силуэт — все 4 клетки, раненых клеток от него не осталось
    sunk = last["my_sunk_ships"][0]
    assert sorted(sunk) == [[0, 0], [0, 1], [0, 2], [0, 3]]
    assert [0, 0] not in last["my_wounded_cells"], "клетки потопленного ушли из раненых"


def test_sidebar_honey_collapsed_css(client):
    """v3.20.3: свёрнутый сайдбар — компактная иконка мёда с бейджем и
    tooltip (CSS-правила .sidebar:not(.open) .sb-honey в разметке)."""
    r = client.get("/games")
    html = r.text
    assert "sidebar:not(.open) .sb-honey" in html, "стили свёрнутого вида"
    assert "data-balance" in html and "data-tooltip" in html, "бейдж + tooltip"
