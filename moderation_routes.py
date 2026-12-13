"""FastAPI APIRouter — модерация v3.19.1 (изолированный модуль).

Паттерн cosmetics_routes.py: падение/выключение модуля не роняет бот.
Роуты (ВСЕ только Матка — require_superuser):

  GET  /api/moderation/context      — конфиг + муты + роли (кеш) + каналы
  POST /api/moderation/config       — сохранить авто-роль/мут-роль/мут-канал
  POST /api/moderation/overwrites    — применить права мут-роли по каналам
  POST /api/moderation/mute          — замутить участника
  POST /api/moderation/unmute        — размутить участника
  POST /api/moderation/role          — выдать/снять произвольную роль
  POST /api/moderation/roles/sync    — обновить кеш ролей (нужен живой бот)

Действия логируются в activity_log (mod_config / mod_overwrites /
mod_mute / mod_unmute / mod_role_add / mod_role_remove).
Кика и бана НЕТ — вне скоупа v3.19.1 (решение босса).
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Form

import db
import moderation
from deps import JSONResponse, get_current_guild_id, require_superuser

_log = logging.getLogger("moderation_routes")

router = APIRouter()

# Человекочитаемые подписи ошибок — админка берёт отсюда (дубль в JS не нужен)
ERROR_MESSAGES = {
    "bot not ready": "Бот не подключён — действия с ролями/мутами недоступны",
    "guild not found": "Сервер не найден ботом",
    "member not found": "Участник не найден на сервере",
    "already muted": "Участник уже в муте",
    "not muted": "Участник не в муте",
    "mute role not configured": "Сначала настройте мут-роль во вкладке",
    "mute channel not configured": "Сначала настройте мут-канал во вкладке",
    "mute role not found": "Мут-роль не найдена на сервере (удалена?)",
    "role not found": "Роль не найдена на сервере",
    "member not found in cache": "Участник не найден",
    "everyone role": "@everyone нельзя выдавать/снимать",
    "managed role": "Интеграционные роли (ботов) нельзя выдавать вручную",
    "cannot mute bots": "Ботов мутить нельзя",
    "cannot mute admin": "Администратора мутить нельзя",
    "mute role via mute only": "Мут-роль выдаётся только через «Замутить»",
    "cannot manage bots": "Ролями ботов управлять нельзя",
    "forbidden": "Не хватает прав у бота (проверьте роль бота и иерархию)",
    "discord error": "Discord API вернул ошибку",
}


async def _log_action(guild_id: int, user: dict, event_type: str,
                      target_name: str | None = None) -> None:
    """Активность на дашборд — best-effort, не роняет роут."""
    try:
        await db.g_log_activity(
            guild_id, event_type, user.get("discord_id", 0),
            actor_name=user.get("username") or user.get("display_name"),
            target_name=target_name)
    except Exception:
        pass


def _status_for(result: dict) -> int:
    """HTTP-статус по коду ошибки (паттерн honey_routes):
    503 — бот офлайн, 409 — конфликт состояния, 400 — прочее."""
    if result.get("ok"):
        return 200
    err = result.get("error")
    if err == "bot not ready":
        return 503
    if err in ("already muted", "not muted"):
        return 409
    return 400


@router.get("/api/moderation/context")
async def api_moderation_context(_user: dict = Depends(require_superuser)):
    """Контекст вкладки «Модерация»: конфиг, активные муты, роли (кеш), каналы."""
    guild_id = get_current_guild_id(_user)
    try:
        ctx = await moderation.panel_context(int(guild_id))
    except Exception as e:
        _log.warning("moderation context failed: %s", e, exc_info=True)
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
    return JSONResponse(ctx)


@router.post("/api/moderation/config")
async def api_moderation_config(
    _user: dict = Depends(require_superuser),
    auto_role_id: str = Form(""),
    mute_role_id: str = Form(""),
    mute_channel_id: str = Form(""),
):
    """Сохранить конфиг модерации (пустые значения → сброс ключа).

    Работает и при офлайн-боте (чистая БД). Оверрайты мут-роли применяются
    отдельной кнопкой (api_moderation_overwrites) — требует живой бот.
    """
    guild_id = get_current_guild_id(_user)
    result = await moderation.save_config(
        int(guild_id), auto_role_id, mute_role_id, mute_channel_id)
    await _log_action(int(guild_id), _user, "mod_config", None)
    return JSONResponse(result)


@router.post("/api/moderation/overwrites")
async def api_moderation_overwrites(_user: dict = Depends(require_superuser)):
    """Применить права мут-роли ко всем каналам (deny везде, кроме мут-канала)."""
    guild_id = get_current_guild_id(_user)
    result = await moderation.apply_mute_overwrites(int(guild_id))
    if result.get("ok"):
        await _log_action(int(guild_id), _user, "mod_overwrites",
                          f"каналов: {result.get('applied', 0)}")
    return JSONResponse(result, status_code=_status_for(result))


@router.post("/api/moderation/mute")
async def api_moderation_mute(
    _user: dict = Depends(require_superuser),
    user_id: int = Form(...),
    reason: str = Form(""),
):
    """Замутить участника (снять все роли → выдать мут-роль → снапшот в БД)."""
    guild_id = get_current_guild_id(_user)
    result = await moderation.mute_user(
        int(guild_id), user_id, reason=reason,
        muted_by=_user.get("discord_id"))
    if result.get("ok"):
        await _log_action(int(guild_id), _user, "mod_mute",
                          f"юзер {user_id}" + (f" — {reason[:64]}" if reason else ""))
    return JSONResponse(result, status_code=_status_for(result))


@router.post("/api/moderation/unmute")
async def api_moderation_unmute(
    _user: dict = Depends(require_superuser),
    user_id: int = Form(...),
):
    """Размутить: снять мут-роль, вернуть снапшот ролей, удалить строку мута."""
    guild_id = get_current_guild_id(_user)
    result = await moderation.unmute_user(int(guild_id), user_id)
    if result.get("ok"):
        await _log_action(int(guild_id), _user, "mod_unmute",
                          f"юзер {user_id}, возвращено ролей: {result.get('restored', 0)}")
    return JSONResponse(result, status_code=_status_for(result))


@router.post("/api/moderation/role")
async def api_moderation_role(
    _user: dict = Depends(require_superuser),
    user_id: int = Form(...),
    role_id: int = Form(...),
    action: str = Form(...),
):
    """Выдать/снять произвольную роль участнику (action=add|remove)."""
    guild_id = get_current_guild_id(_user)
    add = (action or "").strip().lower() == "add"
    result = await moderation.mod_role_set(int(guild_id), user_id, role_id, add)
    if result.get("ok"):
        await _log_action(int(guild_id), _user,
                          "mod_role_add" if add else "mod_role_remove",
                          f"юзер {user_id}, роль {role_id}")
    return JSONResponse(result, status_code=_status_for(result))


@router.post("/api/moderation/roles/sync")
async def api_moderation_roles_sync(_user: dict = Depends(require_superuser)):
    """Обновить кеш ролей из Discord (нужен живой бот)."""
    guild_id = get_current_guild_id(_user)
    try:
        import bot as bot_module
        instance = bot_module.get_bot_instance()
        if not instance or not instance.is_ready():
            return JSONResponse({"ok": False, "error": "bot not ready"}, status_code=503)
        count = await bot_module.sync_guild_roles_to_db(int(guild_id))
    except Exception as e:
        _log.warning("roles sync failed: %s", e, exc_info=True)
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
    return JSONResponse({"ok": True, "count": count})
