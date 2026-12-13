"""Модуль модерации v3.19.1 — изолированное ядро (паттерн cosmetics.py).

Что здесь (по ТЗ босса):
  1. Авто-роль при входе на сервер — ID роли настраивается Маткой через
     админ-панель (guild-setting `mod_auto_role_id`); on_member_join в
     bot.py дергает apply_auto_role(member).
  2. Управление ролями — mod_role_set(): выдать/снять произвольную роль
     произвольному участнику из админки (не трогаем @everyone и роли ботов).
  3. Мут = особая роль, в которой юзер видит ТОЛЬКО ОДИН канал:
     - при муте: снимаем ВСЕ роли участника (снапшот → в БД), выдаем
       мут-роль; мут-роль получает deny view на все каналы сервера,
       кроме мут-канала (allow view + send);
     - при анмуте: снимаем мут-роль, восстанавливаем снапшот ролей.
  4. Кика и бана НЕТ — скоуп v3.19.1 сознательно не включает их.

Хранилище:
  - конфиг — guild-settings (`mod_auto_role_id` / `mod_mute_role_id` /
    `mod_mute_channel_id`), читается даже когда бот офлайн;
  - активные муты — guild-таблица `moderation_mutes`
    (user_id PRIMARY KEY, roles_snapshot JSON, reason, muted_by, muted_at).

Все Discord-операции требуют живой процесс бота и возвращают
{"ok": False, "error": "<код>"} вместо исключений — админка показывает
человекочитаемое сообщение (словарь переводов — в admin_panel.html).
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

import aiosqlite

import db
import guild as _guild
from config import settings

log = logging.getLogger("moderation")

# ============================================================
# Ключи конфига (per-guild settings)
# ============================================================

KEY_AUTO_ROLE = "mod_auto_role_id"
KEY_MUTE_ROLE = "mod_mute_role_id"
KEY_MUTE_CHANNEL = "mod_mute_channel_id"


def _connect():
    return aiosqlite.connect(settings.database_path)


def _parse_id(raw: str | int | None) -> int | None:
    """Discord ID из строки/числа → int. None/мусор → None (не настроено)."""
    if raw is None:
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    s = str(raw).strip()
    if not s or not s.isdigit():
        return None
    return int(s)


# ============================================================
# Доступ к живому боту (лениво — без circular import)
# ============================================================

def _get_client():
    """Активный discord.Client или None (бот офлайн / ещё не готов).

    Вынесено в отдельную функцию — тесты подменяют её monkeypatch'ем,
    не поднимая discord-процесс.
    """
    try:
        import bot as bot_module
    except Exception as e:  # pragma: no cover - изоляция модуля
        log.warning("moderation: bot module unavailable: %s", e)
        return None
    inst = bot_module.get_bot_instance()
    if inst is None or not getattr(inst, "is_ready", lambda: False)():
        return None
    return inst


async def _get_guild(guild_id: int):
    """Гильдия живого бота или None."""
    client = _get_client()
    if client is None:
        return None
    return client.get_guild(int(guild_id))


async def _get_member(guild, user_id: int):
    """Участник из кеша или fetch'ем. None если не найден."""
    member = guild.get_member(int(user_id))
    if member is None:
        try:
            member = await guild.fetch_member(int(user_id))
        except Exception:
            return None
    return member


# ============================================================
# Конфиг (работает даже без бота — чистая БД)
# ============================================================

async def get_config(guild_id: int) -> dict:
    """Текущий конфиг модерации гильдии: {auto_role_id, mute_role_id, mute_channel_id}."""
    return {
        "auto_role_id": _parse_id(await db.g_get_setting(guild_id, KEY_AUTO_ROLE)),
        "mute_role_id": _parse_id(await db.g_get_setting(guild_id, KEY_MUTE_ROLE)),
        "mute_channel_id": _parse_id(await db.g_get_setting(guild_id, KEY_MUTE_CHANNEL)),
    }


async def save_config(guild_id: int, auto_role_id: str | int | None,
                      mute_role_id: str | int | None,
                      mute_channel_id: str | int | None) -> dict:
    """Сохранить конфиг. Пустая строка/мусор → ключ очищается (None).

    Возвращает ok + применённые значения. Оверрайты мут-роли НЕ трогаем —
    их применяет роут отдельным шагом (apply_mute_overwrites), чтобы
    сохранение конфига работало и при офлайн-боте.
    """
    auto = _parse_id(auto_role_id)
    mute_role = _parse_id(mute_role_id)
    mute_ch = _parse_id(mute_channel_id)
    await db.g_set_setting(guild_id, KEY_AUTO_ROLE,
                           str(auto) if auto else None)
    await db.g_set_setting(guild_id, KEY_MUTE_ROLE,
                           str(mute_role) if mute_role else None)
    await db.g_set_setting(guild_id, KEY_MUTE_CHANNEL,
                           str(mute_ch) if mute_ch else None)
    return {"ok": True,
            "auto_role_id": auto,
            "mute_role_id": mute_role,
            "mute_channel_id": mute_ch}


# ============================================================
# Муты: guild-таблица moderation_mutes
# ============================================================

async def mute_row(guild_id: int, user_id: int) -> dict | None:
    """Строка активного мута юзера или None.

    v3.19.2: отсутствие таблицы (гильдия до v3.19.1, бот не рестартился)
    НЕ падает — возвращаем None, мутов просто нет.
    """
    table = _guild.guild_table(guild_id, "moderation_mutes")
    try:
        async with _connect() as conn:
            async with conn.execute(
                f"SELECT user_discord_id, roles_snapshot, reason, muted_by, muted_at "
                f"FROM {table} WHERE user_discord_id = ?", (int(user_id),)
            ) as cur:
                row = await cur.fetchone()
    except Exception as e:
        log.warning("mute_row: table missing? %s", e)
        return None
    if row is None:
        return None
    try:
        snapshot = json.loads(row[1] or "[]")
    except (ValueError, TypeError):
        snapshot = []
    return {"user_id": int(row[0]), "roles_snapshot": snapshot,
            "reason": row[2], "muted_by": row[3], "muted_at": row[4]}


async def list_mutes(guild_id: int) -> list[dict]:
    """Все активные муты гильдии (свежие сверху).

    v3.19.2: отсутствие таблицы НЕ падает — селекты во вкладке
    «Модерация» не должны пустеть из-за старой гильдии без
    рестарта бота (таблица создаётся init_guild_tables на on_ready).
    """
    table = _guild.guild_table(guild_id, "moderation_mutes")
    try:
        async with _connect() as conn:
            async with conn.execute(
                f"SELECT user_discord_id, roles_snapshot, reason, muted_by, muted_at "
                f"FROM {table} ORDER BY muted_at DESC"
            ) as cur:
                rows = await cur.fetchall()
    except Exception as e:
        log.warning("list_mutes: table missing? %s", e)
        return []
    result = []
    for row in rows:
        try:
            snapshot = json.loads(row[1] or "[]")
        except (ValueError, TypeError):
            snapshot = []
        result.append({"user_id": int(row[0]), "roles_snapshot": snapshot,
                       "reason": row[2], "muted_by": row[3], "muted_at": row[4]})
    return result


async def _mute_insert(guild_id: int, user_id: int, snapshot: list[int],
                        reason: str | None, muted_by: int | None) -> None:
    table = _guild.guild_table(guild_id, "moderation_mutes")
    now = datetime.now(timezone.utc).isoformat()
    async with _connect() as conn:
        await conn.execute(
            f"INSERT OR REPLACE INTO {table} "
            f"(user_discord_id, roles_snapshot, reason, muted_by, muted_at) "
            f"VALUES (?, ?, ?, ?, ?)",
            (int(user_id), json.dumps(snapshot), reason, muted_by, now),
        )
        await conn.commit()


async def _mute_delete(guild_id: int, user_id: int) -> None:
    table = _guild.guild_table(guild_id, "moderation_mutes")
    async with _connect() as conn:
        await conn.execute(
            f"DELETE FROM {table} WHERE user_discord_id = ?", (int(user_id),)
        )
        await conn.commit()


# ============================================================
# 1. Авто-роль при входе (вызывается из bot.on_member_join)
# ============================================================

async def apply_auto_role(member) -> bool:
    """Выдать новому участнику роль из `mod_auto_role_id`.

    True — роль выдана (или уже была), False — не настроено/ошибка.
    Никогда не бросает исключений — вход на сервер важнее модерации.
    """
    try:
        role_id = _parse_id(await db.g_get_setting(member.guild.id, KEY_AUTO_ROLE))
        if role_id is None:
            return False
        role = member.guild.get_role(role_id)
        if role is None:
            log.warning("auto-role: role %s not found in guild %s", role_id, member.guild.id)
            return False
        if role in member.roles:
            return True
        await member.add_roles(role, reason="Auto-role on member join (v3.19.1)")
        log.info("auto-role: %s → new member %s", role.name, member)
        return True
    except Exception as e:
        log.warning("auto-role failed for %s: %s", getattr(member, "id", "?"), e)
        return False


# ============================================================
# 3. Мут: особая роль — видит только один канал
# ============================================================

async def apply_mute_overwrites(guild_id: int) -> dict:
    """Применить права мут-роли по всем каналам гильдии.

    Мут-роль: DENY view_channel на КАЖДОМ канале (включая категории —
    пермишены категории каскадом режут и дочерние каналы), КРОМЕ
    мут-канала — там ALLOW view + send. Идемпотентно: можно дергать
    после создания новых каналов / смены конфига.

    best-effort по каналам: Forbidden на отдельном канале не роняет
    остальные (учтено в failed-счётчике).
    """
    guild = await _get_guild(guild_id)
    if guild is None:
        return {"ok": False, "error": "bot not ready"}
    cfg = await get_config(guild_id)
    if cfg["mute_role_id"] is None:
        return {"ok": False, "error": "mute role not configured"}
    if cfg["mute_channel_id"] is None:
        return {"ok": False, "error": "mute channel not configured"}
    mute_role = guild.get_role(cfg["mute_role_id"])
    if mute_role is None:
        return {"ok": False, "error": "mute role not found"}
    import discord
    total = applied = failed = 0
    for channel in guild.channels:
        total += 1
        try:
            if channel.id == cfg["mute_channel_id"]:
                await channel.set_permissions(
                    mute_role,
                    overwrite=discord.PermissionOverwrite(
                        view_channel=True, send_messages=True,
                        read_message_history=True),
                    reason="Mute role: visible channel (v3.19.1)")
            else:
                await channel.set_permissions(
                    mute_role,
                    overwrite=discord.PermissionOverwrite(view_channel=False),
                    reason="Mute role: hide channel (v3.19.1)")
            applied += 1
        except Exception as e:
            failed += 1
            log.warning("mute overwrite failed on %s (%s): %s",
                        getattr(channel, "name", "?"), channel.id, e)
    return {"ok": True, "total": total, "applied": applied, "failed": failed}


async def mute_user(guild_id: int, user_id: int,
                    reason: str = "", muted_by: int | None = None) -> dict:
    """Замутить участника: снять все роли (снапшот в БД) → выдать мут-роль.

    Мут-роль должна быть настроена (mod_mute_role_id); оверрайты каналов
    применяются тут же best-effort (если мут-канал тоже настроен) —
    чтобы изоляция гарантировалась в момент мута, а не только после
    нажатия кнопки в админке.
    """
    import discord
    user_id = int(user_id)
    guild = await _get_guild(guild_id)
    if guild is None:
        return {"ok": False, "error": "bot not ready"}
    if await mute_row(guild_id, user_id):
        return {"ok": False, "error": "already muted"}
    member = await _get_member(guild, user_id)
    if member is None:
        return {"ok": False, "error": "member not found"}
    if member.bot:
        return {"ok": False, "error": "cannot mute bots"}
    if member.guild_permissions.administrator:
        return {"ok": False, "error": "cannot mute admin"}
    cfg = await get_config(guild_id)
    if cfg["mute_role_id"] is None:
        return {"ok": False, "error": "mute role not configured"}
    mute_role = guild.get_role(cfg["mute_role_id"])
    if mute_role is None:
        return {"ok": False, "error": "mute role not found"}
    everyone = guild.default_role
    # Снапшот: всё кроме @everyone и самой мут-роли (если уже висит)
    snapshot = [r.id for r in member.roles
                if r != everyone and r != mute_role]
    try:
        to_remove = [r for r in member.roles if r != everyone and r != mute_role]
        if to_remove:
            await member.remove_roles(*to_remove,
                                      reason=f"Muted (v3.19.1): {reason or 'no reason'}")
        await member.add_roles(mute_role,
                              reason=f"Muted (v3.19.1): {reason or 'no reason'}")
    except discord.Forbidden:
        return {"ok": False, "error": "forbidden"}
    except discord.HTTPException as e:
        log.warning("mute_user: discord error for %s: %s", user_id, e)
        return {"ok": False, "error": "discord error"}
    # Оверрайты best-effort — изоляция каналов уже при муте
    if cfg["mute_channel_id"] is not None:
        try:
            await apply_mute_overwrites(guild_id)
        except Exception as e:  # прагматика: мут важнее оверрайтов
            log.warning("mute_user: overwrites failed: %s", e)
    await _mute_insert(guild_id, user_id, snapshot,
                       (reason or "").strip()[:256] or None, muted_by)
    log.info("muted %s in guild %s (reason=%r, snapshot=%d roles)",
             user_id, guild_id, reason, len(snapshot))
    return {"ok": True, "user_id": user_id,
            "reason": (reason or "").strip()[:256] or None}


async def unmute_user(guild_id: int, user_id: int) -> dict:
    """Размутить: снять мут-роль, вернуть снапшот ролей, удалить строку.

    Если юзер уже покинул сервер — строка всё равно чистится (мут
    не должен переживать ре-вход: авто-роль/вход и так выдадутся заново).
    """
    import discord
    user_id = int(user_id)
    row = await mute_row(guild_id, user_id)
    if row is None:
        return {"ok": False, "error": "not muted"}
    guild = await _get_guild(guild_id)
    if guild is None:
        return {"ok": False, "error": "bot not ready"}
    member = await _get_member(guild, user_id)
    cfg = await get_config(guild_id)
    mute_role = (guild.get_role(cfg["mute_role_id"])
                 if cfg["mute_role_id"] else None)
    restored = 0
    if member is not None:
        try:
            if mute_role is not None and mute_role in member.roles:
                await member.remove_roles(mute_role, reason="Unmuted (v3.19.1)")
            to_restore = [guild.get_role(rid) for rid in row["roles_snapshot"]]
            to_restore = [r for r in to_restore
                          if r is not None and r != guild.default_role
                          and (mute_role is None or r != mute_role)]
            if to_restore:
                await member.add_roles(*to_restore, reason="Unmuted (v3.19.1)")
            restored = len(to_restore)
        except (discord.Forbidden, discord.HTTPException) as e:
            log.warning("unmute_user: discord error for %s: %s", user_id, e)
            return {"ok": False, "error": "forbidden"}
    else:
        # Ушёл с сервера — мут чистим, снапшот больше не нужен
        log.info("unmute: %s not on guild %s anymore — purging row", user_id, guild_id)
    await _mute_delete(guild_id, user_id)
    log.info("unmuted %s in guild %s (restored %d roles)", user_id, guild_id, restored)
    return {"ok": True, "user_id": user_id, "restored": restored}


# ============================================================
# 2. Управление ролями: выдать/снять вручную из админки
# ============================================================

async def mod_role_set(guild_id: int, user_id: int, role_id: int,
                       add: bool) -> dict:
    """Выдать (add=True) или снять (add=False) роль участнику.

    Гварды: только живой бот, участник существует, роль существует,
    не @everyone, не роли других ботов (managed — интеграционные),
    не мут-роль (мутами управляет mute_user/unmute_user).
    """
    import discord
    user_id, role_id = int(user_id), int(role_id)
    guild = await _get_guild(guild_id)
    if guild is None:
        return {"ok": False, "error": "bot not ready"}
    role = guild.get_role(role_id)
    if role is None:
        return {"ok": False, "error": "role not found"}
    if role == guild.default_role:
        return {"ok": False, "error": "everyone role"}
    if getattr(role, "managed", False):
        return {"ok": False, "error": "managed role"}
    member = await _get_member(guild, user_id)
    if member is None:
        return {"ok": False, "error": "member not found"}
    if member.bot:
        return {"ok": False, "error": "cannot manage bots"}
    cfg = await get_config(guild_id)
    if cfg["mute_role_id"] and role_id == cfg["mute_role_id"]:
        return {"ok": False, "error": "mute role via mute only"}
    try:
        if add:
            if role in member.roles:
                return {"ok": True, "user_id": user_id, "role_id": role_id,
                        "already": True, "action": "add"}
            await member.add_roles(role, reason="Moderation: role add (v3.19.1)")
        else:
            if role not in member.roles:
                return {"ok": True, "user_id": user_id, "role_id": role_id,
                        "already": True, "action": "remove"}
            await member.remove_roles(role, reason="Moderation: role remove (v3.19.1)")
    except discord.Forbidden:
        return {"ok": False, "error": "forbidden"}
    except discord.HTTPException as e:
        log.warning("mod_role_set: discord error %s/%s: %s", user_id, role_id, e)
        return {"ok": False, "error": "discord error"}
    log.info("mod role %s: role %s → user %s (guild %s)",
             "add" if add else "remove", role_id, user_id, guild_id)
    return {"ok": True, "user_id": user_id, "role_id": role_id,
            "already": False, "action": "add" if add else "remove"}


# ============================================================
# Контекст для админки: роли и каналы (для селектов)
# ============================================================

async def panel_context(guild_id: int) -> dict:
    """Данные для вкладки «Модерация»: конфиг + список мутов + роли + каналы.

    v3.19.2: каждая секция независима — падение одной (нет таблицы,
    офлайн-бот) не роняет остальные. Иначе пустеют ВСЕ селекты вкладки,
    включая роли («не даёт выбрать в выпадающем списке»).

    Роли — из кеша discord_roles (работает и при офлайн-боте; сам кеш
    синхронизируется ботом на on_ready/кнопке). Каналы — при живом боте;
    v3.19.2: грузим их ВСЕГДА при живом боте, а не только при уже
    сохранённой мут-роли — иначе мут-канал нельзя выбрать первым шагом
    (куриное яйцо: канал нужен для сохранения конфига).
    """
    try:
        cfg = await get_config(guild_id)
    except Exception as e:  # pragma: no cover - settings-таблица старой гильдии
        log.warning("panel_context: config failed: %s", e)
        cfg = {"auto_role_id": None, "mute_role_id": None,
               "mute_channel_id": None}
    roles = []
    try:
        roles = await db.g_list_discord_roles(guild_id)
    except Exception as e:
        log.warning("panel_context: roles cache failed: %s", e)
    channels = []
    guild = await _get_guild(guild_id)
    if guild is not None:
        try:
            channels = [{"id": c.id, "name": getattr(c, "name", str(c.id)),
                         "type": str(getattr(c, "type", ""))}
                        for c in guild.channels]
        except Exception as e:
            log.warning("panel_context: channels failed: %s", e)
    mutes = []
    try:
        mutes = await list_mutes(guild_id)
    except Exception as e:
        log.warning("panel_context: mutes failed: %s", e)
    return {
        "ok": True,
        "config": cfg,
        "mutes": mutes,
        "roles": roles,
        "channels": channels,
        "bot_online": _get_client() is not None,
    }
