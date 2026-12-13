"""v3.19.1 — модеративные функции: авто-роль при входе, мут (роль видит
один канал), управление ролями. Кика и бана НЕТ — скоуп версии.

Паттерн test_achievement_notify.py: живой discord-процесс не поднимаем —
moderation._get_client подменяется monkeypatch'ем фейковым клиентом.

Что проверяем:
  1. Конфиг: round-trip через API (сохранение работает и при офлайн-боте).
  2. Авто-роль: apply_auto_role выдаёт настроенную роль новому участнику.
  3. Мут: снимает ВСЕ роли (снапшот в БД), выдаёт мут-роль, применяет
     оверрайты каналов (deny везде, кроме мут-канала — там allow).
  4. Анмут: возвращает снапшот ролей, чистит строку; ушедшему с сервера —
     просто чистит строку.
  5. Гварды: ботов/админов мутить нельзя, повторный мут, @everyone и
     мут-роль через общий API ролей нельзя.
  6. Роли: выдать/снять вручную, idempotent (already).
  7. Права: только Матка (не-суперюзер → 403).
  8. РЕГРЕСС-ГУАРД: верхняя запись CHANGELOG.md = v3.19.1 с публичными
     секциями (версия бота берётся из первой строки чейнджлога).
"""
from __future__ import annotations

import pytest

import db
import moderation
from conftest import TEST_GUILD_ID, run_async

MUTE_USER_ID = 4242          # мутим его
ROLE_AUTO = 111              # авто-роль при входе
ROLE_MUTE = 222              # мут-роль
ROLE_MEMBER = 333             # обычная роль юзера
ROLE_EXTRA = 444              # ещё роль (для выдачи/снятия вручную)
CHAN_MUTE = 555              # мут-канал
CHAN_GENERAL = 666           # обычный канал


# ============================================================
# Фейковые discord-объекты
# ============================================================

class FakeRole:
    def __init__(self, rid: int, name: str = "", managed: bool = False):
        self.id = rid
        self.name = name or f"role-{rid}"
        self.managed = managed

    def __eq__(self, other):
        return isinstance(other, FakeRole) and self.id == other.id

    def __hash__(self):
        return hash(self.id)


class FakePermissions:
    def __init__(self, administrator: bool = False):
        self.administrator = administrator


class FakeMember:
    """Участник с журналом add_roles/remove_roles — как звали и с чем."""

    def __init__(self, uid: int, roles: list[FakeRole], *,
                 bot: bool = False, admin: bool = False, in_guild: bool = True):
        self.id = uid
        self.roles = list(roles)
        self.bot = bot
        self.guild_permissions = FakePermissions(administrator=admin)
        self.display_name = f"member-{uid}"
        self.added: list = []
        self.removed: list = []
        self._in_guild = in_guild

    async def add_roles(self, *roles, reason=None):
        for r in roles:
            self.added.append(r)
            if r not in self.roles:
                self.roles.append(r)

    async def remove_roles(self, *roles, reason=None):
        for r in roles:
            self.removed.append(r)
            if r in self.roles:
                self.roles.remove(r)


class FakeChannel:
    def __init__(self, cid: int, name: str = ""):
        self.id = cid
        self.name = name or f"chan-{cid}"
        self.overwrites: list[tuple] = []  # (role, overwrite, reason)

    async def set_permissions(self, role, overwrite=None, reason=None):
        self.overwrites.append((role, overwrite, reason))


class FakeGuild:
    def __init__(self, roles=None, channels=None, members=None):
        self.id = TEST_GUILD_ID
        self.default_role = FakeRole(0, "@everyone")
        self.roles_map = {r.id: r for r in (roles or [])}
        self.channels = channels or []
        self.members_map = {m.id: m for m in (members or [])}

    def get_role(self, rid: int):
        if int(rid) == 0:
            return self.default_role  # @everyone — как в discord.py
        return self.roles_map.get(int(rid))

    def get_member(self, uid: int):
        m = self.members_map.get(int(uid))
        return m if (m and m._in_guild) else None

    async def fetch_member(self, uid: int):
        m = self.get_member(uid)
        if m is None:
            raise RuntimeError("fetch failed")
        return m


class FakeClient:
    def __init__(self, guild: FakeGuild | None):
        self._guild = guild

    def is_ready(self):
        return True

    def get_guild(self, gid: int):
        if self._guild is not None and int(gid) == int(TEST_GUILD_ID):
            return self._guild
        return None


@pytest.fixture
def fake_guild():
    """Гильдия с ролями, двумя каналами и обычным участником."""
    return FakeGuild(
        roles=[FakeRole(ROLE_AUTO, "Пчела"), FakeRole(ROLE_MUTE, "Мут"),
               FakeRole(ROLE_MEMBER, "Участник"), FakeRole(ROLE_EXTRA, "Ветеран")],
        channels=[FakeChannel(CHAN_MUTE, "мут-камера"), FakeChannel(CHAN_GENERAL, "общий")],
        members=[FakeMember(MUTE_USER_ID, [FakeRole(ROLE_MEMBER)])],
    )


@pytest.fixture
def fake_bot(fake_guild, monkeypatch):
    """Подменить moderation._get_client живым фейк-клиентом."""
    client = FakeClient(fake_guild)
    monkeypatch.setattr(moderation, "_get_client", lambda: client)
    return fake_guild


@pytest.fixture
def offline_bot(monkeypatch):
    """Бот офлайн: _get_client → None (как при незапущенном процессе)."""
    monkeypatch.setattr(moderation, "_get_client", lambda: None)


@pytest.fixture(autouse=True)
def _clean_mod_state():
    """Чистый конфиг + таблица мутов до/после каждого теста."""
    async def _purge():
        for key in (moderation.KEY_AUTO_ROLE, moderation.KEY_MUTE_ROLE,
                    moderation.KEY_MUTE_CHANNEL):
            await db.g_delete_setting(TEST_GUILD_ID, key)
        import aiosqlite
        from config import settings
        table = f"guild_{TEST_GUILD_ID}_moderation_mutes"
        async with aiosqlite.connect(settings.database_path) as conn:
            await conn.execute(f"DELETE FROM {table}")
            await conn.commit()
    run_async(_purge())
    yield
    run_async(_purge())


def _save_cfg(auto="", mute_role="", mute_chan=""):
    return run_async(moderation.save_config(TEST_GUILD_ID, auto, mute_role, mute_chan))


# ============================================================
# 1. Конфиг
# ============================================================

def test_config_default_empty(client):
    r = client.get("/api/moderation/context").json()
    assert r["ok"] and r["config"]["auto_role_id"] is None
    assert r["config"]["mute_role_id"] is None
    assert r["config"]["mute_channel_id"] is None
    assert r["mutes"] == []


def test_config_save_roundtrip(client, offline_bot):
    """Конфиг сохраняется при ОФЛАЙН-боте (чистая БД)."""
    r = client.post("/api/moderation/config", data={
        "auto_role_id": str(ROLE_AUTO),
        "mute_role_id": str(ROLE_MUTE),
        "mute_channel_id": str(CHAN_MUTE),
    }).json()
    assert r["ok"]
    ctx = client.get("/api/moderation/context").json()
    assert ctx["config"] == {"auto_role_id": ROLE_AUTO, "mute_role_id": ROLE_MUTE,
                             "mute_channel_id": CHAN_MUTE}


def test_config_save_garbage_clears(client):
    """Мусор/пустая строка → ключ сбрасывается (None)."""
    _save_cfg(ROLE_AUTO, ROLE_MUTE, CHAN_MUTE)
    r = client.post("/api/moderation/config", data={
        "auto_role_id": "", "mute_role_id": "abc", "mute_channel_id": "",
    }).json()
    assert r["ok"] and r["auto_role_id"] is None and r["mute_role_id"] is None


def test_context_roles_from_cache(client):
    """Роли в контексте — из кеша discord_roles (работает без бота)."""
    run_async(db.g_sync_discord_roles(TEST_GUILD_ID, [
        {"id": str(ROLE_AUTO), "name": "Пчела", "color": None, "position": 5,
         "hoisted": False, "mentionable": True, "permissions": 0},
        {"id": str(ROLE_MUTE), "name": "Мут", "color": None, "position": 3,
         "hoisted": False, "mentionable": False, "permissions": 0},
    ]))
    r = client.get("/api/moderation/context").json()
    assert r["ok"] and len(r["roles"]) == 2
    assert any(role["name"] == "Мут" for role in r["roles"])


def test_api_requires_superuser(client):
    """Все /api/moderation/* — только Матка: не-суперюзер получает 403."""
    import deps
    token = deps.create_session({
        "discord_id": 2002, "username": "user", "display_name": "User",
        "is_admin": True, "is_superuser": False, "role": "user",
        "current_guild_id": TEST_GUILD_ID,
    })
    saved = client.cookies.get("session")
    try:
        client.cookies.set("session", token)
        assert client.get("/api/moderation/context").status_code == 403
        assert client.post("/api/moderation/mute", data={"user_id": "1"}).status_code == 403
        assert client.post("/api/moderation/unmute", data={"user_id": "1"}).status_code == 403
        assert client.post("/api/moderation/role",
                           data={"user_id": "1", "role_id": "2", "action": "add"}).status_code == 403
        assert client.post("/api/moderation/overwrites").status_code == 403
        assert client.post("/api/moderation/config", data={
            "auto_role_id": "", "mute_role_id": "", "mute_channel_id": ""}).status_code == 403
    finally:
        client.cookies.set("session", saved)


# ============================================================
# 2. Авто-роль при входе
# ============================================================

def test_auto_role_granted_on_join():
    """Настроенная роль выдаётся новому участнику."""
    _save_cfg(auto=str(ROLE_AUTO))
    guild = FakeGuild(roles=[FakeRole(ROLE_AUTO, "Пчела")])
    member = FakeMember(999, [])
    member.guild = guild

    assert run_async(moderation.apply_auto_role(member)) is True
    assert member.added and member.added[0].id == ROLE_AUTO


def test_auto_role_not_configured_noop():
    """Без настройки — ничего не выдаётся, False (не ошибка)."""
    member = FakeMember(999, [])
    member.guild = FakeGuild(roles=[FakeRole(ROLE_AUTO)])
    assert run_async(moderation.apply_auto_role(member)) is False
    assert not member.added


def test_auto_role_missing_role_fails_safe():
    """Роль удалена с сервера → False, исключения наружу не летят."""
    _save_cfg(auto=str(ROLE_AUTO))
    member = FakeMember(999, [])
    member.guild = FakeGuild(roles=[])  # роли нет
    assert run_async(moderation.apply_auto_role(member)) is False


# ============================================================
# 3. Мут — особая роль: видит только один канал
# ============================================================

def test_mute_offline_bot(client):
    """Мут при офлайн-боте → bot not ready (503)."""
    r = client.post("/api/moderation/mute", data={"user_id": str(MUTE_USER_ID)})
    assert r.status_code == 503
    assert r.json()["error"] == "bot not ready"


def test_mute_without_config(client, fake_bot):
    """Мут-роль не настроена → внятный код ошибки."""
    r = client.post("/api/moderation/mute", data={"user_id": str(MUTE_USER_ID)})
    assert r.status_code == 400
    assert r.json()["error"] == "mute role not configured"


def test_mute_full_flow(client, fake_bot):
    """Мут: роли сняты → мут-роль выдана → снапшот в БД → оверрайты каналов."""
    _save_cfg(mute_role=str(ROLE_MUTE), mute_chan=str(CHAN_MUTE))
    member = fake_bot.get_member(MUTE_USER_ID)
    member.roles.append(FakeRole(ROLE_EXTRA))  # у юзера 2 роли до мута

    r = client.post("/api/moderation/mute",
                    data={"user_id": str(MUTE_USER_ID), "reason": "спойлеры"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] and body["reason"] == "спойлеры"

    # Discord: все роли сняты, мут-роль выдана
    assert [x.id for x in member.removed] == [ROLE_MEMBER, ROLE_EXTRA]
    assert [x.id for x in member.added] == [ROLE_MUTE]
    assert [x.id for x in member.roles] == [ROLE_MUTE]

    # БД: снапшот двух ролей + причина
    row = run_async(moderation.mute_row(TEST_GUILD_ID, MUTE_USER_ID))
    assert row is not None and set(row["roles_snapshot"]) == {ROLE_MEMBER, ROLE_EXTRA}
    assert row["reason"] == "спойлеры"

    # Оверрайты: ВСЕ каналы получили deny, мут-канал — allow view+send
    by_id = {c.id: c for c in fake_bot.channels}
    for cid in (CHAN_MUTE, CHAN_GENERAL):
        assert len(by_id[cid].overwrites) == 1, "оверрайт при муте применён"
    ow_mute = by_id[CHAN_MUTE].overwrites[0][1]
    ow_general = by_id[CHAN_GENERAL].overwrites[0][1]
    assert ow_mute.view_channel and ow_mute.send_messages
    assert ow_general.view_channel is False

    # Список в админке: 1 мут
    ctx = client.get("/api/moderation/context").json()
    assert len(ctx["mutes"]) == 1 and ctx["mutes"][0]["user_id"] == MUTE_USER_ID


def test_mute_twice_conflict(client, fake_bot):
    _save_cfg(mute_role=str(ROLE_MUTE), mute_chan=str(CHAN_MUTE))
    first = client.post("/api/moderation/mute", data={"user_id": str(MUTE_USER_ID)})
    assert first.status_code == 200
    second = client.post("/api/moderation/mute", data={"user_id": str(MUTE_USER_ID)})
    assert second.status_code == 409
    assert second.json()["error"] == "already muted"


def test_mute_member_not_found(client, fake_bot):
    _save_cfg(mute_role=str(ROLE_MUTE))
    r = client.post("/api/moderation/mute", data={"user_id": "777777"})
    assert r.status_code == 400 and r.json()["error"] == "member not found"


def test_mute_guards_bots_and_admins(client, fake_bot):
    """Ботов и администраторов мутить нельзя."""
    _save_cfg(mute_role=str(ROLE_MUTE))
    fake_bot.members_map[8001] = FakeMember(8001, [], bot=True)
    fake_bot.members_map[8002] = FakeMember(8002, [], admin=True)
    r1 = client.post("/api/moderation/mute", data={"user_id": "8001"})
    r2 = client.post("/api/moderation/mute", data={"user_id": "8002"})
    assert r1.json()["error"] == "cannot mute bots"
    assert r2.json()["error"] == "cannot mute admin"
    assert run_async(moderation.list_mutes(TEST_GUILD_ID)) == []


def test_overwrites_manual_and_counts(client, fake_bot):
    """Ручное применение оверрайтов: counts + идемпотентность (без мута)."""
    _save_cfg(mute_role=str(ROLE_MUTE), mute_chan=str(CHAN_MUTE))
    r = client.post("/api/moderation/overwrites").json()
    assert r["ok"] and r["total"] == 2 and r["applied"] == 2 and r["failed"] == 0
    # повторный прогон — тоже ок (идемпотентно)
    r2 = client.post("/api/moderation/overwrites").json()
    assert r2["applied"] == 2
    # без конфига — внятная ошибка
    _save_cfg()
    r3 = client.post("/api/moderation/overwrites")
    assert r3.status_code == 400 and r3.json()["error"] == "mute role not configured"


# ============================================================
# 4. Анмут
# ============================================================

def test_unmute_restores_roles(client, fake_bot):
    """Анмут: мут-роль снята, снапшот ролей возвращён, строка удалена."""
    _save_cfg(mute_role=str(ROLE_MUTE), mute_chan=str(CHAN_MUTE))
    member = fake_bot.get_member(MUTE_USER_ID)
    member.roles.append(FakeRole(ROLE_EXTRA))
    assert client.post("/api/moderation/mute", data={"user_id": str(MUTE_USER_ID)}).json()["ok"]

    r = client.post("/api/moderation/unmute", data={"user_id": str(MUTE_USER_ID)})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] and body["restored"] == 2
    assert [x.id for x in member.roles] == [ROLE_MEMBER, ROLE_EXTRA]
    assert run_async(moderation.mute_row(TEST_GUILD_ID, MUTE_USER_ID)) is None
    ctx = client.get("/api/moderation/context").json()
    assert ctx["mutes"] == []


def test_unmute_not_muted(client, fake_bot):
    r = client.post("/api/moderation/unmute", data={"user_id": str(MUTE_USER_ID)})
    assert r.status_code == 409 and r.json()["error"] == "not muted"


def test_unmute_member_left_guild(client, fake_bot):
    """Юзер ушёл с сервера — строка мута всё равно чистится."""
    _save_cfg(mute_role=str(ROLE_MUTE))
    import aiosqlite
    from config import settings
    table = f"guild_{TEST_GUILD_ID}_moderation_mutes"
    async def _insert():
        async with aiosqlite.connect(settings.database_path) as conn:
            await conn.execute(
                f"INSERT OR REPLACE INTO {table} (user_discord_id, roles_snapshot, reason, muted_by, muted_at) "
                f"VALUES (?, ?, NULL, NULL, ?)",
                (MUTE_USER_ID, "[333, 444]", "2026-01-01"))
            await conn.commit()
    run_async(_insert())
    fake_bot.get_member(MUTE_USER_ID)._in_guild = False  # ушёл

    r = client.post("/api/moderation/unmute", data={"user_id": str(MUTE_USER_ID)})
    assert r.status_code == 200
    assert run_async(moderation.mute_row(TEST_GUILD_ID, MUTE_USER_ID)) is None


# ============================================================
# 5. Управление ролями
# ============================================================

def test_role_add_and_remove(client, fake_bot):
    """Выдать/снять роль вручную; повтор — already (idempotent)."""
    r = client.post("/api/moderation/role", data={
        "user_id": str(MUTE_USER_ID), "role_id": str(ROLE_EXTRA), "action": "add"})
    assert r.status_code == 200
    assert r.json()["ok"] and r.json()["already"] is False
    member = fake_bot.get_member(MUTE_USER_ID)
    assert ROLE_EXTRA in [x.id for x in member.roles]

    r2 = client.post("/api/moderation/role", data={
        "user_id": str(MUTE_USER_ID), "role_id": str(ROLE_EXTRA), "action": "add"})
    assert r2.json()["already"] is True

    r3 = client.post("/api/moderation/role", data={
        "user_id": str(MUTE_USER_ID), "role_id": str(ROLE_EXTRA), "action": "remove"})
    assert r3.json()["ok"] and r3.json()["action"] == "remove"
    assert ROLE_EXTRA not in [x.id for x in member.roles]

    r4 = client.post("/api/moderation/role", data={
        "user_id": str(MUTE_USER_ID), "role_id": str(ROLE_EXTRA), "action": "remove"})
    assert r4.json()["already"] is True


def test_role_guards(client, fake_bot):
    """@everyone, managed-роль и мут-роль через общий API нельзя."""
    _save_cfg(mute_role=str(ROLE_MUTE))
    fake_bot.roles_map[777] = FakeRole(777, "Twitch", managed=True)
    base = {"user_id": str(MUTE_USER_ID), "action": "add"}
    assert client.post("/api/moderation/role",
                       data={**base, "role_id": "0"}).json()["error"] == "everyone role"
    assert client.post("/api/moderation/role",
                       data={**base, "role_id": "777"}).json()["error"] == "managed role"
    assert client.post("/api/moderation/role",
                       data={**base, "role_id": str(ROLE_MUTE)}).json()["error"] == "mute role via mute only"
    assert client.post("/api/moderation/role",
                       data={**base, "role_id": "99999"}).json()["error"] == "role not found"
    assert client.post("/api/moderation/role",
                       data={"user_id": "888888", "role_id": str(ROLE_EXTRA),
                             "action": "add"}).json()["error"] == "member not found"


def test_role_offline_bot(client, offline_bot):
    r = client.post("/api/moderation/role", data={
        "user_id": str(MUTE_USER_ID), "role_id": str(ROLE_EXTRA), "action": "add"})
    assert r.status_code == 503


# ============================================================
# 6. Синхронизация ролей: офлайн-бот → внятная ошибка
# ============================================================

def test_roles_sync_offline(client, offline_bot):
    r = client.post("/api/moderation/roles/sync")
    assert r.status_code == 503
    assert r.json()["error"] == "bot not ready"


# ============================================================
# 7. РЕГРЕСС-ГУАРД: CHANGELOG → версия 3.19.1 + апдейт постится
# ============================================================

def test_changelog_top_is_latest_version():
    """Верхняя запись CHANGELOG.md — версия с публичными секциями:
    бот постит апдейт при деплое (last_announced != верхняя версия).
    Гвардж не привязан к номеру — версия меняется каждый фикс."""
    import changelog_parser
    entries = changelog_parser.parse_changelog("CHANGELOG.md")
    assert entries, "CHANGELOG пуст"
    top = entries[0]
    assert top.version.startswith("v3.19."), f"неожиданная верхняя версия: {top.version}"
    assert top.public_sections, f"у {top.version} нет публичных секций — апдейт не постится"


def test_get_latest_version_matches_changelog():
    """Панель показывает версию из первой записи CHANGELOG (кеш на процесс)."""
    import changelog_parser
    import deps
    if hasattr(deps._get_bot_version, "_cached"):
        del deps._get_bot_version._cached
    entries = changelog_parser.parse_changelog("CHANGELOG.md")
    assert deps._get_bot_version() == entries[0].version


def test_no_kick_bany_in_scope():
    """Скооп v3.19.1: кика и бана НЕТ — в модулях модерации нет kick/ban."""
    import inspect
    src = inspect.getsource(moderation) + inspect.getsource(moderation.mute_user)
    src += inspect.getsource(moderation.mod_role_set)
    for forbidden in ("kick(", "ban(", ".kick", ".ban("):
        assert forbidden not in src, f"kick/ban вне скоупа: {forbidden}"


def test_adminpanel_moderation_tab_renders(client):
    """Вкладка «Модерация» рендерится на /adminpanel (HTML без ошибок Jinja)."""
    page = client.get("/adminpanel?tab=moderation")
    assert page.status_code == 200
    html = page.text
    assert 'id="tab-moderation"' in html
    assert "Модерация" in html
    assert "/api/moderation/context" in html          # JS-контекст
    assert "modSaveConfig" in html and "modMute" in html and "modRoleSet" in html
    assert 'tab-content active' in html                # вкладка активна по ?tab=


def test_adminpanel_moderation_tab_hidden_for_drone(client):
    """Трутень (admin без is_superuser) вкладку «Модерация» не видит вовсе."""
    import deps
    token = deps.create_session({
        "discord_id": 2002, "username": "drone", "display_name": "Drone",
        "is_admin": True, "is_superuser": False, "role": "admin",
        "current_guild_id": TEST_GUILD_ID,
    })
    saved = client.cookies.get("session")
    try:
        client.cookies.set("session", token)
        html = client.get("/adminpanel").text
        assert 'id="tab-moderation"' not in html
        assert "Модерация</a>" not in html
    finally:
        client.cookies.set("session", saved)
