"""v3.18.2 — релиз-фиксы: пчела «раунд ещё идёт», теги чейнджлога, версия.

Покрывает:
- manual_bee_launch: протухший раунд (open, но старше окна HONEY_BEE_WINDOW_MIN)
  больше НЕ блокирует запуск — закрывается на месте (лента timeout), запуск
  проходит, в ответе recovered=1. Живой (молодой) раунд блокирует как раньше.
- changelog_parser: синонимы тегов #НОВЫЕ_ФЕЧИ#/#АДМИНСКИЕ_ФЕЧИ# (жЕ вместо жИ)
  и новый тег #БАГФИКСЫ# — раньше такие секции молча выкидывались и апдейт
  не постился в канал. Оба варианта тегов парсятся в каноничные секции.
- api_honey_bee/launch: при recovered>0 в ответе есть message про закрытые раунды.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

import changelog_parser
import db
import honey_cog
import honey_economy as he
from conftest import TEST_ADMIN_DISCORD_ID, TEST_GUILD_ID, run_async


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
def _clean():
    run_async(_purge())
    yield
    run_async(_purge())


# ===================== Пчела: протухший раунд не блокирует запуск =====================

def _make_cog(guild_ok: bool = True) -> tuple:
    """Cog-заглушка: без __init__ (лупы не стартуют), бот заменён моком."""
    cog = honey_cog.HoneyCog.__new__(honey_cog.HoneyCog)
    cog.bot = MagicMock()
    cog.bot.get_guild.return_value = MagicMock() if guild_ok else None
    cog._bee_excluded_channel_ids = AsyncMock(return_value=[])
    chan = MagicMock()
    chan.id = 555000111
    cog._random_public_channel = MagicMock(return_value=chan)
    cog._post_bee_round = AsyncMock()
    return cog, chan


def _insert_round(age_min: int) -> None:
    """open-раунд, созданный age_min минут назад (моложе/старше окна)."""
    import aiosqlite
    from config import settings
    from guild import guild_table

    table = guild_table(TEST_GUILD_ID, "honey_bee_rounds")
    created = (datetime.utcnow() - timedelta(minutes=age_min)).isoformat()

    async def _ins():
        async with aiosqlite.connect(settings.database_path) as conn:
            await conn.execute(
                f"INSERT INTO {table} (channel_id, message_id, status, tier, created_at) "
                f"VALUES (?, ?, 'open', 'common', ?)",
                (111, 222, created))
            await conn.commit()
    run_async(_ins())


def test_stale_round_recovered_on_manual_launch():
    """Протухший open-раунд (3 дня) закрывается при ручном запуске, не блокируя его."""
    _insert_round(age_min=3 * 24 * 60)  # 3 дня назад — окно (30 мин) давно истекло
    cog, chan = _make_cog()

    result = run_async(cog.manual_bee_launch(TEST_GUILD_ID))

    assert result["ok"] is True
    assert result["channel_id"] == chan.id
    assert result["recovered"] == 1
    cog._post_bee_round.assert_awaited_once()
    # раунд реально закрыт, в ленте — timeout
    assert run_async(he.he_bee_has_open(TEST_GUILD_ID)) is False
    feed = run_async(he.he_bee_feed_recent(TEST_GUILD_ID, limit=5))
    assert any(f["kind"] == "timeout" for f in feed)


def test_fresh_round_still_blocks_manual_launch():
    """Живой раунд (моложе окна) блокирует запуск — двойные призы невозможны."""
    _insert_round(age_min=5)  # 5 минут — окно ещё живо
    cog, chan = _make_cog()

    result = run_async(cog.manual_bee_launch(TEST_GUILD_ID))

    assert result == {"ok": False, "error": "bee_already_flying"}
    cog._post_bee_round.assert_not_awaited()


def test_launch_without_any_rounds_no_recovery_flag():
    """Чистый запуск: recovered=0 (и ключ присутствует — UI не показывает мусор)."""
    cog, chan = _make_cog()
    result = run_async(cog.manual_bee_launch(TEST_GUILD_ID))
    assert result["ok"] is True and result["recovered"] == 0


def test_launch_message_on_recovery(client):
    """API: при recovered>0 в ответе есть пояснение для Матки."""
    _insert_round(age_min=3 * 24 * 60)
    # подменяем cog в bot-модуле (как делает реальный роут)
    import bot as bot_module
    cog, chan = _make_cog()
    bot_mock = MagicMock()
    bot_mock.is_ready.return_value = True
    bot_mock.get_cog.return_value = cog
    monkey = pytest.MonkeyPatch()
    monkey.setattr(bot_module, "get_bot_instance", lambda: bot_mock)
    try:
        r = client.post("/api/honey/bee/launch")
        assert r.status_code == 200
        d = r.json()
        assert d["ok"] is True and d["recovered"] == 1
        assert "зависших раундов: 1" in d["message"]
    finally:
        monkey.undo()


# ===================== Чейнджлог: теги-синонимы парсятся =====================

def test_tag_synonyms_parsed():
    """#НОВЫЕ_ФЕЧИ#/#АДМИНСКИЕ_ФЕЧИ#/#БАГФИКСЫ# — валидные теги (жЕ вместо жИ)."""
    text = """# DeeBeelkin Bot — Changelog

## v9.9.9 (0000000) — тест

#НОВЫЕ_ФЕЧИ#
- Новая фича

#АДМИНСКИЕ_ФЕЧИ#
- Админская фича

#БАГФИКСЫ#
- Багфикс

#ТЕХНИЧЕСКАЯ_ИНФОРМАЦИЯ#
- Техническая деталь
"""
    import tempfile, os
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False,
                                     encoding="utf-8") as f:
        f.write(text)
        path = f.name
    try:
        entries = changelog_parser.parse_changelog(path)
        e = entries[0]
        assert e.version == "v9.9.9"
        assert "Новое" in e.sections and "Админские фичи" in e.sections
        assert "Исправлено" in e.sections and "Техническая информация" in e.sections
        assert e.sections["Новое"] == ["Новая фича"]
        assert e.public_sections and e.admin_sections
    finally:
        os.unlink(path)


def test_canonical_tags_still_parsed():
    """Каноничные теги #НОВЫЕ_ФИЧИ#/#ИСПРАВЛЕНО# работают как раньше."""
    text = """## v8.8.8 (0000000) — тест

#НОВЫЕ_ФИЧИ#
- Фича

#ИСПРАВЛЕНО#
- Фикс
"""
    import tempfile, os
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False,
                                     encoding="utf-8") as f:
        f.write(text)
        path = f.name
    try:
        e = changelog_parser.parse_changelog(path)[0]
        assert e.sections["Новое"] == ["Фича"]
        assert e.sections["Исправлено"] == ["Фикс"]
    finally:
        os.unlink(path)


def test_repo_changelog_parses_publicly():
    """РЕГРЕСС-ГУАРД: верхние записи CHANGELOG.md этого репо дают публичные секции
    (v3.18.0/3.18.1 писались через #НОВЫЕ_ФЕЧИ#/#БАГФИКСЫ# — до v3.18.2 это
    выкидывалось и апдейт не постился в канал)."""
    entries = changelog_parser.parse_changelog("CHANGELOG.md")
    by_version = {e.version: e for e in entries}
    e3180 = by_version.get("v3.18.0")
    assert e3180 is not None and e3180.public_sections and e3180.admin_sections
    e3181 = by_version.get("v3.18.1")
    assert e3181 is not None and e3181.public_sections
