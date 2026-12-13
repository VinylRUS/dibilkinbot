"""Репро бага «роли не даёт выбрать в выпадающем списке» (v3.19.1).

Гипотеза: на проде таблица guild_{id}_moderation_mutes отсутствует
(гильдия добавлена в панель до v3.19.1, init_guild_tables не вызван
после деплоя). Тогда panel_context падает на list_mutes → роут отдаёт
500 → JS modLoad() выходит ДО заполнения селектов → ВСЕ списки пустые,
включая роли.

Скрипт поднимает TestClient без init_guild_tables (чистая вики-база),
чистит кеш настроек и дергает /api/moderation/context.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import conftest  # noqa: E402  (env ДО импорта config/web/db)
from conftest import TEST_GUILD_ID  # noqa: E402

import aiosqlite  # noqa: E402
from config import settings  # noqa: E402


def run_async(coro):
    import asyncio
    return asyncio.new_event_loop().run_until_complete(coro)


def main():
    from fastapi.testclient import TestClient
    import web
    import moderation_routes
    web.app.include_router(moderation_routes.router)

    with TestClient(web.app) as c:
        # НЕ вызываем init_guild_tables — имитируем гильдию,
        # у которой нет новых таблиц v3.19.1.
        import guild as guild_mod
        run_async(guild_mod.upsert_guild(TEST_GUILD_ID, "Old Guild", auto_approve=True))

        # Явно дропаем таблицу мутов, если вдруг создана
        async def drop_mutes():
            async with aiosqlite.connect(settings.database_path) as conn:
                await conn.execute(
                    f"DROP TABLE IF EXISTS guild_{TEST_GUILD_ID}_moderation_mutes")
                await conn.commit()
        run_async(drop_mutes())

        # Логин как Матка (паттерн conftest)
        r = c.post("/login", data={"password": conftest.ADMIN_PASSWORD},
                   follow_redirects=False)
        assert r.status_code in (200, 303), r.status_code
        c.cookies.update(r.cookies)

        r = c.get("/api/moderation/context")
        print("context status:", r.status_code)
        try:
            print("body:", r.json())
        except Exception:
            print("body (raw):", r.text[:300])


if __name__ == "__main__":
    main()
