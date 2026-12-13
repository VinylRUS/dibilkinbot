"""v3.20.0 «Игры» 🎮 — веб-роуты: страница /games + API двух игр.

Монтируется в main.py (как honey_routes/cosmetics_routes/moderation_routes):
- GET  /games                          — страница (Wordle + Морской бой, табы)
- GET  /api/games/guess/state          — активный раунд или null
- POST /api/games/guess/start          — новая игра (СЛУЧАЙНАЯ игра из каталога)
- POST /api/games/guess/answer         — попытка (appid из автодополнения)
- GET  /api/games/guess/search?q=...   — автодополнение по каталогу гильдии
- GET  /api/games/seabattle/state      — активная партия или null
- POST /api/games/seabattle/start      — новая партия
- POST /api/games/seabattle/fire       — выстрел {r, c}

Дневные лимиты (антифарм) в ответах: только «remaining_today» —
фраза «Осталось игр сегодня: N». Без упоминания антифарма в UI.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

import games
from deps import require_user, get_current_guild_id, templates

log = logging.getLogger("games_routes")
router = APIRouter()


@router.get("/games", response_class=HTMLResponse)
async def games_page(request: Request, user: dict = Depends(require_user)):
    """Страница игр: таб «Угадай игру» (Wordle) + таб «Морской бой»."""
    return templates.TemplateResponse(request, "games.html", {
        "user": user,
        "active": "games",
    })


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
