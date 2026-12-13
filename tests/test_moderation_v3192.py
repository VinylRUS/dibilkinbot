"""v3.19.2 — фикс «роли не даёт выбрать в выпадающем списке».

Регресс-гварды на инцидент: вкладка «Модерация» показывала ПУСТЫЕ
селекты (включая роли), потому что:

  1. panel_context падал целиком (500), если у гильдии нет таблицы
     guild_{id}_moderation_mutes (гильдия создана до v3.19.1, бот не
     рестартился после деплоя) — list_mutes ронял весь эндпоинт,
     JS modLoad() выходил ДО заполнения селектов.
  2. Каналы грузились только при уже сохранённой мут-роли — мут-канал
     нельзя было выбрать первым шагом (куриное яйцо).
  3. JS: пустой кеш ролей + живой бот — теперь автосинк ролей сам.

Фейк-объекты дублируются из test_moderation_v3191.py локально —
фикстуры одного тест-модуля pytest не видит в другом.
"""
from __future__ import annotations

import aiosqlite
from config import settings

import moderation
from conftest import TEST_GUILD_ID, run_async


async def _drop_table(base: str):
    """Имитировать гильдию до v3.19.1: указанной guild-таблицы нет."""
    async with aiosqlite.connect(settings.database_path) as conn:
        await conn.execute(f"DROP TABLE IF EXISTS guild_{TEST_GUILD_ID}_{base}")
        await conn.commit()


def _restore_tables():
    import guild as guild_mod
    run_async(guild_mod.init_guild_tables(TEST_GUILD_ID))


# === Локальные мини-фейки (каналы для контекста) ===

class _Chan:
    def __init__(self, cid, name):
        self.id, self.name = cid, name
        self.type = "text"


class _Guild:
    def __init__(self):
        self.channels = [_Chan(501, "мут-камера"), _Chan(502, "общий")]

    def get_member(self, uid):
        return None

    async def fetch_member(self, uid):
        raise RuntimeError("fetch failed")


class _Client:
    def is_ready(self):
        return True

    def get_guild(self, gid):
        return _Guild() if int(gid) == int(TEST_GUILD_ID) else None


def test_context_survives_missing_mutes_table(client):
    """РЕГРЕСС-ГВАРД инцидента: нет таблицы moderation_mutes →
    context всё равно 200, роли/конфиг приходят, mutes=[].
    Раньше: 500 'no such table' → ВСЕ селекты вкладки пустые."""
    run_async(_drop_table("moderation_mutes"))
    try:
        r = client.get("/api/moderation/context")
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["mutes"] == []
        assert "roles" in body and "config" in body
    finally:
        _restore_tables()


def test_mute_row_survives_missing_table(client):
    """mute_row при отсутствии таблицы → None (не исключение)."""
    run_async(_drop_table("moderation_mutes"))
    try:
        assert run_async(moderation.mute_row(TEST_GUILD_ID, 999)) is None
    finally:
        _restore_tables()


def test_mute_without_table_api_not_crash(client, monkeypatch):
    """POST /mute без таблицы — структурированный ответ, не HTML-500."""
    client_app = monkeypatch
    client_app.setattr(moderation, "_get_client", lambda: _Client())
    run_async(_drop_table("moderation_mutes"))
    try:
        r = client.post("/api/moderation/mute", data={
            "user_id": "4242", "reason": "test",
        })
        assert r.status_code in (200, 400, 500)
        body = r.json()
        assert isinstance(body, dict) and "ok" in body
    finally:
        _restore_tables()


def test_channels_loaded_without_saved_mute_role(client, monkeypatch):
    """КУРИНОЕ ЯЙЦО (v3.19.2): каналы приходят в context даже если
    мут-роль ещё НЕ сохранена — иначе мут-канал не выбрать первым."""
    import db
    monkeypatch.setattr(moderation, "_get_client", lambda: _Client())
    for key in (moderation.KEY_MUTE_ROLE, moderation.KEY_MUTE_CHANNEL,
                moderation.KEY_AUTO_ROLE):
        run_async(db.g_delete_setting(TEST_GUILD_ID, key))
    r = client.get("/api/moderation/context")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["config"]["mute_role_id"] is None
    assert len(body["channels"]) == 2, "каналы должны грузиться без мут-роли"


def test_context_degrades_when_settings_table_missing(client):
    """Нет guild-settings-таблицы (совсем старая гильдия) → context 200
    с пустым конфигом, не 500 (v3.19.2: каждая секция независима)."""
    run_async(_drop_table("settings"))
    try:
        r = client.get("/api/moderation/context")
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["config"] == {"auto_role_id": None,
                                  "mute_role_id": None,
                                  "mute_channel_id": None}
    finally:
        _restore_tables()


def test_adminpanel_tab_has_autosync_js(client):
    """JS-гвардж: modLoad содержит автосинк ролей при пустом кеше
    (v3.19.2) и обработку HTTP-статусов (404 после self-update)."""
    html = client.get("/adminpanel?tab=moderation").text
    assert "roles/sync', { method: 'POST' }" in html
    assert "modLoad._autoSynced" in html
    assert "HTTP ' + r.status" in html


def test_sidebar_custom_select_rebuilds_on_fill(client):
    """РЕГРЕСС-ГВАРД v3.19.3 (корень инцидента «пустые селекты»):
    upgradeSelects в sidebar.html должен следить за childList
    (JS-заполнение option'ами ПОСЛЕ апгрейда) и перестраивать
    div-опции/триггер — иначе кастомные дропдауны навсегда пустые."""
    from pathlib import Path
    sidebar = Path(__file__).resolve().parent.parent / "templates" / "sidebar.html"
    html = sidebar.read_text(encoding="utf-8")
    assert "childList: true" in html, (
        "MutationObserver не следит за childList — дропдауны, заполненные "
        "JS после upgradeSelects (вкладка Модерация, ачивки), останутся пустыми")
    assert "optionsDiv.innerHTML = ''" in html, (
        "rebuildOptions должен перестраивать div-опции при изменении select")
    # value-обсервер тоже должен остаться (FormData-синхронизация)
    assert "attributeFilter: ['value']" in html
