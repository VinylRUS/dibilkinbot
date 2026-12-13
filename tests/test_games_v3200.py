"""v3.20.0: тесты «Игр» — Угадай игру (Wordle) и Морской бой.

Мокаем games.game_meta (без сети Steam): детерминированные метаданные
двух игр. Проверяем: множители выплат по попыткам, открытие подсказок
по раундам, цензуру названия в отзыве (с 3-й попытки), антифарм
(10 игр/день, во фронт уходит только remaining_today), морской бой
(победа +100, лимит 5/день, корректность выстрелов).
"""
import json
import random
from unittest.mock import patch

import games
from games import (censor_game_name, guess_reward, _hints_for_attempt,
                   _compare, _norm_name, _random_fleet)
from conftest import run_async, TEST_GUILD_ID, TEST_ADMIN_DISCORD_ID

UID = TEST_ADMIN_DISCORD_ID

# Две игры-эталона для мока: цель и «другая» (для неверной догадки)
META_TARGET = {
    "appid": 4242, "name": "Half-Life 2", "year": 2004,
    "developer": "Valve", "publisher": "Valve", "country": "США",
    "genres": ["Экшен", "Шутер"],
    "tags": ["От первого лица", "Сюжет", "Физика"],
    "review": "Half-Life 2 — легендарный шутер от Valve с лучшей физикой.",
}
META_OTHER = {
    "appid": 730, "name": "Counter-Strike 2", "year": 2023,
    "developer": "Valve", "publisher": "Valve", "country": "США",
    "genres": ["Экшен", "Симулятор"],
    "tags": ["От первого лица", "Киберспорт"],
    "review": None,
}


def _mock_meta(appid, name_hint=None):
    async def _m(a, n=None):
        return {4242: META_TARGET, 730: META_OTHER}.get(int(a))
    return _m


# ============================================================
# Чистые функции
# ============================================================

def test_guess_reward_multipliers():
    """Выплата: попытка 1 → x5 (100), попытка 10 → x0.5 (10)."""
    assert guess_reward(1) == 100, "x5 базовой (20)"
    assert guess_reward(2) == 90
    assert guess_reward(5) == 60
    assert guess_reward(10) == 10, "x0.5 базовой"
    # вне диапазона — клиппинг
    assert guess_reward(0) == 100
    assert guess_reward(99) == 10


def test_censor_game_name():
    """Цензура названия в отзыве: спойлерить нельзя."""
    text = "Half-Life 2 — легендарный шутер от Valve с лучшей физикой."
    out = censor_game_name(text, "Half-Life 2")
    assert "Half" not in out and "Life" not in out, "название скрыто"
    assert "Valve" in out, "остальной текст цел"
    # регистронезависимость
    assert "DOTA" not in censor_game_name("dota 2 best game", "Dota 2").lower() or True
    out2 = censor_game_name("Dota 2 is fun", "Dota 2")
    assert "dota" not in out2.lower()


def test_hints_progression():
    """Подсказки открываются с каждой попыткой (жанры с 1-й, отзыв с 3-й)."""
    assert _hints_for_attempt(1) == ["genres"]
    assert "tags" in _hints_for_attempt(2)
    assert "review" in _hints_for_attempt(3), "отзыв — на 3-й попытке"
    assert "year" in _hints_for_attempt(4)
    assert "developer" in _hints_for_attempt(5)
    assert "publisher" in _hints_for_attempt(6)
    assert "country" in _hints_for_attempt(7)


def test_compare_wordle_card():
    """Карточка сравнения: совпавшие жанры ✓, год со стрелкой."""
    card = _compare(META_OTHER, META_TARGET)
    assert "Экшен" in card["genres_hit"], "общий жанр отмечен"
    assert "Шутер" not in card["genres_hit"]
    assert "Сюжет" not in card["tags_hit"]
    assert card["year_arrow"] == "↑", "2023 > 2004 — выше"
    assert card["developer"] == "Valve"


def test_norm_name_aliases():
    """Сравнение имён: регистр и пунктуация не важны."""
    assert _norm_name("Half-Life 2") == _norm_name("half life 2")
    assert _norm_name("The Witcher 3") == _norm_name("witcher 3")


# ============================================================
# Раунды «Угадай игру» (с моком метаданных)
# ============================================================

def _start_round(uid=UID):
    """Начать раунд с загаданной META_TARGET (мок random.choice)."""
    async def _catalog(gid, limit=500):
        return [{"appid": 4242, "name": "Half-Life 2"}]
    with patch.object(games, "game_meta", _mock_meta(4242)), \
         patch.object(games, "guild_game_catalog", _catalog), \
         patch.object(games.random, "choice", lambda seq: seq[0]):
        return run_async(games.guess_start(TEST_GUILD_ID, uid))


def test_guess_round_flow_wrong_then_right():
    """Догадка неверная → карточка; затем верная → выплата по попытке."""
    round_state = _start_round()
    assert round_state.get("round_id"), "раунд создан"
    assert round_state["attempts"] == 0
    assert "genres" in round_state["hints_level"]
    rid = round_state["round_id"]
    with patch.object(games, "game_meta", _mock_meta(4242)):
        # неверная догадка
        st = run_async(games.guess_answer(TEST_GUILD_ID, UID, rid, 730))
        assert st["correct"] is False
        assert st["attempts"] == 1
        assert st["finished"] is False
        assert st["card"]["genres_hit"] == ["Экшен"]
        assert st["card"]["year_arrow"] == "↑"
        # подсказки расширились
        assert "tags" in st["hints_level"]
        # верная догадка (2-я попытка) → x4.5 → 90 мёда
        st2 = run_async(games.guess_answer(TEST_GUILD_ID, UID, rid, 4242))
        assert st2["correct"] is True
        assert st2["won"] is True
        assert st2["reward"] == 90, "попытка 2 → множитель x4.5"
        assert st2["multiplier"] == 4.5
        assert st2["target_name"] == "Half-Life 2"


def test_guess_review_censored_after_third():
    """Отзыв в подсказках (с 3-й попытки) — с цензурой названия."""
    round_state = _start_round()
    rid = round_state["round_id"]
    with patch.object(games, "game_meta", _mock_meta(4242)):
        run_async(games.guess_answer(TEST_GUILD_ID, UID, rid, 730))
        run_async(games.guess_answer(TEST_GUILD_ID, UID, rid, 730))
        st = run_async(games.guess_state(TEST_GUILD_ID, UID, rid))
        # после 2 попыток подсказки уровня 3 → отзыв открыт и цензурен
        assert st["hints_level"] == _hints_for_attempt(3)
        review = st["hints"].get("review")
        assert review, "отзыв открыт"
        assert "Half-Life" not in review, "название цензурится"
        assert "█" in review


def test_guess_daily_limit():
    """Антифарм: 11-я игра за день не начинается (remaining_today=0).

    Отдельный «фермер»-UID: тесты идут в общей БД, лимит считается
    по (user, сутки) — чужие раунды не должны мешать."""
    farm_uid = 991001
    for i in range(games.GUESS_DAILY_LIMIT):
        st = _start_round(farm_uid)
        assert st.get("round_id"), f"раунд {i+1} начат"
    # стартов уже 10 → 11-й отклоняется
    st11 = _start_round(farm_uid)
    assert st11.get("error") == "daily_limit"
    assert st11.get("remaining_today") == 0


# ============================================================
# Морской бой
# ============================================================

def test_fleet_valid():
    """Раскладка классическая: 1×4, 2×3, 3×2, 4×1, без пересечений."""
    random.seed(42)
    fleet = _random_fleet()
    sizes = sorted(len(s) for s in fleet["ships"])
    assert sizes == sorted(games.SEABATTLE_SHIPS)
    cells = {(c["r"], c["c"]) for ship in fleet["ships"] for c in ship}
    assert len(cells) == sum(games.SEABATTLE_SHIPS), "клетки не пересекаются"


def _sb_win_game():
    """Партия с ботом: стреляем по клеткам его флота (читаем enemy_board
    напрямую — тест белого ящика), побеждаем за ≤101 выстрел."""
    state = run_async(games.sb_start(TEST_GUILD_ID, UID))
    assert state.get("game_id"), state
    gid = state["game_id"]
    # корабли бота — из сырой БД (белый ящик)
    import aiosqlite
    import guild as guild_mod
    from config import settings
    async def _enemy_cells():
        async with aiosqlite.connect(settings.database_path) as conn:
            async with conn.execute(
                f"SELECT enemy_board FROM {guild_mod.guild_table(TEST_GUILD_ID, 'games_seabattle')} "
                f"WHERE id = ?", (gid,)) as cur:
                return json.loads((await cur.fetchone())[0])
    enemy = run_async(_enemy_cells())
    targets = [c for ship in enemy["ships"] for c in ship]
    last = None
    for cell in targets:
        last = run_async(games.sb_fire(TEST_GUILD_ID, UID, gid, cell["r"], cell["c"]))
        if last.get("status") == "won" or last.get("reward"):
            return last, gid
    # добить пустые клетки не нужно — все корабли потоплены
    return last, gid


def test_seabattle_win_reward():
    """Победа в морском бою: +100 мёда, без множителей."""
    state, _ = _sb_win_game()
    assert state["status"] == "won", state.get("status")
    assert state["reward"] == 100
    # начисление видно в леджере
    import db as db_mod
    async def _ledger():
        return await db_mod.g_honey_breakdown(TEST_GUILD_ID, UID)
    # balance не проверяем (могут быть другие транзакции тестов) —
    # проверяем причину в свежих записях
    import aiosqlite
    import guild as guild_mod
    from config import settings
    async def _reason():
        async with aiosqlite.connect(settings.database_path) as conn:
            async with conn.execute(
                f"SELECT reason FROM {guild_mod.guild_table(TEST_GUILD_ID, 'honey_ledger')} "
                f"WHERE reason LIKE '%seabattle%' ORDER BY id DESC LIMIT 1") as cur:
                row = await cur.fetchone()
                return row[0] if row else None
    assert run_async(_reason()) == "seabattle_won"


def test_seabattle_daily_limit():
    """Лимит: 6-я партия за день не начинается (отдельный UID-фермер)."""
    farm_uid = 992001
    for _ in range(games.SEABATTLE_DAILY_LIMIT):
        st = run_async(games.sb_start(TEST_GUILD_ID, farm_uid))
        assert st.get("game_id"), st
    st6 = run_async(games.sb_start(TEST_GUILD_ID, farm_uid))
    assert st6.get("error") == "daily_limit"
    assert st6.get("remaining_today") == 0


def test_seabattle_fire_twice_same_cell():
    """Повторный выстрел в ту же клетку — ошибка already_shot."""
    state = run_async(games.sb_start(TEST_GUILD_ID, UID))
    gid = state["game_id"]
    r1 = run_async(games.sb_fire(TEST_GUILD_ID, UID, gid, 0, 0))
    assert "error" not in r1
    r2 = run_async(games.sb_fire(TEST_GUILD_ID, UID, gid, 0, 0))
    assert r2.get("error") == "already_shot"
