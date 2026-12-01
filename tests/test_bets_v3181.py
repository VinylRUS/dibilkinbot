"""v3.18.1 — расчёт ставок колеса: зависший пул чистится, мёд не исчезает.

Покрывает:
- Ставки на НЕ победивший лот (никто не угадал): весь пул → в банк сервера
  (раньше 90% пула просто испарялись), статус lost, open-пул пустеет
- Крошки целочисленного деления → в банк (мёд не исчезает)
- Самовозврат зависших ставок: ставки «прошлого колеса» (победитель
  определён позже них, расчёт не состоялся — рестарт процесса / упавшая
  фоновая задача / бот не поднят) рассчитываются при рендере /wheel:
  поставившим на победителя — мёд, пул чистится
- he_bets_settle_stale НЕ трогает ставки текущего раунда (победитель
  старше ставок)
"""
from __future__ import annotations

import pytest

import db
import honey_economy as he
from conftest import TEST_ADMIN_DISCORD_ID, TEST_GUILD_ID, run_async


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


# ===================== Никто не угадал — пул в банк =====================

def test_no_bettors_on_winner_whole_pool_to_bank(client):
    _fund()
    bal_before = run_async(db.g_honey_balance(TEST_GUILD_ID, TEST_ADMIN_DISCORD_ID))
    assert (run_async(he.he_bet_place(TEST_GUILD_ID, TEST_ADMIN_DISCORD_ID,
                                      "Проигрышный лот", 70)))["ok"]
    bank_before = run_async(he.he_bank_balance(TEST_GUILD_ID))

    result = run_async(he.he_bets_settle(TEST_GUILD_ID, "Победивший лот"))
    assert result["bets"] == 1 and result["pool"] == 70
    assert result["payouts"] == []
    # весь пул — в банк (комиссия 7 + неразыгранные 63), мёд не испаряется
    assert result["to_bank"] == 70
    assert run_async(he.he_bank_balance(TEST_GUILD_ID)) == bank_before + 70
    # ставивший: ставка списана при приёме (1000-70), при расчёте — ничего
    assert run_async(db.g_honey_balance(TEST_GUILD_ID, TEST_ADMIN_DISCORD_ID)) \
        == bal_before - 70
    hist = run_async(he.he_bets_history(TEST_GUILD_ID, TEST_ADMIN_DISCORD_ID))
    assert hist and hist[0]["status"] == "lost" and hist[0]["payout"] == 0
    # пул чист
    assert run_async(he.he_bets_open(TEST_GUILD_ID))["bets"] == []


# ===================== Самовозврат зависших ставок =====================

def test_stale_bets_settled_on_wheel_render(client):
    """Ставки прошлого колеса: победитель определён позже ставки, расчёт
    «не состоялся». Рендер /wheel сам рассчитывает их — пул чистится,
    поставившему на победителя начисляется мёд, losers → банк."""
    from test_wheel_integration import add_items
    add_items(client, ["Stale A", "Stale B"])
    _fund()
    bank_before = run_async(he.he_bank_balance(TEST_GUILD_ID))

    # ставка «прошлого раунда» — на будущий победитель
    assert (run_async(he.he_bet_place(TEST_GUILD_ID, TEST_ADMIN_DISCORD_ID,
                                      "Stale A", 60)))["ok"]
    bal_after_bet = run_async(db.g_honey_balance(TEST_GUILD_ID, TEST_ADMIN_DISCORD_ID))
    assert bal_after_bet == 1000 - 60

    # победитель определён ПОЗЖЕ ставки (финал был, но расчёт «не состоялся»)
    run_async(db.g_add_winner(TEST_GUILD_ID, None, "Stale A", None, "confirmed"))
    assert run_async(he.he_bets_open(TEST_GUILD_ID))["bets"]  # ставки зависли

    # открытие страницы чистит пул (самовозврат v3.18.1)
    html = client.get("/wheel").text
    assert html  # страница жива
    assert run_async(he.he_bets_open(TEST_GUILD_ID))["bets"] == []

    # поставившему на победителя — мёд: 60 - 10% = 54
    hist = run_async(he.he_bets_history(TEST_GUILD_ID, TEST_ADMIN_DISCORD_ID))
    won = [h for h in hist if h["status"] == "won"]
    assert won and won[0]["payout"] == 54
    assert run_async(db.g_honey_balance(TEST_GUILD_ID, TEST_ADMIN_DISCORD_ID)) \
        == 1000 - 60 + 54
    # комиссия 6 → банк сервера
    assert run_async(he.he_bank_balance(TEST_GUILD_ID)) == bank_before + 6


def test_stale_settle_ignores_current_round_bets(client):
    """Победитель СТАРШЕ ставок (новый раунд, ставки свежие) —
    самовозврат не трогает их: ставка ждёт финала текущего колеса."""
    _fund()
    # победитель предыдущего раунда уже в истории…
    run_async(db.g_add_winner(TEST_GUILD_ID, None, "Old Champ", None, "confirmed"))
    # …а ставка сделана ПОСЛЕ него — это ставка текущего раунда
    assert (run_async(he.he_bet_place(TEST_GUILD_ID, TEST_ADMIN_DISCORD_ID,
                                      "Fresh Lot", 5)))["ok"]

    result = run_async(he.he_bets_settle_stale(TEST_GUILD_ID))
    assert result["bets"] == 0
    assert run_async(he.he_bets_open(TEST_GUILD_ID))["bets"]  # ставки ждут финала
