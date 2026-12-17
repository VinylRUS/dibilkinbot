"""v3.20.4: Публичный API v1 (Bearer-токены из профиля, виджет Haze и др.).

Контракт: Authorization: Bearer dib_xxx_xxx, JSON-ответы, все операции
действуют ОТ ИМЕНИ владельца токена (те же права, что у аккаунта панели).
v3.20.7: GET-ручки дополнительно принимают токен в ?token= — канал десктоп-
виджета Haze (его плагинный fetch умеет только GET без заголовков).
POST-ручки — по-прежнему только через заголовок.

Эндпоинты:
- GET  /api/v1/me                 — кто я (диагностика токена)
- GET  /api/v1/honey/balance      — баланс Мёда (scope honey:balance)
- GET  /api/v1/notifications      — лента оповещений (notifications:read)
- POST /api/v1/notifications/read — отметить прочитанными (notifications:read)
- POST /api/v1/movienight/start   — начать сбор фильмов (movienight:manage)
- POST /api/v1/movienight/backlog — фильм в бэклог (movienight:backlog)
- POST /api/v1/movienight/wishlist — фильм в список желаемого (movienight:wishlist)
- POST /api/v1/quotes             — цитата в цитатник (quotes:add)

Расширяемость: новая операция = строка в api_tokens.SCOPES + роут ниже.
"""
# ВНИМАНИЕ: здесь НЕ должно быть `from __future__ import annotations`.
# FastAPI (проверено на 0.115.6) разрешает аннотации параметров зависимости
# через __globals__ вызываемого объекта; у экземпляра класса (_ScopeDep) его
# нет, и отложенная аннотация `Request` роняет include_router с
# PydanticUndefinedAnnotation — в проде весь /api/v1 молча отключается.
# Регрессия: tests/test_api_v1_haze_contract_v3206.py

import logging

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse

import db
import kinopoisk as kp
from deps import get_current_guild_id

log = logging.getLogger("api_v1")

router = APIRouter()

MAX_TITLE_LEN = 200
MAX_QUOTE_TEXT_LEN = 1000
MAX_QUOTE_AUTHOR_LEN = 100


async def require_api_token(request: Request, required_scope: str) -> dict:
    """Dependency-фабрика: Bearer-токен + проверка scope.

    v3.20.7: GET-запросы дополнительно принимают токен в ?token= —
    единственный канал для десктоп-виджета Haze: его плагинный fetch —
    GET без заголовков (см. docs/API_HAZE.md, «Практические заметки»).
    POST-ручки — по-прежнему только через заголовок: токен в query
    попадает в логи доступа, поэтому канал открыт лишь для read-only
    эндпоинтов (/me, /honey/balance).
    """
    import api_tokens
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        token = auth[7:].strip()
    elif request.method == "GET":
        token = request.query_params.get("token", "").strip()
    else:
        token = ""
    if not token:
        return JSONResponse({"error": "unauthorized",
                              "hint": "Authorization: Bearer dib_... (GET — ещё и ?token=dib_...)"},
                             status_code=401)
    payload = await api_tokens.authenticate(token, required_scope)
    if "error" in payload:
        return JSONResponse({"error": payload["error"]}, status_code=payload["status"])
    # guild_id берём как у сессии — текущая гильдия юзера (в токене не хранится,
    # чтобы переключение гильдии в панели сразу применялось и к API)
    payload["guild_id"] = get_current_guild_id(payload)
    return payload


# Фабрика dependency с параметром scope — FastAPI не любит lambda в
# Depends, поэтому делаем класс-провайдер (идиома «curried dependency»).
class _ScopeDep:
    def __init__(self, scope: str):
        self.scope = scope

    async def __call__(self, request: Request) -> JSONResponse | dict:
        return await require_api_token(request, self.scope)


# ---------------------------------------------------------------------------
# Эндпоинты
# ---------------------------------------------------------------------------

@router.get("/api/v1/me")
async def api_v1_me(user: dict = Depends(_ScopeDep("honey:balance"))):
    """Диагностика: владелец токена и его scopes. Обязателен scope honey:balance (без него — 403)."""
    if isinstance(user, JSONResponse):
        return user
    return {
        "ok": True,
        "discord_id": str(user["discord_id"]),  # строкой: ID из 19 цифр не помещается в JS-число
        "username": user.get("display_name") or user.get("username"),
        "guild_id": str(user["guild_id"]),
        "scopes": user["scopes"] if isinstance(user.get("scopes"), list) else [],
    }


@router.get("/api/v1/honey/balance")
async def api_v1_honey_balance(user: dict = Depends(_ScopeDep("honey:balance"))):
    """Баланс Мёда владельца токена — только СВОЙ баланс (scope read-only)."""
    if isinstance(user, JSONResponse):
        return user
    uid = user.get("discord_id", 0)
    if not uid:
        return JSONResponse({"error": "user not identified"}, status_code=400)
    balance = await db.g_honey_balance(user["guild_id"], uid)
    # v3.20.4: уровень мёда — he_level из honey_economy (в db функции нет)
    try:
        import honey_economy
        level = await honey_economy.he_level(user["guild_id"], uid)
    except Exception:
        level = None
    out = {"ok": True, "balance": balance, "honey": balance}
    if level:
        out["level"] = level
    return out


@router.get("/api/v1/notifications")
async def api_v1_notifications(
    user: dict = Depends(_ScopeDep("notifications:read")),
    limit: int = 20,
    unread_only: bool = False,
):
    """Лента оповещений владельца токена: события панели и бота
    (старт сбора фильмов, обновления панели, лотерея с билетами юзера,
    ачивки, подарки мёда, победители колеса).

    limit 1–50 (по умолчанию 20), unread_only=1 — только непрочитанные.
    Полный контракт событий (kind/data) — docs/API_HAZE.md.
    """
    if isinstance(user, JSONResponse):
        return user
    uid = user.get("discord_id", 0)
    if not uid:
        return JSONResponse({"error": "user not identified"}, status_code=400)
    import api_notifications
    try:
        await api_notifications.ensure_table()
        items = await api_notifications.fetch(
            uid, limit, str(unread_only).lower() in ("1", "true", "yes"))
    except Exception as e:
        log.warning("notifications fetch failed: %s", e)
        return JSONResponse({"error": "internal"}, status_code=500)
    unread = sum(1 for i in items if not i["read"])
    return {"ok": True, "notifications": items,
            "unread": unread, "count": len(items)}


@router.post("/api/v1/notifications/read")
async def api_v1_notifications_read(
    user: dict = Depends(_ScopeDep("notifications:read")),
    ids: str = Form(""),
):
    """Отметить оповещения прочитанными: ids — id через запятую ("12,15,20").

    Прочитанное не возвращается в unread_only-выборках, но ещё доступно
    в общей ленте (клиент сам решает, что показывать).
    """
    if isinstance(user, JSONResponse):
        return user
    uid = user.get("discord_id", 0)
    if not uid:
        return JSONResponse({"error": "user not identified"}, status_code=400)
    try:
        id_list = [int(x) for x in ids.split(",") if x.strip().isdigit()]
    except ValueError:
        id_list = []
    if not id_list:
        return JSONResponse({"error": "ids required (comma-separated numbers)"},
                            status_code=400)
    import api_notifications
    try:
        await api_notifications.ensure_table()
        marked = await api_notifications.mark_read(uid, id_list)
    except Exception as e:
        log.warning("notifications mark_read failed: %s", e)
        return JSONResponse({"error": "internal"}, status_code=500)
    return {"ok": True, "marked": marked}


@router.post("/api/v1/movienight/start")
async def api_v1_movienight_start(
    user: dict = Depends(_ScopeDep("movienight:manage")),
    max_per_user: int = Form(5),
    mode: str = Form("wheel"),
):
    """Начать сбор фильмов на киновечер (аналог кнопки «Начать сбор»).

    max_per_user: 1–10, mode: 'wheel' | 'tournament'.
    """
    if isinstance(user, JSONResponse):
        return user
    gid = user["guild_id"]
    uid = user.get("discord_id", 0)
    if not uid:
        return JSONResponse({"error": "user not identified"}, status_code=400)
    max_per_user = max(1, min(10, int(max_per_user or 5)))
    if mode not in ("wheel", "tournament"):
        mode = "wheel"
    # g_start_collection идемпотентен: активный сбор уже есть — вернёт его
    collection = await db.g_start_collection(gid, uid, max_per_user, mode)
    # v3.20.8: API-оповещение «начался сбор фильмов» — как при старте из панели
    try:
        import api_notifications
        await api_notifications.ensure_table()
        import api_tokens
        async with api_tokens._connect() as _conn:
            async with _conn.execute(
                "SELECT DISTINCT discord_id FROM api_tokens WHERE revoked_at IS NULL") as _cur:
                _api_uids = [int(r[0]) for r in await _cur.fetchall()]
        await api_notifications.push_many(
            _api_uids, api_notifications.KIND_MOVIE_COLLECTION,
            f"🎬 Сбор фильмов начат ({max_per_user} на участника)",
            {"collection_id": collection.get("id") if isinstance(collection, dict) else None,
             "max_per_user": max_per_user, "mode": mode, "started_by": str(uid)},
            dedupe_key=f"collection_start:{gid}:{collection.get('id') if isinstance(collection, dict) else 0}")
    except Exception as e:
        log.warning("api notify collection_started failed: %s", e)
    try:
        await db.g_log_activity(gid, "collection_started", uid,
                               actor_name=user.get("username") or user.get("display_name"))
    except Exception:
        pass
    return {
        "ok": True,
        "collection_id": collection.get("id") if isinstance(collection, dict) else None,
        "max_per_user": max_per_user,
        "mode": mode,
        "started_by": str(uid),
    }


@router.post("/api/v1/movienight/backlog")
async def api_v1_movienight_backlog(
    user: dict = Depends(_ScopeDep("movienight:backlog")),
    title: str = Form(""),
):
    """Добавить фильм в бэклог (как /api/watched/add — общий список)."""
    if isinstance(user, JSONResponse):
        return user
    title = (title or "").strip()[:MAX_TITLE_LEN]
    if not title:
        return JSONResponse({"error": "title required"}, status_code=400)
    gid = user["guild_id"]
    uid = user.get("discord_id", 0)
    if not uid:
        return JSONResponse({"error": "user not identified"}, status_code=400)
    if await db.g_is_watched(gid, title):
        return JSONResponse({"error": "already in backlog", "title": title},
                            status_code=409)
    added = await db.g_add_watched(gid, title, None, uid)
    if not added:
        return JSONResponse({"error": "failed to add"}, status_code=500)
    try:
        await db.g_check_and_grant_auto(gid, uid, "watched_count")
    except Exception:
        pass
    return JSONResponse({"ok": True, "title": title})


@router.post("/api/v1/movienight/wishlist")
async def api_v1_movienight_wishlist(
    user: dict = Depends(_ScopeDep("movienight:wishlist")),
    title: str = Form(""),
):
    """Добавить фильм в ЛИЧНЫЙ список желаемого (как /api/watchlist/add).

    Правило то же: фильм не может быть у двух людей сразу (это сюрпризы
    для колеса).
    """
    if isinstance(user, JSONResponse):
        return user
    title = (title or "").strip()[:MAX_TITLE_LEN]
    if not title:
        return JSONResponse({"error": "title required"}, status_code=400)
    gid = user["guild_id"]
    uid = user.get("discord_id", 0)
    if not uid:
        return JSONResponse({"error": "user not identified"}, status_code=400)
    # ищем метаданные (постер/год) через Кинопоиск — как в панели
    meta = await kp.lookup_movie(title)
    name = meta["title"] if meta else title
    tmdb_id = meta["tmdb_id"] if meta else None
    watchlist_id, error = await db.g_add_to_watchlist(gid, uid, name, tmdb_id)
    if error == "already_in_other_watchlist":
        return JSONResponse({
            "error": f"Фильм «{name}» уже кем-то добавлен в список желаемого.",
            "error_code": error}, status_code=409)
    if error == "already_yours":
        return JSONResponse({"error": f"Фильм «{name}» уже в вашем списке.",
                             "error_code": error}, status_code=409)
    try:
        await db.g_check_and_grant_auto(gid, uid, "watchlist_count")
        await db.g_log_activity(gid, "watchlist_added", uid,
                               actor_name=user.get("username") or user.get("display_name"),
                               target_name=name)
    except Exception:
        pass
    return JSONResponse({"ok": True, "id": watchlist_id, "title": name})


@router.post("/api/v1/quotes")
async def api_v1_quotes_add(
    user: dict = Depends(_ScopeDep("quotes:add")),
    author: str = Form(""),
    text: str = Form(""),
):
    """Добавить цитату в цитатник (аналог /api/quotes из панели)."""
    if isinstance(user, JSONResponse):
        return user
    author = (author or "").strip()[:MAX_QUOTE_AUTHOR_LEN]
    text = (text or "").strip()[:MAX_QUOTE_TEXT_LEN]
    if not author or not text:
        return JSONResponse({"error": "author and text are required"},
                            status_code=400)
    gid = user["guild_id"]
    uid = user.get("discord_id", 0)
    if not uid:
        return JSONResponse({"error": "user not identified"}, status_code=400)
    quote_id = await db.g_add_quote(gid, author, None, text, uid)
    return JSONResponse({"ok": True, "id": quote_id, "author": author})
