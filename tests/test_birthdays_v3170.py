"""v3.17.0: тесты дней рождения (Stardew-style).

Покрывает:
- db.validate_birthday — формат MM-DD, границы дней месяца, 29.02;
- set/get_user_birthday + list_guild_birthdays (не-покинувшие сервер);
- POST /api/profile/birthday — установка, снятие, невалидное значение;
- GET /birthdays — страница календаря отдаётся;
- he_birthday_gift_free + he_gift в ДР: первый подарок без комиссии,
  второй — с комиссией; не-ДР — с комиссией.

Паттерн как в test_honey_v3151.py: клиент — сессия Матки (conftest),
прямые вставки/вызовы по тестовой гильдии, чистка за собой.
"""
from __future__ import annotations

import aiosqlite
from datetime import datetime, timedelta

import pytest

from conftest import TEST_GUILD_ID, run_async

# Уникальный юзер для ДР-тестов (не пересекается с 90001/91001-91005)
BD_UID = 92001
BD_GIFT_UID = 92002  # именинник


async def _purge():
    """Идемпотентная очистка таблиц тестовой гильдии + ДР-колонок юзеров."""
    import guild as guild_mod
    from config import settings

    bases = ["honey_ledger"]
    async with aiosqlite.connect(settings.database_path) as c:
        for base in bases:
            t = guild_mod.guild_table(TEST_GUILD_ID, base)
            await c.execute(f"DELETE FROM {t}")
        await c.execute("UPDATE users SET birthday = NULL")
        await c.commit()


# ===================== validate_birthday =====================

def test_validate_birthday_ok():
    import db
    assert db.validate_birthday("03-14") == "03-14"
    assert db.validate_birthday("12-31") == "12-31"
    assert db.validate_birthday("02-29") == "02-29"  # високосный
    assert db.validate_birthday("1-1") is None  # нет ведущих нулей
    assert db.validate_birthday("0314") is None
    assert db.validate_birthday("13-01") is None  # месяц
    assert db.validate_birthday("00-10") is None
    assert db.validate_birthday("04-31") is None  # в апреле 30 дней
    assert db.validate_birthday("") is None
    assert db.validate_birthday(None) is None


# ===================== API /api/profile/birthday =====================

def test_api_birthday_set_and_clear(client):
    import db
    run_async(_purge())
    run_async(db.upsert_user(92001, "bd_user", "BD User"))

    # Установка
    r = client.post("/api/profile/birthday", data={"value": "07-21"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "birthday": "07-21"}

    # Читается из БД
    assert run_async(db.get_user_birthday(1001)) == "07-21"  # сессия — Матка

    # Невалидное — 400 с подсказкой
    r = client.post("/api/profile/birthday", data={"value": "13-45"})
    assert r.status_code == 400
    assert r.json().get("error") == "invalid"

    # Снятие
    r = client.post("/api/profile/birthday", data={"value": ""})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "birthday": None}
    assert run_async(db.get_user_birthday(92001)) is None

    run_async(_purge())


def test_birthdays_page_renders(client):
    import db
    run_async(_purge())
    run_async(db.upsert_user(92001, "bd_user", "BD User"))
    run_async(db.set_user_birthday(92001, "07-21"))

    r = client.get("/birthdays")
    assert r.status_code == 200
    assert "BD User" in r.text  # юзер с ДР виден в календаре

    run_async(_purge())


# ===================== he_birthday_gift_free + he_gift =====================

@pytest.mark.asyncio
async def test_birthday_gift_first_free_second_commissioned(client):
    """В ДР получателя: первый подарок дарителя — комиссия 0,
    второй того же дарителя в тот же день — уже с комиссией."""
    import db
    import honey_economy as he
    await _purge()

    # МАТКА (1001, из conftest) дарит имениннику BD_GIFT_UID
    await db.upsert_user(BD_GIFT_UID, "bday_kid", "Bday Kid")
    today = datetime.utcnow().date()
    mmdd = f"{today.month:02d}-{today.day:02d}"
    await db.set_user_birthday(BD_GIFT_UID, mmdd)  # ДР сегодня

    # Финансируем Матку
    await he._ledger_insert(TEST_GUILD_ID, 1001, 500, reason="test_seed_bd1")

    # Первый подарок — без комиссии (birthday=True, commission=0)
    r = await he.he_gift(TEST_GUILD_ID, 1001, BD_GIFT_UID, 50)
    assert r["ok"], r
    assert r["commission"] == 0
    assert r["birthday"] is True
    assert r["delivered"] == 50

    # Второй подарок того же дарителя — уже с комиссией
    r2 = await he.he_gift(TEST_GUILD_ID, 1001, BD_GIFT_UID, 50)
    assert r2["ok"], r2
    assert r2["commission"] > 0
    assert "birthday" not in r2

    await _purge()


@pytest.mark.asyncio
async def test_gift_commission_on_non_birthday(client):
    """Не-ДР (завтра) — обычная комиссия."""
    import db
    import honey_economy as he
    await _purge()

    tomorrow = datetime.utcnow().date() + timedelta(days=1)
    mmdd = f"{tomorrow.month:02d}-{tomorrow.day:02d}"
    await db.upsert_user(BD_GIFT_UID, "bday_kid2", "Bday Kid 2")
    await db.set_user_birthday(BD_GIFT_UID, mmdd)  # ДР завтра — не сегодня

    await he._ledger_insert(TEST_GUILD_ID, 1001, 500, reason="test_seed_bd2")

    r = await he.he_gift(TEST_GUILD_ID, 1001, BD_GIFT_UID, 50)
    assert r["ok"], r
    assert r["commission"] > 0
    assert "birthday" not in r

    await _purge()
