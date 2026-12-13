"""v3.20.0: регресс «пчела сама не вылетает» (изоляция: СВОЯ гильдия).

ИНЦИДЕНТ: в прод-БД гильдия жила БЕЗ honey-таблиц (зарегистрирована до
v3.15). bee_loop делал SELECT из несуществующей honey_bee_rounds →
OperationalError per-guild → пчела молча скипалась вечно.

Фикс v3.20.0: ensure_bee_v318 лениво создаёт ВСЕ honey-таблицы.

Важно: тест дропает honey-таблицы — поэтому работает в ОТДЕЛЬНОЙ гильдии
999001, чтобы не рушить общую тестовую БД для остальных тестов батареи.
"""
import guild as guild_mod
import honey_economy as he
from conftest import run_async

# изолированная гильдия — её таблицы никто больше не использует
ISO_GUILD = 999001


def _register_and_strip():
    """Зарегистрировать гильдию-изолят и удалить её honey-таблицы."""
    async def _setup():
        await guild_mod.upsert_guild(ISO_GUILD, "BeeIso", auto_approve=True)
        await guild_mod.init_guild_tables(ISO_GUILD)
        import aiosqlite
        from config import settings
        async with aiosqlite.connect(settings.database_path) as conn:
            for base in [b for b in guild_mod.GUILD_TABLES
                         if b.startswith("honey_")]:
                t = guild_mod.guild_table(ISO_GUILD, base)
                await conn.execute(f"DROP TABLE IF EXISTS {t}")
            await conn.commit()
    run_async(_setup())
    # сброс ready-флага — имитация свежего процесса на «голой» гильдии
    he._bee_v318_ready.discard(ISO_GUILD)


def test_bee_tables_lazy_created_on_missing():
    """Гильдия без honey-таблиц: has_open_recent не падает, создаёт таблицы."""
    _register_and_strip()
    result = run_async(he.he_bee_has_open_recent(ISO_GUILD, 60))
    assert result is False, "нет раундов → False, не исключение"

    async def _check():
        import aiosqlite
        from config import settings
        async with aiosqlite.connect(settings.database_path) as conn:
            async with conn.execute(
                "SELECT name FROM sqlite_master WHERE name = ?",
                (guild_mod.guild_table(ISO_GUILD, "honey_bee_rounds"),)
            ) as cur:
                return await cur.fetchone()
    assert run_async(_check()) is not None, "honey_bee_rounds не создана лениво"


def test_bee_round_create_after_lazy_ensure():
    """Полный цикл на «голой» гильдии: раунд + клейм + кулдаун видит раунд."""
    _register_and_strip()
    run_async(he.he_bee_has_open_recent(ISO_GUILD, 60))
    round_id = run_async(he.he_bee_round_create(ISO_GUILD, 1, 2, "rare"))
    assert round_id > 0
    pos = run_async(he.he_bee_claim(ISO_GUILD, round_id, 777))
    assert pos == 1
    assert run_async(he.he_bee_has_open_recent(ISO_GUILD, 60)) is True
