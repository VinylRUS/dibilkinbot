"""v3.20.7: токен API в query-параметре для GET-ручек /api/v1.

Покрывает:
- GET /me и /honey/balance принимают токен в ?token= (виджет Haze умеет
  только GET без заголовков);
- заголовок Authorization: Bearer по-прежнему работает и имеет приоритет;
- POST-ручки ?token= не принимают — токен в query попадает в логи доступа,
  поэтому канал открыт только для read-only эндпоинтов;
- ?token= не обходит проверку scope.
"""
from __future__ import annotations

from conftest import TEST_ADMIN_DISCORD_ID, run_async


def _make_token(scopes):
    import api_tokens

    async def _make():
        await api_tokens.ensure_table()
        return await api_tokens.create_token(TEST_ADMIN_DISCORD_ID, "haze-тест", scopes)

    return run_async(_make())


def _revoke(t):
    run_async(__import__("api_tokens").revoke_token(TEST_ADMIN_DISCORD_ID, t["id"]))


def test_me_accepts_token_in_query(client):
    """/me отвечает 200, если токен передан в ?token=."""
    t = _make_token(["honey:balance"])
    try:
        r = client.get("/api/v1/me", params={"token": t["token"]})
        assert r.status_code == 200
        assert r.json()["discord_id"] == str(TEST_ADMIN_DISCORD_ID)
    finally:
        _revoke(t)


def test_honey_balance_accepts_token_in_query(client):
    """/honey/balance отвечает 200 c токеном в ?token=."""
    t = _make_token(["honey:balance"])
    try:
        r = client.get("/api/v1/honey/balance", params={"token": t["token"]})
        assert r.status_code == 200
    finally:
        _revoke(t)


def test_bearer_header_still_works(client):
    """Заголовок Bearer остаётся основным каналом."""
    t = _make_token(["honey:balance"])
    try:
        r = client.get("/api/v1/me", headers={"Authorization": f"Bearer {t['token']}"})
        assert r.status_code == 200
    finally:
        _revoke(t)


def test_post_rejects_token_in_query(client):
    """POST с токеном только в ?token= → 401: запрос не должен выполняться."""
    t = _make_token(["quotes:add"])
    try:
        r = client.post("/api/v1/quotes", params={"token": t["token"]},
                        data={"author": "кто-то", "text": "цитата"})
        assert r.status_code == 401
        assert r.json()["error"] == "unauthorized"
    finally:
        _revoke(t)


def test_query_token_does_not_bypass_scope(client):
    """?token= не обходит проверку scope: без honey:balance /me → 403."""
    t = _make_token(["quotes:add"])
    try:
        r = client.get("/api/v1/me", params={"token": t["token"]})
        assert r.status_code == 403
        assert r.json()["error"] == "insufficient_scope"
    finally:
        _revoke(t)


def test_query_token_is_rejected_after_revoke(client):
    """Отозванный токен в ?token= → 401 invalid_token."""
    t = _make_token(["honey:balance"])
    _revoke(t)
    r = client.get("/api/v1/me", params={"token": t["token"]})
    assert r.status_code == 401
    assert r.json()["error"] == "invalid_token"
