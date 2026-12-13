"""v3.20.0 «Игры» 🎮 — веб-роуты. v3.20.2: витрина + отдельные страницы.

Монтируется в main.py (как honey_routes/cosmetics_routes/moderation_routes):
- GET  /games                       — v3.20.2: витрина игр (карточки-ссылки)
- GET  /games/guessr                — v3.20.2: «Угадай игру» отдельной страницей
- GET  /games/sb                    — v3.20.2: лобби «Морского боя» (PVP: комнаты)
- GET  /games/sb/{code}             — v3.20.2: страница комнаты PVP по коду
- GET  /api/games/guess/state|search, POST start|answer      (Wordle)
- GET  /api/games/seabattle/state, POST start|fire          (против бота)
- POST /api/games/sbpvp/create|join|place|fire, GET state    (PVP v3.20.2)
- GET  /api/honey/balance           — v3.20.2: баланс для сайдбара
- WS   /ws/games                    — v3.20.2: реалтайм комнат PVP

Дневные лимиты (антифарм) в ответах: только «remaining_today» —
фраза «Осталось игр сегодня: N». Без упоминания антифарма в UI.
"""
from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Depends, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

import games
import sb_pvp
from deps import require_user, get_current_guild_id, templates, read_session

log = logging.getLogger("games_routes")
router = APIRouter()


# ============================================================
# v3.20.2: витрина игр
# ============================================================

# Каталог витрины: карточка = ссылка на игру панели. new=True — бейдж
# «NEW» (анонсы новых игр прямо на витрине, требование №7).
SHOWCASE = [
    {"key": "guessr", "title": "Угадай игру по тегам", "emoji": "🔍",
     "url": "/games/guessr", "new": False,
     "desc": "Wordle по каталогу Steam: с каждой попыткой больше подсказок — "
             "жанры, метки, отзыв, год, разработчик. Угадал с 1-й попытки — ×5 мёда.",
     "reward": "до +100 🍯"},
    {"key": "sb-bot", "title": "Морской бой · бот", "emoji": "⚓",
     "url": "/games/sb?mode=bot", "new": False,
     "desc": "Классика 10×10 против бота. Расстановка — на панели, топи все "
             "10 кораблей раньше соперника.",
     "reward": "+100 🍯"},
    {"key": "sb-pvp", "title": "Морской бой · PVP", "emoji": "⚔️",
     "url": "/games/sb", "new": True,
     "desc": "Создай комнату, поделись кодом — расставляйте флот по стандартным "
             "правилам и топите друг друга по очереди. Победа стоит дороже!",
     "reward": "+150 🍯"},
]


@router.get("/games", response_class=HTMLResponse)
async def games_page(request: Request, user: dict = Depends(require_user)):
    """v3.20.2: /games — витрина игр: карточки-ссылки на страницы игр панели.
    Здесь же анонсы: новые игры помечены бейджем NEW."""
    return templates.TemplateResponse(request, "games.html", {
        "user": user,
        "active": "games",
        "showcase": SHOWCASE,
    })


@router.get("/games/guessr", response_class=HTMLResponse)
async def games_guessr_page(request: Request, user: dict = Depends(require_user)):
    """v3.20.2: «Угадай игру» — отдельная страница /games/guessr."""
    return templates.TemplateResponse(request, "games_guessr.html", {
        "user": user,
        "active": "games",
    })


@router.get("/games/sb", response_class=HTMLResponse)
async def games_sb_lobby(request: Request, user: dict = Depends(require_user),
                         mode: str = "pvp"):
    """v3.20.2: лобби «Морского боя» — PVP: комнаты по коду; mode=bot —
    классическая игра против бота (эмулируется фронтами старой сцены)."""
    return templates.TemplateResponse(request, "games_sb.html", {
        "user": user,
        "active": "games",
        "mode": mode,
    })


@router.get("/games/sb/{code}", response_class=HTMLResponse)
async def games_sb_room(request: Request, code: str,
                        user: dict = Depends(require_user)):
    """v3.20.2: страница комнаты PVP — адрес панели /games/sb/<кодкомнаты>.
    Сама комната открывается после создания (хост) или входа по коду (гость)."""
    guild_id = get_current_guild_id(user)
    uid = user.get("discord_id", 0)
    # v3.20.2: авто-сдача просроченного хода при открытии комнаты
    await sb_pvp.sbpvp_surrender_stale(guild_id, code)
    state = await sb_pvp.sbpvp_state(guild_id, uid, code)
    if state.get("error"):
        # гостю с неверным кодом — лобби с сообщением
        return templates.TemplateResponse(request, "games_sb.html", {
            "user": user, "active": "games", "mode": "pvp",
            "join_error": "Комната не найдена или уже закрыта",
        }, status_code=404)
    return templates.TemplateResponse(request, "games_sb_room.html", {
        "user": user,
        "active": "games",
        "code": code,
        "initial_state": json.dumps(state, ensure_ascii=False),
    })


# ============================================================
# «Угадай игру» — API (v3.20.0)
# ============================================================

@router.get("/api/games/guess/state")
async def api_guess_state(user: dict = Depends(require_user)):
    """Активный раунд «Угадай игру» — продолжить после перезагрузки."""
    guild_id = get_current_guild_id(user)
    uid = user.get("discord_id", 0)
    state = await games.guess_active_round(guild_id, uid)
    if state is None:
        return {"ok": True, "state": None,
                "remaining_today": games.GUESS_DAILY_LIMIT
                - await games._guess_played_today(guild_id, uid)}
    # v3.20.0: контракт единый — remaining_today всегда на верхнем уровне
    return {"ok": True, "state": state,
            "remaining_today": state.get("remaining_today", 0)}


@router.post("/api/games/guess/start")
async def api_guess_start(user: dict = Depends(require_user)):
    """Новая игра: панель выбирает СЛУЧАЙНУЮ игру из каталога Steam-игр гильдии."""
    guild_id = get_current_guild_id(user)
    uid = user.get("discord_id", 0)
    result = await games.guess_start(guild_id, uid)
    if result.get("error"):
        codes = {"daily_limit": 429, "no_catalog": 503, "no_meta": 503}
        return JSONResponse(result, status_code=codes.get(result["error"], 400))
    return {"ok": True, "state": result}


@router.post("/api/games/guess/answer")
async def api_guess_answer(user: dict = Depends(require_user),
                           appid: int = 0, round_id: int = 0):
    """Попытка угадать: игрок назвал игру (appid из автодополнения)."""
    guild_id = get_current_guild_id(user)
    uid = user.get("discord_id", 0)
    if not appid or not round_id:
        return JSONResponse({"error": "bad_request"}, status_code=400)
    result = await games.guess_answer(guild_id, uid, round_id, appid)
    if result.get("error"):
        return JSONResponse(result, status_code=400)
    return {"ok": True, "state": result}


@router.get("/api/games/guess/search")
async def api_guess_search(user: dict = Depends(require_user), q: str = ""):
    """Автодополнение названия игры по каталогу гильдии (для ввода догадки)."""
    guild_id = get_current_guild_id(user)
    q = (q or "").strip().lower()
    if len(q) < 2:
        return {"ok": True, "results": []}
    catalog = await games.guild_game_catalog(guild_id, limit=2000)
    results = [
        {"appid": g["appid"], "name": g["name"]}
        for g in catalog if q in (g["name"] or "").lower()
    ][:10]
    return {"ok": True, "results": results}


# ============================================================
# «Морской бой» против бота — API (v3.20.0)
# ============================================================

@router.get("/api/games/seabattle/state")
async def api_sb_state(user: dict = Depends(require_user)):
    """Активная партия морского боя — продолжить после перезагрузки."""
    guild_id = get_current_guild_id(user)
    uid = user.get("discord_id", 0)
    state = await games.sb_active_game(guild_id, uid)
    if state is None:
        # remaining_today и на верхнем уровне (фронт рисует плашку всегда)
        return {"ok": True, "state": None,
                "remaining_today": games.SEABATTLE_DAILY_LIMIT
                - await games._sb_played_today(guild_id, uid)}
    # v3.20.0: контракт единый — remaining_today всегда на верхнем уровне
    return {"ok": True, "state": state,
            "remaining_today": state.get("remaining_today", 0)}


@router.post("/api/games/seabattle/start")
async def api_sb_start(user: dict = Depends(require_user)):
    """Новая партия морского боя (лимит — 5 в день)."""
    guild_id = get_current_guild_id(user)
    uid = user.get("discord_id", 0)
    result = await games.sb_start(guild_id, uid)
    if result.get("error"):
        codes = {"daily_limit": 429}
        return JSONResponse(result, status_code=codes.get(result["error"], 400))
    return {"ok": True, "state": result}


@router.post("/api/games/seabattle/fire")
async def api_sb_fire(user: dict = Depends(require_user),
                      r: int = -1, c: int = -1, game_id: int = 0):
    """Выстрел игрока + ответный ход бота. Победа = +100 мёда."""
    guild_id = get_current_guild_id(user)
    uid = user.get("discord_id", 0)
    if not game_id or r < 0 or c < 0:
        return JSONResponse({"error": "bad_request"}, status_code=400)
    result = await games.sb_fire(guild_id, uid, game_id, r, c)
    if result.get("error"):
        return JSONResponse(result, status_code=400)
    return {"ok": True, "state": result}


# ============================================================
# v3.20.2: «Морской бой» PVP — комнаты по коду
# ============================================================

@router.post("/api/games/sbpvp/create")
async def api_sbpvp_create(user: dict = Depends(require_user)):
    """Создать комнату PVP: хост получает код и страницу /games/sb/<код>."""
    guild_id = get_current_guild_id(user)
    uid = user.get("discord_id", 0)
    result = await sb_pvp.sbpvp_create(guild_id, uid)
    if result.get("error"):
        codes = {"room_exists": 409, "code_exhausted": 503}
        return JSONResponse(result, status_code=codes.get(result["error"], 400))
    await _broadcast_room(guild_id, result["code"], "room_updated")
    return {"ok": True, "state": result}


@router.post("/api/games/sbpvp/join")
async def api_sbpvp_join(user: dict = Depends(require_user), code: str = ""):
    """Войти в комнату по коду (гость)."""
    guild_id = get_current_guild_id(user)
    uid = user.get("discord_id", 0)
    result = await sb_pvp.sbpvp_join(guild_id, uid, code)
    if result.get("error"):
        codes = {"room_full": 409, "room_not_found": 404, "room_not_joinable": 409}
        return JSONResponse(result, status_code=codes.get(result["error"], 400))
    await _broadcast_room(guild_id, code.strip(), "room_updated")
    return {"ok": True, "state": result}


@router.post("/api/games/sbpvp/place")
async def api_sbpvp_place(request: Request, user: dict = Depends(require_user)):
    """Сохранить расстановку (валидация стандартных правил на сервере)."""
    guild_id = get_current_guild_id(user)
    uid = user.get("discord_id", 0)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad_request"}, status_code=400)
    code = str(body.get("code") or "")
    ships = body.get("ships")
    if not code or not isinstance(ships, list):
        return JSONResponse({"error": "bad_request"}, status_code=400)
    result = await sb_pvp.sbpvp_place(guild_id, uid, code, ships)
    if result.get("error"):
        return JSONResponse(result, status_code=400)
    await _broadcast_room(guild_id, code.strip(), "room_updated")
    return {"ok": True, "state": result}


@router.post("/api/games/sbpvp/fire")
async def api_sbpvp_fire(request: Request, user: dict = Depends(require_user)):
    """Выстрел в PVP-партии. Ходы строго по очереди."""
    guild_id = get_current_guild_id(user)
    uid = user.get("discord_id", 0)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad_request"}, status_code=400)
    code = str(body.get("code") or "")
    try:
        r, c = int(body.get("r")), int(body.get("c"))
    except (TypeError, ValueError):
        return JSONResponse({"error": "bad_request"}, status_code=400)
    # авто-сдача просроченного хода: если соперник завис — победа ждущему
    await sb_pvp.sbpvp_surrender_stale(guild_id, code)
    result = await sb_pvp.sbpvp_fire(guild_id, uid, code, r, c)
    if result.get("error"):
        return JSONResponse(result, status_code=400)
    await _broadcast_room(guild_id, code.strip(), "room_updated")
    return {"ok": True, "state": result}


@router.get("/api/games/sbpvp/state")
async def api_sbpvp_state(user: dict = Depends(require_user), code: str = ""):
    """Состояние комнаты PVP (поллинг — фоллбек, если WS недоступен)."""
    guild_id = get_current_guild_id(user)
    uid = user.get("discord_id", 0)
    await sb_pvp.sbpvp_surrender_stale(guild_id, code)
    result = await sb_pvp.sbpvp_state(guild_id, uid, code)
    if result.get("error"):
        return JSONResponse(result, status_code=404)
    return {"ok": True, "state": result}


@router.get("/api/games/sbpvp/rooms")
async def api_sbpvp_rooms(user: dict = Depends(require_user)):
    """Открытые комнаты — лобби /games/sb."""
    guild_id = get_current_guild_id(user)
    await sb_pvp.sbpvp_cleanup_old_rooms(guild_id)
    return {"ok": True, "rooms": await sb_pvp.sbpvp_open_rooms(guild_id)}


@router.get("/api/games/sbpvp/my")
async def api_sbpvp_my(user: dict = Depends(require_user)):
    """Моя незавершённая комната (для лобби: «вернуться в комнату»)."""
    guild_id = get_current_guild_id(user)
    uid = user.get("discord_id", 0)
    return {"ok": True, "room": await sb_pvp.sbpvp_my_room(guild_id, uid)}


# ============================================================
# v3.20.2: баланс мёда для сайдбара (все страницы)
# ============================================================

@router.get("/api/honey/balance")
async def api_honey_balance(user: dict = Depends(require_user)):
    """Баланс мёда — для плашки сайдбара и анимации зачисления.

    v3.20.2: фронт поллит/читает после игровых событий; вместе с балансом
    отдаём last_delta (последняя операция леджера юзера) — чтобы плашка
    показывала ±разницу, а не только число.
    """
    import db
    guild_id = get_current_guild_id(user)
    uid = user.get("discord_id", 0)
    if not uid:
        return {"ok": True, "balance": 0, "last_delta": 0}
    balance = await db.g_honey_balance(guild_id, uid)
    ledger = await db.g_honey_ledger_recent(guild_id, uid, limit=1)
    last_delta = int(ledger[0]["delta"]) if ledger else 0
    return {"ok": True, "balance": balance, "last_delta": last_delta}


# ============================================================
# v3.20.2: WebSocket реалтайм-обновлений комнат PVP
# ============================================================

async def _broadcast_room(guild_id: int, code: str, evtype: str) -> None:
    """Разослать событие комнаты всем подписчикам /ws/games гильдии."""
    try:
        import ws_manager
        await ws_manager.broadcast_guild(
            int(guild_id), evtype, {"code": code})
    except Exception as e:
        log.warning("broadcast room %s failed: %s", code, e)


@router.websocket("/ws/games")
async def ws_games(websocket: WebSocket):
    """WS для страниц игр: события комнат PVP (room_updated).

    Auth — как /ws/wheel (cookie session, v3.10.0 B1): анонимов не пускаем.
    Клиент: страница комнаты слушает room_updated по своему коду и
    перечитывает /api/games/sbpvp/state (лёгкий поллинг по событию).
    """
    session_token = websocket.cookies.get("session")
    if not session_token:
        await websocket.accept()
        try:
            await websocket.send_text(json.dumps({
                "type": "error",
                "payload": {"code": "unauthorized", "message": "session required"},
            }, ensure_ascii=False))
        except Exception:
            pass
        await websocket.close(code=4401, reason="session required")
        return
    user = read_session(session_token)
    if not user:
        await websocket.accept()
        try:
            await websocket.send_text(json.dumps({
                "type": "error",
                "payload": {"code": "unauthorized", "message": "invalid session"},
            }, ensure_ascii=False))
        except Exception:
            pass
        await websocket.close(code=4401, reason="invalid session")
        return

    guild_id_str = websocket.query_params.get("guild_id", "0")
    try:
        guild_id = int(guild_id_str)
    except (ValueError, TypeError):
        guild_id = 0

    try:
        if guild_id != 0:
            from guild import is_guild_approved
            if not await is_guild_approved(guild_id):
                await websocket.accept()
                # v3.20.2: error-сообщение ДО close (как /ws/wheel) — фронт
                # показывает причину и НЕ реконнектится бесконечно
                try:
                    await websocket.send_text(json.dumps({
                        "type": "error",
                        "payload": {"code": "invalid_guild",
                                    "message": f"Guild {guild_id} is not approved."},
                    }, ensure_ascii=False))
                except Exception:
                    pass
                await websocket.close(code=4001, reason="guild not approved")
                return
    except Exception as e:
        log.warning("WS games guild validation failed %s: %s", guild_id, e)
        await websocket.accept()
        await websocket.close(code=4002, reason="validation error")
        return

    import ws_manager
    await ws_manager.connect(websocket, guild_id)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        await ws_manager.disconnect(websocket)
    except Exception as e:
        log.warning("WS games handler error guild=%s: %s", guild_id, e, exc_info=True)
        await ws_manager.disconnect(websocket)
        try:
            await websocket.close(code=4002, reason=str(e))
        except Exception:
            pass
