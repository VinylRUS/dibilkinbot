"""v3.18.0 — пчела: тиры (80/15/5), ловля кнопкой вместо реакции, лента на /honey.

Покрывает:
- HONEY_BEE_TIERS: веса (0.80/0.15/0.05), награды 5/50/150
- he_bee_tier_roll: распределение по весам (статистически, с сидом)
- he_bee_round_create(tier) / he_bee_open_by_message: тир раунда
- he_bee_prize: награда по тиру (5/50/150), идемпотентность
- _post_bee_round: сообщение с тиром + КНОПКА custom_id 'bee:catch' (мок канала)
- Реакция больше не слушается (on_raw_reaction_add удалён из HoneyCog)
- Лента honey_bee_feed: add/recent (+имя через JOIN)
- Webhook POST /api/bee/event: 401 без токена, 200 с токеном (bee_webhook_token)
- Страница /honey: лента «Пчелиный улей» рендерится
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

import crypto
import db
import honey_cog
import honey_economy as he
from conftest import TEST_ADMIN_DISCORD_ID, TEST_GUILD_ID, run_async

from test_wheel_integration import add_items


async def _purge():
    import aiosqlite
    from config import settings
    from guild import guild_table

    async with aiosqlite.connect(settings.database_path) as conn:
        for base in ("honey_bee_rounds", "honey_bee_claims", "honey_bee_feed",
                     "honey_ledger"):
            table = guild_table(TEST_GUILD_ID, base)
            await conn.execute(f"DELETE FROM {table}")
        await conn.commit()


@pytest.fixture(autouse=True)
def _clean_bee():
    run_async(_purge())
    he._bee_v318_ready.discard(TEST_GUILD_ID)  # миграция прогонится заново
    yield
    run_async(_purge())
    he._bee_v318_ready.discard(TEST_GUILD_ID)


# === Тиры: константы и ролл ===

def test_tiers_weights_and_rewards():
    assert set(he.HONEY_BEE_TIERS) == {"common", "rare", "legendary"}
    assert he.HONEY_BEE_TIERS["common"]["reward"] == 5
    assert he.HONEY_BEE_TIERS["rare"]["reward"] == 50
    assert he.HONEY_BEE_TIERS["legendary"]["reward"] == 150
    assert sum(t["prob"] for t in he.HONEY_BEE_TIERS.values()) == pytest.approx(1.0)


def test_tier_roll_distribution():
    import random
    random.seed(3180)
    n = 20000
    counts = {"common": 0, "rare": 0, "legendary": 0}
    for _ in range(n):
        counts[he.he_bee_tier_roll()] += 1
    # 80/15/5 ± 1.5п.п.
    assert abs(counts["common"] / n - 0.80) < 0.015
    assert abs(counts["rare"] / n - 0.15) < 0.015
    assert abs(counts["legendary"] / n - 0.05) < 0.015


# === Раунд с тиром ===

def test_round_tier_roundtrip():
    rid = run_async(he.he_bee_round_create(TEST_GUILD_ID, 111, 222, tier="rare"))
    rnd = run_async(he.he_bee_open_by_message(TEST_GUILD_ID, 111, 222))
    assert rnd and rnd["id"] == rid and rnd["tier"] == "rare"
    # неизвестный тир нормализуется в common
    rid2 = run_async(he.he_bee_round_create(TEST_GUILD_ID, 333, 444, tier="kek"))
    assert rid2 > 0


def test_prize_amounts_by_tier():
    total = 0
    for tier, reward in (("common", 5), ("rare", 50), ("legendary", 150)):
        rid = run_async(he.he_bee_round_create(TEST_GUILD_ID, 555, 666 + reward, tier=tier))
        granted = run_async(he.he_bee_prize(TEST_GUILD_ID, rid, TEST_ADMIN_DISCORD_ID, tier))
        assert granted is True
        total += reward
        bal = run_async(db.g_honey_balance(TEST_GUILD_ID, TEST_ADMIN_DISCORD_ID))
        assert bal == total  # награды тиров копятся: 5 → 55 → 205
        # идемпотентность
        again = run_async(he.he_bee_prize(TEST_GUILD_ID, rid, TEST_ADMIN_DISCORD_ID, tier))
        assert again is False
        bal2 = run_async(db.g_honey_balance(TEST_GUILD_ID, TEST_ADMIN_DISCORD_ID))
        assert bal2 == total


# === Сообщение раунда: тир + кнопка, реакция удалена ===

def test_post_bee_round_message_has_button_and_tier(monkeypatch):
    cog = honey_cog.HoneyCog.__new__(honey_cog.HoneyCog)  # без __init__ (без лупов)
    monkeypatch.setattr(he, "he_bee_tier_roll", lambda: "legendary")

    channel = MagicMock()
    message = MagicMock()
    message.id = 987654
    channel.send = AsyncMock(return_value=message)

    run_async(cog._post_bee_round(TEST_GUILD_ID, channel))

    channel.send.assert_awaited_once()
    args = channel.send.await_args
    content = args.args[0] if args.args else args.kwargs.get("content")
    # тир виден в сообщении: легендарная — заглавная метка
    assert "ЛЕГЕНДАРНАЯ" in content
    assert "150" in content
    # ловля — КНОПКА (persistent View с custom_id bee:catch)
    view = args.kwargs["view"]
    button = view.children[0]
    assert button.custom_id == honey_cog.BEE_CATCH_CUSTOM_ID
    assert button.style.name == "success"


def test_reaction_listener_removed():
    """v3.18.0: ловля реакцией 🐝 удалена — только кнопка."""
    assert not hasattr(honey_cog.HoneyCog, "on_raw_reaction_add")
    assert hasattr(honey_cog.HoneyCog, "on_interaction")


# === Лента пчелы ===

def test_feed_add_and_recent_with_name():
    run_async(he.he_bee_feed_add(TEST_GUILD_ID, "spawned", tier="rare", round_id=1))
    rid = run_async(he.he_bee_round_create(TEST_GUILD_ID, 777, 888, tier="rare"))
    run_async(he.he_bee_feed_add(TEST_GUILD_ID, "caught", tier="rare",
                                 user_discord_id=TEST_ADMIN_DISCORD_ID,
                                 amount=50, round_id=rid))
    feed = run_async(he.he_bee_feed_recent(TEST_GUILD_ID))
    kinds = [e["kind"] for e in feed]
    assert kinds == ["caught", "spawned"]
    assert feed[0]["name"] == "Tester"       # JOIN users
    assert feed[0]["amount"] == 50
    assert feed[1]["tier"] == "rare"


def test_webhook_bee_event_auth(client):
    # без токена → 401 (токен ещё не задан)
    r = client.post("/api/bee/event",
                   json={"guild_id": str(TEST_GUILD_ID), "kind": "spawned"})
    assert r.status_code == 401

    # токен задан, но тело без заголовка → 401
    run_async(db.set_setting("bee_webhook_token",
                             crypto.encrypt("sekret-bee-token"), is_secret=True))
    r2 = client.post("/api/bee/event",
                     json={"guild_id": str(TEST_GUILD_ID), "kind": "spawned"})
    assert r2.status_code == 401

    # верный заголовок → 200, событие в ленте
    r3 = client.post("/api/bee/event",
                     json={"guild_id": str(TEST_GUILD_ID), "kind": "spawned",
                           "tier": "legendary"},
                     headers={"X-Bee-Token": "sekret-bee-token"})
    assert r3.status_code == 200, r3.text
    feed = run_async(he.he_bee_feed_recent(TEST_GUILD_ID))
    assert feed and feed[0]["kind"] == "spawned"
    assert feed[0]["tier"] == "legendary"

    # невалидное kind → 400
    r4 = client.post("/api/bee/event",
                     json={"guild_id": str(TEST_GUILD_ID), "kind": "hacked"},
                     headers={"X-Bee-Token": "sekret-bee-token"})
    assert r4.status_code == 400
    run_async(db.delete_setting("bee_webhook_token"))


def test_honey_page_shows_bee_feed(client):
    run_async(he.he_bee_feed_add(TEST_GUILD_ID, "caught", tier="legendary",
                                 user_discord_id=TEST_ADMIN_DISCORD_ID,
                                 amount=150, round_id=42))
    html = client.get("/honey").text
    assert "Пчелиный улей" in html
    assert "Tester" in html
    assert "+150" in html
    assert "Легендарная" in html
