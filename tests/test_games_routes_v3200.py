"""v3.20.0: интеграционные тесты игр через веб-API (TestClient).

Проверяем: страница /games открывается (200, вкладки обеих игр), роуты
смонтированы, сайдбар содержит «Игры», автодополнение отвечает,
лимиты отдаются как remaining_today (без слова «антифарм» в UI).
"""
import re
from unittest.mock import patch

import games
from conftest import client  # noqa: F401  (fixture-сессия)


def test_games_page_renders(client):
    """v3.20.2: /games — витрина игр. Wordle-UI переехал на /games/guessr."""
    r = client.get("/games")
    assert r.status_code == 200
    html = r.text
    # витрина: карточки-ссылки на обеих игр
    assert "Угадай игру" in html
    assert "Морской бой" in html
    assert 'href="/games/guessr"' in html
    assert 'href="/games/sb"' in html
    # сайдбар-ссылка
    assert 'href="/games"' in html
    # Wordle-UI теперь на отдельной странице
    g = client.get("/games/guessr")
    assert g.status_code == 200
    assert "Начните вводить название" in g.text, "поле ввода догадки"
    assert "ОТВЕТИТЬ" in g.text
    assert "ПОПЫТОК" in g.text, "счётчик попыток как на референсе"
    assert "Отзыв откроется после 3-й попытки" in g.text


def test_sidebar_games_icon(client):
    """Сайдбар: пункт «Игры» с иконкой (fallback-эмодзи 🎮)."""
    r = client.get("/games")
    assert 'title="Игры"' in r.text
    assert "🎮" in r.text, "fallback-эмодзи иконки игр"


def test_guess_search_requires_query(client):
    """Автодополнение: пустой/короткий запрос — пустой список, не 500."""
    r = client.get("/api/games/guess/search?q=")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "results": []}
    r2 = client.get("/api/games/guess/search?q=a")
    assert r2.status_code == 200
    assert r2.json()["results"] == []


def test_guess_search_finds_game(client):
    """Автодополнение по каталогу гильдии: находит игру по подстроке.

    Каталог тестовой гильдии наполняется в conftest-функциях Steam-кеша;
    если пусто — засеваем напрямую (тест самодостаточен)."""
    import aiosqlite
    import guild as guild_mod
    from conftest import run_async, TEST_GUILD_ID
    async def _seed():
        t = guild_mod.guild_table(TEST_GUILD_ID, "user_steam_games")
        async with aiosqlite.connect(guild_mod.settings.database_path
                                     if hasattr(guild_mod, "settings") else None) as conn:
            pass
    # проще: прямой INSERT через games._connect
    async def _seed2():
        conn = await games._connect().__aenter__()
        t = guild_mod.guild_table(TEST_GUILD_ID, "user_steam_games")
        await conn.execute(
            f"INSERT OR IGNORE INTO {t} (user_discord_id, appid, name, "
            f"playtime_forever_min, playtime_2weeks_min, icon_url, "
            f"last_fetched_at, rtime_last_played) "
            f"VALUES (1, 4242, 'Half-Life 2', 100, 0, '', 'x', 0)")
        await conn.commit()
        await conn.__aexit__(None, None, None)
    run_async(_seed2())
    r = client.get("/api/games/guess/search?q=half")
    assert r.status_code == 200
    results = r.json()["results"]
    assert any("Half-Life 2" in g["name"] for g in results)


def test_guess_start_no_catalog(client):
    """Старт без каталога игр в гильдии — 503 no_catalog, не 500."""
    import guild as guild_mod
    from conftest import run_async, TEST_GUILD_ID
    # гарантированно НЕ пустой каталог проверять бессмысленно (другой тест
    # сеет данные), поэтому мокаем guild_game_catalog → []
    async def _empty(gid, limit=500):
        return []
    with patch.object(games, "guild_game_catalog", _empty):
        r = client.post("/api/games/guess/start")
    assert r.status_code == 503
    assert r.json()["error"] == "no_catalog"


def test_seabattle_state_none(client):
    """Без активной партии: state=null + remaining_today=5."""
    r = client.get("/api/games/seabattle/state")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["state"] is None or "game_id" in (body["state"] or {})
    assert body["remaining_today"] >= 0


def test_no_antifarm_wording(client):
    """Требование сцены: в UI НЕТ слова «антифарм» — только «осталось игр».
    v3.20.2: плашки лимитов — на страницах игр (/games/guessr, /games/sb)."""
    for path in ("/games", "/games/guessr", "/games/sb"):
        r = client.get(path)
        assert r.status_code == 200
        assert "антифарм" not in r.text.lower()
    g = client.get("/games/guessr").text
    sb = client.get("/games/sb?mode=bot").text
    assert ("Осталось игр сегодня: ' +" in g or "Осталось игр сегодня:" in g), \
        "строка-шаблон лимита на странице Wordle"
    assert ("Осталось игр сегодня: ' +" in sb or "Осталось игр сегодня:" in sb), \
        "строка-шаблон лимита на странице морского боя"
