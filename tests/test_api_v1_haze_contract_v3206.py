"""v3.20.6: контракт /api/v1 для внешних клиентов (сверка с виджетом Haze).

Покрывает:
- роутер /api/v1 подключается к приложению на любой поддерживаемой версии
  FastAPI (регрессия: `from __future__ import annotations` + зависимость-класс
  с параметром `request: Request` роняли include_router с
  PydanticUndefinedAnnotation — весь /api/v1 отключался);
- GET /api/v1/me отдаёт права токена списком (а не строкой-заглушкой);
- Discord ID в ответах /api/v1 — строки (18–19-значные числа теряют точность
  в JavaScript);
- GET /api/v1/me требует scope honey:balance;
- тело POST — только form-encoded: JSON читается как пустые поля (400, не 422).
"""
from __future__ import annotations

from conftest import TEST_GUILD_ID, TEST_ADMIN_DISCORD_ID, run_async


def _make_token(scopes):
    import api_tokens

    async def _make():
        await api_tokens.ensure_table()
        return await api_tokens.create_token(TEST_ADMIN_DISCORD_ID, "haze-тест", scopes)

    return run_async(_make())


def _revoke(t):
    run_async(__import__("api_tokens").revoke_token(TEST_ADMIN_DISCORD_ID, t["id"]))


def _auth(t):
    return {"Authorization": f"Bearer {t['token']}"}


def _purge_collections():
    import aiosqlite
    from config import settings
    from guild import guild_table

    async def purge():
        async with aiosqlite.connect(settings.database_path) as conn:
            await conn.execute(f"DELETE FROM {guild_table(TEST_GUILD_ID, 'collections')}")
            await conn.commit()

    run_async(purge())


# ---------------------------------------------------------------------------
# Подключение роутера
# ---------------------------------------------------------------------------

def test_router_loads_on_installed_fastapi():
    """Роутер /api/v1 подключается к «чистому» приложению без ошибок аннотаций.

    До v3.20.6 на FastAPI 0.115.x include_router падал с
    `PydanticUndefinedAnnotation: name 'Request' is not defined`.
    """
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import api_routes_v1

    app = FastAPI()
    app.include_router(api_routes_v1.router)
    r = TestClient(app).get("/api/v1/me")
    assert r.status_code == 401
    assert r.json()["error"] == "unauthorized"


# ---------------------------------------------------------------------------
# Контракт ответов
# ---------------------------------------------------------------------------

def test_me_returns_token_scopes_as_list(client):
    """/me отдаёт scopes массивом — по нему клиент решает, какие действия доступны."""
    t = _make_token(["honey:balance", "quotes:add"])
    try:
        r = client.get("/api/v1/me", headers=_auth(t))
        assert r.status_code == 200
        data = r.json()
        assert isinstance(data["scopes"], list)
        assert sorted(data["scopes"]) == ["honey:balance", "quotes:add"]
    finally:
        _revoke(t)


def test_me_ids_are_strings(client):
    """Discord ID в /me — строки: 18–19-значное число в JS теряет точность."""
    t = _make_token(["honey:balance"])
    try:
        r = client.get("/api/v1/me", headers=_auth(t))
        assert r.status_code == 200
        data = r.json()
        for key in ("discord_id", "guild_id"):
            assert isinstance(data[key], str), f"{key} должен быть строкой"
        assert data["discord_id"] == str(TEST_ADMIN_DISCORD_ID)
        assert data["guild_id"] == str(TEST_GUILD_ID)
    finally:
        _revoke(t)


def test_movienight_start_started_by_is_string(client):
    """started_by в ответе запуска сбора — строка (то же правило, что и в /me)."""
    t = _make_token(["movienight:manage"])
    _purge_collections()
    try:
        r = client.post("/api/v1/movienight/start", headers=_auth(t),
                        data={"max_per_user": "3", "mode": "wheel"})
        assert r.status_code == 200
        data = r.json()
        assert isinstance(data["started_by"], str)
        assert data["started_by"] == str(TEST_ADMIN_DISCORD_ID)
    finally:
        _purge_collections()
        _revoke(t)


def test_me_requires_honey_balance_scope(client):
    """/me работает только со scope honey:balance — иначе 403 insufficient_scope.

    Клиенты проверяют подключение по /me, значит токен без honey:balance
    подключить нельзя (так задокументировано в docs/API_HAZE.md).
    """
    t = _make_token(["quotes:add"])
    try:
        r = client.get("/api/v1/me", headers=_auth(t))
        assert r.status_code == 403
        assert r.json()["error"] == "insufficient_scope"
    finally:
        _revoke(t)


def test_json_body_is_not_read_as_form(client):
    """Тело POST — только form-encoded: JSON даёт пустые поля и 400 (не 422)."""
    t = _make_token(["quotes:add", "movienight:backlog"])
    try:
        r = client.post("/api/v1/quotes", headers=_auth(t),
                        json={"author": "Кто", "text": "Что"})
        assert r.status_code == 400
        assert r.json()["error"] == "author and text are required"
        # то же для бэклога: обязательное поле пустое
        r = client.post("/api/v1/movienight/backlog", headers=_auth(t),
                        json={"title": "Интерстеллар"})
        assert r.status_code == 400
        assert r.json()["error"] == "title required"
    finally:
        _revoke(t)
