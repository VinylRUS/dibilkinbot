"""v3.18.0 — ставки на колесо: один сектор на участника, ник+аватар в таблице,
расчёт СРАЗУ после определения победителя (врезка в wheel_routes).

Покрывает:
- POST /api/honey/bets/place: вторая ставка того же юзера → 409 already_bet
- he_bets_open: к ставке джойнится имя (COALESCE display_name/username)
- Расчёт: победитель финала «на выбывание» → open-ставка становится won,
  выплата в honey_ledger (комиссия 10% → банк), мёд реально распределён
- Страница /wheel: таблица ставок рендерит НИК, а не Discord-ID
"""
from __future__ import annotations

import time

import pytest

import db
import honey_economy as he
from conftest import TEST_ADMIN_DISCORD_ID, TEST_GUILD_ID, run_async

from test_wheel_integration import add_items, wait_spin_done


async def _purge():
    import aiosqlite
    from config import settings
    from guild import guild_table

    async with aiosqlite.connect(settings.database_path) as conn:
        for base in ("honey_bets", "honey_ledger", "honey_bank", "honey_bank_log"):
            table = guild_table(TEST_GUILD_ID, base)
            await conn.execute(f"DELETE FROM {table}")
        await conn.commit()


@pytest.fixture(autouse=True)
def _clean_honey():
    run_async(_purge())
    yield
    run_async(_purge())


def _fund(amount: int = 1000) -> None:
    run_async(he._ledger_insert(TEST_GUILD_ID, TEST_ADMIN_DISCORD_ID, amount,
                                reason="test_fund"))


# === Один сектор на участника за раунд ===

def test_second_bet_same_user_rejected(client):
    add_items(client, ["Beta A", "Beta B"])
    _fund()
    r1 = client.post("/api/honey/bets/place",
                     data={"item_name": "Beta A", "amount": 50})
    assert r1.status_code == 200, r1.text
    # вторая ставка того же юзера — 409, независимо от сектора
    r2 = client.post("/api/honey/bets/place",
                     data={"item_name": "Beta A", "amount": 10})
    assert r2.status_code == 409
    assert r2.json()["error_code"] == "already_bet"
    r3 = client.post("/api/honey/bets/place",
                     data={"item_name": "Beta B", "amount": 10})
    assert r3.status_code == 409
    assert r3.json()["error_code"] == "already_bet"
    # деньги не списались дважды: пул = 50
    opened = run_async(he.he_bets_open(TEST_GUILD_ID))
    assert opened["pool"] == 50
    assert len(opened["bets"]) == 1


# === Ник вместо сырого Discord-ID ===

def test_bets_open_joins_display_name(client):
    add_items(client, ["Join A", "Join B"])
    _fund()
    r = client.post("/api/honey/bets/place",
                    data={"item_name": "Join A", "amount": 7})
    assert r.status_code == 200, r.text
    opened = run_async(he.he_bets_open(TEST_GUILD_ID))
    assert opened["bets"][0]["name"] == "Tester"  # display_name юзера 1001


def test_wheel_page_renders_name_not_id(client):
    add_items(client, ["Render A", "Render B"])
    _fund()
    r = client.post("/api/honey/bets/place",
                    data={"item_name": "Render A", "amount": 7})
    assert r.status_code == 200, r.text
    html = client.get("/wheel").text
    assert "Tester" in html                      # ник в таблице ставок
    assert f">{TEST_ADMIN_DISCORD_ID}</td>" not in html  # сырой ID не рендерится
    assert 'class="bets-user"' in html
    assert 'class="bets-avatar"' in html
    # форма ставки скрыта: уже поставил (один сектор на участника)
    assert "Ставка уже принята" in html


# === Расчёт ставок сразу по победителю крутки ===

def test_bets_settled_right_after_wheel_final(client):
    add_items(client, ["Settle X", "Settle Y"])
    _fund()
    # ставка на «Settle X»
    r = client.post("/api/honey/bets/place",
                    data={"item_name": "Settle X", "amount": 100})
    assert r.status_code == 200, r.text

    # финал «на выбывание»: 2 лота → elimination_final, победитель = не выбывший
    body = client.post("/api/wheel/spin_elimination", data={"duration": 1})
    assert body.status_code == 200, body.text
    spin_body = body.json()
    assert spin_body["mode"] == "elimination_final"
    eliminated = spin_body["items"][spin_body["physics"]["winner_idx"]]
    champion = next(it for it in spin_body["items"] if it["id"] != eliminated["id"])

    wait_spin_done(client)

    # врезка v3.18.0: _safe_settle_bets стартует фоновой задачей — ждём расчёт
    deadline = time.monotonic() + 8
    settled = None
    while time.monotonic() < deadline:
        opened = run_async(he.he_bets_open(TEST_GUILD_ID))
        if not opened["bets"]:
            settled = True
            break
        time.sleep(0.1)
    assert settled, "open-ставки не рассчитаны после победителя"

    if champion["name"] == "Settle X":
        # ставка на победителя: статус won, выплата = 90% пула (комиссия 10%)
        hist = run_async(he.he_bets_history(TEST_GUILD_ID, TEST_ADMIN_DISCORD_ID))
        won = [h for h in hist if h["status"] == "won"]
        assert won, f"ожидали won в истории: {hist}"
        assert won[0]["payout"] == 90  # 100 мёда - 10% комиссии
        # баланс: 1000 (фонд) - 100 (ставка) + 90 (выплата)
        bal = run_async(db.g_honey_balance(TEST_GUILD_ID, TEST_ADMIN_DISCORD_ID))
        assert bal == 1000 - 100 + 90
        # комиссия ушла в банк сервера
        assert run_async(he.he_bank_balance(TEST_GUILD_ID)) == 10
    else:
        # ставка на проигравшего: статус lost, payout 0, баланс = ставка сгорела
        hist = run_async(he.he_bets_history(TEST_GUILD_ID, TEST_ADMIN_DISCORD_ID))
        assert hist and hist[0]["status"] == "lost"
        bal = run_async(db.g_honey_balance(TEST_GUILD_ID, TEST_ADMIN_DISCORD_ID))
        assert bal == 1000 - 100
