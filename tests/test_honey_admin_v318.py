"""v3.18.0 — «Мёд»: управление балансом УЧАСТНИКА (только Матка) и
человекочитаемая активность на дашборде.

Покрывает:
- POST /api/honey/user/adjust: +100 / -30, леджер с пометкой admin: и
  created_by=ID Матки, баланс участника меняется
- Списание больше баланса → 400 insufficient (минус невозможен)
- Неизвестный Discord ID → 404 user not found; Δ=0 → 400
- Активность: honey_bee_manual/honey_gift больше не сырые — метки
  «выпустил(а) пчелу» / «подарил(а) мёд», числовые target'ы скрыты
"""
from __future__ import annotations

import aiosqlite
import pytest

import db
from conftest import TEST_ADMIN_DISCORD_ID, TEST_GUILD_ID, run_async

# Тестовые участники (не пересекаются с Маткой 1001 и v3.15-юзерами 91xxx)
U = {
    "alice": 92001,
    "bob": 92002,
}


async def _purge():
    """Идемпотентная очистка honey-таблиц тестовой гильдии."""
    import guild as guild_mod
    from config import settings

    bases = ["honey_ledger", "honey_bank", "honey_bank_log", "activity_log"]
    async with aiosqlite.connect(settings.database_path) as c:
        for base in bases:
            t = guild_mod.guild_table(TEST_GUILD_ID, base)
            await c.execute(f"DELETE FROM {t}")
        await c.commit()


async def _upsert_users():
    import db as db_mod

    for uid in U.values():
        await db_mod.upsert_user(uid, username=f"u{uid}", display_name=f"U{uid}")


async def _fund(uid: int, amount: int):
    import honey_economy as he
    assert await he._ledger_insert(TEST_GUILD_ID, uid, amount, reason="test_seed")


@pytest.fixture(autouse=True)
def _clean(client):
    run_async(_purge())
    run_async(_upsert_users())
    yield
    run_async(_purge())


# ===================== Баланс участника (только Матка) =====================

def test_user_adjust_grant_and_withdraw(client):
    run_async(_fund(U["alice"], 10))
    before = run_async(db.g_honey_balance(TEST_GUILD_ID, U["alice"]))

    # +100
    r = client.post("/api/honey/user/adjust", data={
        "discord_id": U["alice"], "delta": 100, "reason": "приз за киновечер"})
    assert r.status_code == 200, r.text
    assert r.json()["delta"] == 100
    assert run_async(db.g_honey_balance(TEST_GUILD_ID, U["alice"])) == before + 100

    # -30
    r = client.post("/api/honey/user/adjust", data={
        "discord_id": U["alice"], "delta": -30, "reason": ""})
    assert r.status_code == 200, r.text
    assert run_async(db.g_honey_balance(TEST_GUILD_ID, U["alice"])) == before + 70

    # леджер: две строки admin: с created_by=ID Матки
    rows = run_async(db.g_honey_ledger_recent(TEST_GUILD_ID, U["alice"], limit=10))
    admin_rows = [x for x in rows if str(x["reason"] or "").startswith("admin:")]
    assert len(admin_rows) == 2
    assert {x["delta"] for x in admin_rows} == {-30, 100}


def test_user_adjust_insufficient(client):
    run_async(_fund(U["bob"], 25))
    r = client.post("/api/honey/user/adjust", data={
        "discord_id": U["bob"], "delta": -100})
    assert r.status_code == 400
    assert r.json()["error"] == "insufficient"
    assert run_async(db.g_honey_balance(TEST_GUILD_ID, U["bob"])) == 25  # не тронут


def test_user_adjust_unknown_user_and_zero_delta(client):
    r = client.post("/api/honey/user/adjust", data={
        "discord_id": 999999, "delta": 10})
    assert r.status_code == 404
    assert r.json()["error"] == "user not found"

    r = client.post("/api/honey/user/adjust", data={
        "discord_id": U["alice"], "delta": 0})
    assert r.status_code == 400
    assert r.json()["error"] == "delta must be non-zero"


def test_user_adjust_writes_activity_with_target_name(client):
    r = client.post("/api/honey/user/adjust", data={
        "discord_id": U["alice"], "delta": 5, "reason": "компенсация"})
    assert r.status_code == 200
    # в ленте — событие с ИМЕНЕМ участника, не сырым ID
    events = run_async(db.g_list_activity(TEST_GUILD_ID, limit=5, days=7))
    ev = next(e for e in events if e["event_type"] == "honey_admin_adjust")
    assert ev["target_name"] == "U92001"  # display_name участника, не сырой ID
    assert not str(ev["target_name"]).isdigit()


# ===================== Активность: метки без «сырых» ID =====================

def test_dashboard_activity_honey_labels_human(client):
    """Дашборд: honey-операции — человеческие метки, числовые target'ы скрыты.

    Симулируем и старые записи (target = сырой ID канала) — на странице
    не должно быть ни «honey_bee_manual», ни «1553834041768828256».
    """
    run_async(db.g_log_activity(TEST_GUILD_ID, "honey_bee_manual", TEST_ADMIN_DISCORD_ID,
                                actor_name="tester", target_name="1553834041768828256"))
    run_async(db.g_log_activity(TEST_GUILD_ID, "honey_gift", TEST_ADMIN_DISCORD_ID,
                                actor_name="tester", target_name="U92001"))
    run_async(db.g_log_activity(TEST_GUILD_ID, "watchlist_added", TEST_ADMIN_DISCORD_ID,
                                actor_name="tester", target_name="Титаник"))

    html = client.get("/").text
    assert "выпустил(а) пчелу" in html           # bee manual — человекочитаемо
    assert "honey_bee_manual" not in html        # сырой ключ исчез
    assert "1553834041768828256" not in html     # и сырой ID канала тоже
    assert "подарил(а) мёд «U92001»" in html     # подарок — с именем
    assert "добавил(а) в вишлист «Титаник»" in html
