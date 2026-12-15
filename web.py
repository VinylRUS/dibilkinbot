"""FastAPI веб-панель.

- Логин по Discord ID (через проверку участия в сервере с ботом) или логин/пароль для админа
- Multi-tenant: каждый юзер видит данные своего current_guild_id
- Страницы: /, /wheel, /winners, /watched, /quotes, /profile, /select_guild
- Админ-only: /tokens, /channels, /features, /users, /guilds
- WebSocket на /ws/wheel для real-time обновлений колеса
- JSON API: /api/wheel/*, /api/quotes/*, /api/watchlist/*, /api/winners/*/rate
"""
from __future__ import annotations

import asyncio
import math
import os
import secrets
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, Form, HTTPException, Request, WebSocket, WebSocketDisconnect, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, URLSafeTimedSerializer

import crypto
import api_tokens  # v3.20.4: токены внешнего API (секция профиля)
import db
import wheel_test_log
import ws_manager
from config import settings

# v2.3.3: модульная структура — wheel и movienight роуты в отдельных файлах
from deps import (
    JSONResponse,
    serializer, templates, create_session, read_session,
    get_current_user, require_user, require_admin, require_superuser,
    get_current_guild_id, anonymize_items,
    _get_bot_version, _get_git_commit_id,
    invalidate_role_cache,  # v3.10.0 (B3): инвалидация кеша роли после смены
)
from timezone_utils import format_msk, format_msk_short
import wheel_routes
import movienight_routes

TEMPLATES_DIR = Path(__file__).parent / "templates"
SESSION_TTL = 60 * 60 * 24 * 7  # 7 дней

app = FastAPI(title="Kinovecher Panel", docs_url=None, redoc_url=None, openapi_url=None)
# v2.3.3: templates импортирован из deps.py — настраиваем globals ОДИН раз
# bot_version и commit_id вычисляются через _get_git_commit_id() из deps.py
templates.env.globals['bot_version'] = _get_bot_version()
templates.env.globals['commit_id'] = _get_git_commit_id()
templates.env.globals['bot_version_with_commit'] = f"{_get_bot_version()}({_get_git_commit_id()})"
# v3.4: avatar_url function for templates — serves from local cache
templates.env.globals['avatar_url'] = lambda discord_id: f"/avatars/{int(discord_id)}" if discord_id else "/static/icons/user.png"
# v3.19.0: CSS-эффекты загруженной рамки (глоу/hue) — для <img>-оверлея
# в магазине/профиле; метаданные эффектов идут из каталога косметики.
def _frame_effect_css(effects: dict | None) -> str:
    try:
        import cosmetics
        return cosmetics.effect_css(cosmetics.normalize_effects(effects))
    except Exception:
        return ""
templates.env.globals['frame_effect_css'] = _frame_effect_css


# v2.0.4: Глобальный handler для 422 — FastAPI по умолчанию возвращает {detail: [{loc, msg, type, ...}]}
# Фронт теперь умеет парсить этот формат, но также добавим человекочитаемое поле `error`.
@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    errors = []
    for err in exc.errors():
        loc = err.get("loc", [])
        field = loc[-1] if loc else "?"
        msg = err.get("msg", "")
        errors.append(f"{field}: {msg}")
    return JSONResponse(
        status_code=422,
        content={
            "error": "; ".join(errors) if errors else "validation failed",
            "detail": exc.errors(),  # оригинальный формат FastAPI для совместимости
        },
    )


# v3.10.0: 403/404 exception handlers — для HTML рендерят простую страницу,
# для fetch (Accept: application/json) — JSON.
@app.exception_handler(403)
async def handler_403(request: Request, exc: HTTPException):
    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"error": exc.detail or "forbidden"}, status_code=403)
    return templates.TemplateResponse(request, "error.html", {
        "code": 403,
        "title": "Доступ запрещён",
        "message": exc.detail or "У вас нет прав для просмотра этой страницы.",
    }, status_code=403)


@app.exception_handler(404)
async def handler_404(request: Request, exc: HTTPException):
    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"error": "not found"}, status_code=404)
    return templates.TemplateResponse(request, "error.html", {
        "code": 404,
        "title": "Не найдено",
        "message": "Страница не существует или была удалена.",
    }, status_code=404)


# v3.0.3: Cache-Control middleware — HTML responses должны быть no-store,
# иначе после deploy браузер отдаёт закешированную старую страницу (с старым
# JS-кодом внутри, который использует устаревший guild_id / Discord ID).
# Это было причиной бага: /movienight показывал guild_id=0 потому что в
# кэше браузера лежал HTML с того времени, когда current_guild_id в сессии
# был 0. /wheel работал потому что пользователь зашёл впервые — HTML был свежий.
# Static files кэшируются через ?v=commit_id в URL (см. Jinja globals).
@app.middleware("http")
async def no_cache_html_middleware(request: Request, call_next):
    response = await call_next(request)
    try:
        content_type = response.headers.get("content-type", "")
        if "text/html" in content_type:
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
    except Exception:
        pass
    return response


_STATIC_DIR = Path(__file__).parent / "static"
_cached_bot_version: str | None = None

# v2.3.3: Lock против race condition при одновременных спинах.
# Ключ — guild_id. Не даёт двум юзерам одновременно крутить колесо в одной гильдии,
# что могло привести к удалению одного и того же item'а дважды и рассинхрону клиентов.

# v2.3.3 Вариант D: состояние активных спинов.
# spin_id → {guild_id, items, mode, is_test, duration, started_at, completed}
# Используется /api/wheel/result для валидации и fallback-таймером.
# v3.9.1: app.mount('/static') перенесён НИЖЕ route'ов /static/icons/custom и
# /static/wheel_gifs — иначе Mount перехватывает все /static/* запросы и
# fallback-роуты для персистентных каталогов (custom иконки ачивок, GIF секторов
# колеса) недостижимы → 404 на проде (на dev спасал symlink).

# v3.4: Avatar proxy — serves cached Discord avatars from local storage.
# Templates use {{ avatar_url(discord_id) }} which returns /avatars/{id}.
# If not cached → downloads from Discord CDN → caches → serves.
# If download fails → serves SVG letter avatar fallback.
@app.get("/avatars/{discord_id}")
async def serve_cached_avatar(discord_id: int):
    """Serve avatar from local cache. Falls back to SVG letter avatar if:
    - Avatar not cached and can't be downloaded (404, network error)
    - User not in DB
    - User has no avatar_url stored

    v3.10.0 (A5): если discord_id вне int64 диапазона (< 0 или > 2^63-1) —
    возвращаем SVG fallback вместо OverflowError 500. Реальные Discord snowflake
    IDs (18 цифр) всегда в int64, но аноним может передать 99999999999999999999999999.
    """
    import avatar_cache

    # v3.10.0 (A5): валидация диапазона — защита от OverflowError в SQLite
    if discord_id < 0 or discord_id > (2**63 - 1):
        svg = avatar_cache.generate_letter_avatar_svg("", discord_id)
        return Response(content=svg, media_type="image/svg+xml",
                        headers={"Cache-Control": "public, max-age=300"})

    # 1. Check if cached file exists
    path = avatar_cache.get_avatar_path(discord_id)
    if path.exists() and path.stat().st_size > 100:
        return FileResponse(str(path), media_type="image/png")

    # 2. Not cached — try to download from Discord (via stored URL in DB)
    cached = await avatar_cache.ensure_cached(discord_id)
    if cached:
        # Download succeeded — serve the cached file
        if path.exists() and path.stat().st_size > 100:
            return FileResponse(str(path), media_type="image/png")

    # 3. Download failed — serve SVG letter avatar
    # Get user's name for the initial letter
    name = ""
    try:
        user = await db.get_user(discord_id)
        if user:
            name = user[2] or user[1] or ""  # display_name or username
    except Exception:
        pass

    svg = avatar_cache.generate_letter_avatar_svg(name, discord_id)
    return Response(content=svg, media_type="image/svg+xml",
                    headers={"Cache-Control": "public, max-age=300"})  # 5 min cache for fallback

# v2.1.0: C3 fix — custom_*.png иконки ачивок сохраняем в /app/data/icons
# (персистентный путь, переживает redeploy Docker-образа). Создаём symlink
# static/icons/custom → /app/data/icons чтобы StaticFiles их раздавал по /static/icons/.
# Symlink создаётся один раз при старте, не пересоздаётся если уже есть.
import os as _os
import logging as _logging
_data_icons_dir = _os.environ.get("DATABASE_PATH", "/app/data/bot.db")
_data_icons_dir = _os.path.dirname(_os.path.abspath(_data_icons_dir)) if _data_icons_dir else "/app/data"
_data_icons_dir = _os.path.join(_data_icons_dir, "icons")
try:
    _os.makedirs(_data_icons_dir, exist_ok=True)
    _static_icons_link = _STATIC_DIR / "icons" / "custom"
    if not _static_icons_link.exists() and (_STATIC_DIR / "icons").exists():
        try:
            _static_icons_link.symlink_to(_data_icons_dir, target_is_directory=True)
            _logging.getLogger("achievements").info("Created symlink %s → %s", _static_icons_link, _data_icons_dir)
        except (OSError, NotImplementedError):
            # Symlink не поддерживается (Windows без прав, или файл уже есть) — fallback:
            # будем раздавать напрямую через дополнительный route ниже.
            pass
except Exception as _e:
    _logging.getLogger("achievements").warning("Failed to setup /app/data/icons: %s", _e)


@app.get("/static/icons/custom/{filename:path}")
async def _serve_custom_icon(filename: str):
    """v2.1.0: Fallback-роут для раздачи custom_*.png из /app/data/icons,
    если symlink не сработал (Windows-хосты без прав).

    v3.9.1: route зарегистрирован ДО app.mount('/static') — иначе Mount
    перехватывает /static/* и этот route недостижим."""
    # FileResponse импортирован в начале файла (v3.4.2)
    # Защита от path traversal
    if ".." in filename or "/" in filename:
        return JSONResponse({"error": "invalid filename"}, status_code=400)
    file_path = _os.path.join(_data_icons_dir, filename)
    if not _os.path.exists(file_path):
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(file_path)


# v3.7.0: кастомные GIF для секторов колеса — храним в /app/data/wheel_gifs
# (персистентный путь, переживает redeploy Docker-образа). Раздаём через
# fallback-роут (как /static/icons/custom), symlink не используем чтобы
# не плодить ссылки — git-ignored anyway.
_data_wheel_gifs_dir = _os.environ.get("DATABASE_PATH", "/app/data/bot.db")
_data_wheel_gifs_dir = _os.path.dirname(_os.path.abspath(_data_wheel_gifs_dir)) if _data_wheel_gifs_dir else "/app/data"
_data_wheel_gifs_dir = _os.path.join(_data_wheel_gifs_dir, "wheel_gifs")
try:
    _os.makedirs(_data_wheel_gifs_dir, exist_ok=True)
except (OSError, PermissionError) as _e:
    _logging.getLogger("web").warning("Failed to create wheel_gifs dir %s: %s", _data_wheel_gifs_dir, _e)


@app.get("/static/wheel_gifs/{filename:path}")
async def _serve_wheel_gif(filename: str):
    """v3.7.0: Раздача GIF и PNG-постеров секторов колеса из /app/data/wheel_gifs.

    Fallback-роут (без symlink) — работает на любой ОС. Cache-Control: immutable
    + 1 день max-age — файлы immutable (имя содержит hash URL'а), браузер кеширует.

    v3.9.1: route зарегистрирован ДО app.mount('/static') — иначе Mount
    перехватывает /static/* и этот route недостижим (баг A2 из аудита:
    GIF на секторах и кастомные иконки ачивок всегда 404 на проде)."""
    if ".." in filename or "/" in filename:
        return JSONResponse({"error": "invalid filename"}, status_code=400)
    file_path = _os.path.join(_data_wheel_gifs_dir, filename)
    if not _os.path.exists(file_path):
        return JSONResponse({"error": "not found"}, status_code=404)
    # GIF — image/gif, PNG — image/png
    media_type = "image/gif" if filename.lower().endswith(".gif") else "image/png"
    return FileResponse(
        file_path,
        media_type=media_type,
        headers={"Cache-Control": "public, max-age=86400, immutable"},
    )


# v3.11: PWA — service worker должен отдаваться из корня, иначе его scope
# ограничится /static/ и он не сможет перехватывать навигации по всему сайту.
@app.get("/sw.js", include_in_schema=False)
async def service_worker():
    sw_path = _STATIC_DIR / "sw.js"
    if not sw_path.exists():
        return Response(status_code=404)
    return FileResponse(
        sw_path,
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


@app.get("/manifest.webmanifest", include_in_schema=False)
async def web_manifest():
    man_path = _STATIC_DIR / "manifest.webmanifest"
    if not man_path.exists():
        return Response(status_code=404)
    return FileResponse(man_path, media_type="application/manifest+json")


# v3.9.1: mount /static ПОСЛЕ персистентных fallback-роутов выше.
# Starlette проверяет маршруты по порядку регистрации — Mount('/static')
# перехватывает все /static/* запросы. Если mount стоит раньше — routes
# /static/icons/custom/{filename} и /static/wheel_gifs/{filename} недостижимы.
if _STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")


# === Session ===
# create_session и read_session импортированы из deps.py


def _is_https_request(request: Request) -> bool:
    """Определить, идёт ли запрос по HTTPS.

    Учитывает X-Forwarded-Proto (если за reverse-proxy: nginx, BotHost, etc.).
    """
    if request.url.scheme == "https":
        return True
    forwarded_proto = request.headers.get("x-forwarded-proto", "").lower()
    return forwarded_proto == "https"


def _cookie_secure_flag(request: Request) -> dict:
    """Вернуть kwargs для set_cookie: secure=True только на HTTPS.

    На HTTP (dev) secure=True сделал бы cookie невидимым для браузера.
    """
    return {"secure": True} if _is_https_request(request) else {}

# read_session импортирована из deps.py


app.include_router(wheel_routes.router)
app.include_router(movienight_routes.router)

@app.on_event("startup")
async def _startup():
    await db.init_db()


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.get("/api/ping/discord")
async def api_ping_discord(_user: dict = Depends(require_user)):
    """Проверка соединения с Discord (бот онлайн + latency)."""
    try:
        import bot as bot_module
        bot_instance = bot_module.get_bot_instance()
        if not bot_instance or not bot_instance.is_ready():
            return JSONResponse({"online": False, "error": "bot not ready"})
        latency_ms = round(bot_instance.latency * 1000, 1) if bot_instance.latency else None
        return JSONResponse({"online": True, "latency_ms": latency_ms})
    except Exception as e:
        return JSONResponse({"online": False, "error": str(e)})


@app.get("/api/ping/telegram")
async def api_ping_telegram(_user: dict = Depends(require_user)):
    """Проверка соединения с Telegram Bot API."""
    import httpx
    raw_token = await db.get_setting("telegram_token")
    if not raw_token:
        return JSONResponse({"online": False, "error": "token not set"})
    token = crypto.decrypt(raw_token)
    # v3.10.0 (A11): если расшифровка вернула None (ключ APP_SECRET изменён или
    # токен повреждён) — не делаем HTTP запрос на botNone/getMe, это бесполезный
    # внешний вызов + засоряет логи Telegram API.
    if not token:
        return JSONResponse({"online": False, "error": "token decryption failed (check APP_SECRET)"})
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(f"https://api.telegram.org/bot{token}/getMe")
            if r.status_code == 200:
                data = r.json()
                bot_info = data.get("result", {})
                return JSONResponse({
                    "online": True,
                    "bot_name": bot_info.get("username", ""),
                })
            return JSONResponse({"online": False, "error": f"HTTP {r.status_code}"})
    except Exception as e:
        return JSONResponse({"online": False, "error": str(e)})


@app.post("/theme")
async def set_theme(request: Request, theme: str = Form(...)):
    """Установить тему (light/dark). Записывает куку и редиректит обратно."""
    if theme not in ("light", "dark"):
        theme = "light"
    resp = RedirectResponse(url="/", status_code=303)
    resp.set_cookie("theme", theme, max_age=60 * 60 * 24 * 365, httponly=True, samesite="lax", **_cookie_secure_flag(request))
    return resp


def _theme(request: Request) -> str:
    """Текущая тема из куки (light по умолчанию)."""
    return request.cookies.get("theme", "light")


# Регистрируем глобально для всех шаблонов, чтобы не передавать явно
from timezone_utils import format_msk, format_msk_short
templates.env.globals["theme_from_request"] = lambda request: request.cookies.get("theme", "auto")
templates.env.globals["format_msk"] = format_msk
templates.env.globals["format_msk_short"] = format_msk_short


# v1.8.0: проверка включён ли модуль Тайный Санта
async def is_santa_enabled_async() -> bool:
    """Проверяет включён ли модуль Тайный Санта (тумблер в /features)."""
    val = await db.get_setting("santa_enabled")
    return val == "1"


def is_santa_enabled_sync() -> bool:
    """Sync-версия для Jinja2 шаблонов (читает из кеша db._settings_cache)."""
    import time
    cached = db._settings_cache.get("santa_enabled")
    if cached and time.time() - cached[1] < db._CACHE_TTL:
        return cached[0] == "1"
    return False


# Алиас для удобства
async def is_santa_enabled() -> bool:
    return await is_santa_enabled_async()


templates.env.globals["santa_enabled"] = is_santa_enabled_sync


# v3.18.0: синхронные тумблеры интеграций для сайдбара — иконки исчезают,
# когда интеграция выключена в админке → Фичи (как santa_enabled).
def _toggle_enabled_sync(key: str, default: str = "0") -> bool:
    """Sync-чтение тумблера из db._settings_cache (сталость ≤ 30с, как у santa)."""
    import time
    cached = db._settings_cache.get(key)
    if cached and time.time() - cached[1] < db._CACHE_TTL:
        return cached[0] == "1"
    return default == "1"


def is_chaosledger_enabled_sync() -> bool:
    """ChaosLedger включён? (cl_ws_enabled — общий тумблер модуля)."""
    return _toggle_enabled_sync("cl_ws_enabled")


def is_modrinth_enabled_sync() -> bool:
    """Modrinth включён? (modrinth_enabled — дефолт 1, до первого сохранения)."""
    return _toggle_enabled_sync("modrinth_enabled", "1")


templates.env.globals["chaosledger_enabled"] = is_chaosledger_enabled_sync
templates.env.globals["modrinth_enabled"] = is_modrinth_enabled_sync


def _db_month_name(mm: str) -> str:
    """v3.17.0: '03' → 'марта' — имя месяца для витрины ДР в шаблонах."""
    try:
        return db.MONTH_NAMES_RU.get(int(mm), "")
    except (TypeError, ValueError):
        return ""


templates.env.globals["db_month_name"] = _db_month_name


async def get_user_guilds(user_payload: dict) -> list[dict]:
    """Список серверов, доступных пользователю.
    - Обычный юзер: только те сервера, где он участник (через бота) и которые approved
    - Админ: ВСЕ сервера (даже не approved, даже не где он участник)

    v3.10.0 (B2): проверка членства в КОНКРЕТНОЙ гильдии через is_guild_member(discord_id, guild_id).
    Раньше is_guild_member(discord_id) проверяла любую гильдию бота — юзер.member в guild A
    давал доступ к guild B.
    """
    import guild as guild_module
    if user_payload.get("is_admin"):
        return await guild_module.list_guilds(approved_only=False)
    # Обычный юзер — через бота проверяем где он участник
    import bot as bot_module
    discord_id = user_payload.get("discord_id", 0)
    if not discord_id:
        return []
    all_guilds = await guild_module.list_guilds(approved_only=True)
    result = []
    for g in all_guilds:
        # v3.10.0 (B2): проверяем членство в КОНКРЕТНОЙ гильдии
        is_member, _ = await bot_module.is_guild_member(discord_id, g["guild_id"])
        if is_member:
            result.append(g)
    return result


@app.get("/login", response_class=HTMLResponse)
async def login_form(request: Request, error: Optional[str] = None):
    return templates.TemplateResponse(request, "login.html", {
        "error": error,
    })


@app.post("/login")
async def login_submit(
    request: Request,
    login: str = Form(...),
    password: str = Form("", alias="password"),
):
    """Двухшаговый логин:
    Шаг 1: юзер вводит Discord ID → бот проверяет участника сервера
    Шаг 2: если у юзера нет пароля → редирект на /set-password
           если есть пароль → проверка пароля → сессия
    Админ может войти через env ADMIN_PASSWORD (если совпадает).
    """
    login = login.strip()
    password = password.strip()

    is_env_admin_pass = settings.admin_password and secrets.compare_digest(password, settings.admin_password)

    # Способ 1: классический env-админ по логину+паролю (login="admin", password="changeme")
    is_env_admin_login = secrets.compare_digest(login, settings.admin_login)
    if is_env_admin_login and is_env_admin_pass and not login.isdigit():
        admin_guild_id = 0
        if settings.admin_discord_id:
            try:
                import bot as bot_module
                is_member, member_info = await bot_module.is_guild_member(settings.admin_discord_id)
                if is_member and member_info:
                    admin_guild_id = member_info.get("guild_id", 0)
                    import guild as guild_module
                    await guild_module.init_guild_tables(admin_guild_id)
                    await guild_module.upsert_guild(
                        admin_guild_id,
                        member_info.get("guild_name", "Discord Server"),
                        auto_approve=True,
                    )
            except Exception:
                pass
        user_payload = {
            "discord_id": 0,
            "username": login,
            "is_admin": True,
            "is_superuser": True,
            "role": "superuser",
            "avatar_url": None,
            "current_guild_id": admin_guild_id,
        }
        token = create_session(user_payload)
        resp = RedirectResponse(url="/", status_code=303)
        resp.set_cookie("session", token, max_age=SESSION_TTL, httponly=True, samesite="lax", **_cookie_secure_flag(request))
        return resp

    # Способ 2: вход по Discord ID (число)
    if login.isdigit():
        discord_id = int(login)

        # Проверка участника сервера через бота
        import bot as bot_module
        is_member, member_info = await bot_module.is_guild_member(discord_id)
        if not is_member:
            return RedirectResponse(url="/login?error=not_member", status_code=303)

        # Данные из Discord
        display_name = member_info["display_name"]
        username = member_info["username"]
        avatar_url = member_info.get("avatar_url")
        roles = member_info.get("roles", [])
        top_role = member_info.get("top_role")
        guild_name = member_info.get("guild_name")
        member_guild_id = member_info.get("guild_id", 0)

        # Проверка прав
        is_admin = await db.is_admin(discord_id)
        is_superuser = await db.is_superuser(discord_id)
        user_role = await db.get_user_role(discord_id)

        # Если это Discord ID админа (env ADMIN_DISCORD_ID) — проверяем env ADMIN_PASSWORD
        if settings.admin_discord_id is not None and discord_id == settings.admin_discord_id:
            if not is_env_admin_pass:
                return RedirectResponse(url="/login?error=admin_password", status_code=303)
            is_admin = True
            is_superuser = True
            user_role = "superuser"

        # Авто-создание/обновление юзера в БД
        await db.upsert_user(
            discord_id,
            username=username,
            display_name=display_name,
            avatar_url=avatar_url,
            roles=roles,
            top_role=top_role,
            guild_name=guild_name,
        )
        if is_admin:
            await db.set_admin(discord_id, True)

        # Регистрируем guild
        if member_guild_id:
            import guild as guild_module
            try:
                await guild_module.init_guild_tables(member_guild_id)
                if is_admin:
                    await guild_module.upsert_guild(
                        member_guild_id, guild_name or "Discord Server",
                        auto_approve=True,
                    )
                else:
                    await guild_module.upsert_guild(
                        member_guild_id, guild_name or "Discord Server",
                    )
            except Exception as e:
                import logging
                logging.getLogger("web").warning("Failed to init guild %s: %s", member_guild_id, e)

        # === Двухшаговый логин: проверяем пароль ===
        # Админ с env ADMIN_PASSWORD — пропускает проверку пароля БД
        if not (settings.admin_discord_id is not None and discord_id == settings.admin_discord_id):
            user_has_password = await db.has_password(discord_id)
            if not user_has_password:
                # Нет пароля → возвращаем на логин с попапом установки пароля
                # Сохраняем discord_id в временной сессии (через куку)
                resp = RedirectResponse(url=f"/login?need_password=1&did={discord_id}", status_code=303)
                # Временная кука на 5 минут для установки пароля
                temp_token = create_session({
                    "discord_id": discord_id,
                    "username": display_name,
                    "is_admin": is_admin,
                    "avatar_url": avatar_url,
                    "current_guild_id": member_guild_id,
                    "temp": True,
                })
                resp.set_cookie("temp_session", temp_token, max_age=300, httponly=True, samesite="lax", **_cookie_secure_flag(request))
                return resp

            # Есть пароль → проверяем
            if not password:
                # Пароль не введён — возвращаем на логин с подсказкой
                return RedirectResponse(url=f"/login?error=password_required&did={discord_id}", status_code=303)

            if not await db.verify_user_password(discord_id, password):
                return RedirectResponse(url=f"/login?error=wrong_password&did={discord_id}", status_code=303)

        # Успешный вход
        user_payload = {
            "discord_id": discord_id,
            "username": display_name,
            "is_admin": is_admin,
            "is_superuser": is_superuser,
            "role": user_role,
            "avatar_url": avatar_url,
            "roles": roles,
            "top_role": top_role,
            "guild_name": guild_name,
            "current_guild_id": member_guild_id,
        }
        token = create_session(user_payload)
        resp = RedirectResponse(url="/", status_code=303)
        resp.set_cookie("session", token, max_age=SESSION_TTL, httponly=True, samesite="lax", **_cookie_secure_flag(request))
        resp.delete_cookie("temp_session")
        return resp

    return RedirectResponse(url="/login?error=invalid", status_code=303)


@app.get("/logout")
async def logout():
    resp = RedirectResponse(url="/login", status_code=303)
    resp.delete_cookie("session")
    resp.delete_cookie("temp_session")
    return resp


# === Set Password (v1.8.2) ===

@app.get("/set-password", response_class=HTMLResponse)
async def set_password_page(request: Request, discord_id: Optional[int] = None):
    """Страница установки пароля. Доступ через temp_session куку."""
    # Читаем temp_session
    temp_token = request.cookies.get("temp_session")
    if not temp_token:
        return RedirectResponse(url="/login", status_code=303)
    temp_user = read_session(temp_token)
    if not temp_user or not temp_user.get("temp"):
        return RedirectResponse(url="/login", status_code=303)
    return templates.TemplateResponse(request, "set_password.html", {
        "discord_id": temp_user.get("discord_id", 0),
        "username": temp_user.get("username", ""),
    })


@app.post("/set-password")
async def set_password_submit(
    request: Request,
    password: str = Form(...),
    password_confirm: str = Form(...),
):
    """Установить пароль для юзера.

    v3.10.0 (A4): для fetch-запросов (Accept: application/json) возвращаем JSON
    вместо 303 редиректа. Раньше сервер всегда отвечал 303 → fetch следовал →
    r.ok=true → ложный успех даже при ошибке (пароль < 8 символов, mismatch).
    """
    # v3.10.0 (A4): определяем fetch-запрос по Accept header
    wants_json = "application/json" in request.headers.get("accept", "")

    def json_or_redirect(url, error=None):
        if wants_json:
            return JSONResponse({"ok": False, "error": error or "failed"} if error else {"ok": True})
        return RedirectResponse(url=url, status_code=303)

    temp_token = request.cookies.get("temp_session")
    if not temp_token:
        return json_or_redirect("/login", "session expired")
    temp_user = read_session(temp_token)
    if not temp_user or not temp_user.get("temp"):
        return json_or_redirect("/login", "session expired")

    discord_id = temp_user.get("discord_id", 0)
    if not discord_id:
        return json_or_redirect("/login?error=invalid", "invalid session")

    password = password.strip()
    password_confirm = password_confirm.strip()

    if not password:
        return json_or_redirect("/set-password?error=empty", "password required")
    if len(password) < 8:
        return json_or_redirect("/set-password?error=short", "minimum 8 characters")
    if password != password_confirm:
        return json_or_redirect("/set-password?error=mismatch", "passwords do not match")

    # Устанавливаем пароль
    success = await db.set_user_password(discord_id, password)
    if not success:
        return json_or_redirect("/set-password?error=failed", "failed to set password")

    # Успех
    if wants_json:
        resp = JSONResponse({"ok": True, "redirect": f"/login?error=password_set&did={discord_id}"})
    else:
        resp = RedirectResponse(url=f"/login?error=password_set&did={discord_id}", status_code=303)
    resp.delete_cookie("temp_session")
    return resp


@app.post("/api/users/{discord_id}/reset-password")
async def api_reset_password(
    discord_id: int,
    _user: dict = Depends(require_superuser),
):
    """Сбросить пароль юзера (только админ).
    Юзер получит DM в Discord с уведомлением.
    """
    success = await db.reset_user_password(discord_id)
    if not success:
        return JSONResponse({"error": "not found"}, status_code=404)

    # Отправляем DM юзеру в Discord
    try:
        import bot as bot_module
        bot_instance = bot_module.get_bot_instance()
        if bot_instance:
            member = None
            for g in bot_instance.guilds:
                member = g.get_member(discord_id)
                if member is None:
                    try:
                        member = await g.fetch_member(discord_id)
                    except Exception:
                        member = None
                if member:
                    break
            if member:
                try:
                    await member.send(
                        "ℹ️ Ваш пароль от веб-панели был сброшен администратором.\n"
                        "При следующем входе вам будет предложено установить новый пароль."
                    )
                except Exception as e:
                    import logging
                    logging.getLogger("web").warning("Failed to DM user %s: %s", discord_id, e)
    except Exception as e:
        import logging
        logging.getLogger("web").warning("Reset password DM failed: %s", e)

    return JSONResponse({"ok": True, "discord_id": discord_id})


@app.get("/select_guild", response_class=HTMLResponse)
async def select_guild_page(request: Request, _user: dict = Depends(require_user)):
    """Страница выбора сервера."""
    guilds = await get_user_guilds(_user)
    current_guild_id = get_current_guild_id(_user)
    return templates.TemplateResponse(request, "select_guild.html", {
        "user": _user,
        "guilds": guilds,
        "current_guild_id": current_guild_id,
    })


@app.post("/select_guild")
async def select_guild_submit(
    request: Request,
    _user: dict = Depends(require_user),
    guild_id: int = Form(...),
):
    """Переключиться на выбранный сервер. Обновляет current_guild_id в сессии."""
    # Проверяем что юзер имеет доступ к этому серверу
    available = await get_user_guilds(_user)
    available_ids = {g["guild_id"] for g in available}
    if guild_id not in available_ids:
        return RedirectResponse(url="/select_guild?error=no_access", status_code=303)

    # Обновляем сессию с новым current_guild_id
    _user["current_guild_id"] = guild_id
    token = create_session(_user)
    resp = RedirectResponse(url="/", status_code=303)
    resp.set_cookie("session", token, max_age=SESSION_TTL, httponly=True, samesite="lax", **_cookie_secure_flag(request))
    return resp


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request, _user: dict = Depends(require_user)):
    guild_id = get_current_guild_id(_user)

    # Статусы токенов (глобальные)
    saved_kp = bool(await db.get_setting("kinopoisk_token"))
    saved_tg = bool(await db.get_setting("telegram_token"))

    # Версия бота для footer (кешированная — не парсит CHANGELOG при каждом запросе)
    global _cached_bot_version
    if not _cached_bot_version:
        from changelog_parser import get_latest_version
        _cached_bot_version = get_latest_version("CHANGELOG.md")
    bot_version = _cached_bot_version

    # init_guild_tables НЕ вызываем — таблицы уже созданы при on_ready бота.
    # Дополнительный вызов при каждом запросе = спам в логах + лишний I/O.

    # === «Сейчас» — статус киновечера ===
    active_collection = await db.g_get_active_collection(guild_id)
    ready_count = 0
    total_count = 0
    my_collection_status = None
    if active_collection:
        participants = await db.g_list_collection_participants(guild_id, active_collection["id"])
        total_count = len(participants)
        ready_count = sum(1 for p in participants if p["is_ready"])
        user_discord_id = _user.get("discord_id", 0)
        my_p = await db.g_get_santa_participant(guild_id, active_collection["id"], user_discord_id) if False else None
        # Проверяем статус юзера в сборе
        for p in participants:
            if p["user_discord_id"] == user_discord_id:
                if p["kicked_at"]:
                    my_collection_status = "кикнут"
                elif p["is_ready"]:
                    my_collection_status = "готов"
                else:
                    my_collection_status = "ещё не готов"
                break
        if not my_collection_status:
            my_collection_status = "не присоединился"

    # Колесо
    wheel_items = await db.g_list_wheel_items(guild_id, active_only=True)
    wheel_count = len(wheel_items)

    # Недавний победитель
    recent_winner = await db.g_get_recent_winner(guild_id, since_minutes=60)

    # === Чек-лист настроек ===
    # v3.10.2: блок «Ваш профиль» показывает только неподключённые сервисы.
    # tg_username больше не нужен — текст «Telegram привязан: @…» убран из шаблона.
    user_discord_id = _user.get("discord_id", 0)
    is_tg_linked = await db.is_tg_linked(user_discord_id) if user_discord_id else False
    is_steam_set = await db.is_steam_profile_set(user_discord_id) if user_discord_id else False

    # === Админ данные ===
    admin_activity = []
    unrated_winners = []
    if _user.get("is_admin"):
        # v3.10: активность из guild_activity_log (персистентные события:
        # ачивки, сборы, колесо, цитаты, steam, вишлист). Убрано «заходил(а) в панель»
        # для всех — теперь видны реальные действия участников.
        _ACTION_LABELS = {
            "achievement_granted": "получил(а) ачивку",
            "collection_started": "запустил(а) сбор на киновечер",
            "wheel_spun": "крутнул(а) колесо",
            "quote_added": "добавил(а) цитату",
            "steam_linked": "привязал(а) Steam",
            "watchlist_added": "добавил(а) в вишлист",
            "watched": "посмотрел(а) фильм",
            "login": "заходил(а) в панель",
            # v3.18.0: мёд-операции — человекочитаемые, вместо сырых
            # ключей «honey_bee_manual «15538…»» на дашборде.
            "honey_gift": "подарил(а) мёд",
            "honey_bee_manual": "выпустил(а) пчелу",
            "honey_bank_adjust": "скорректировал(а) банк мёда",
            "honey_clan_created": "создал(а) гильдию",
            "honey_admin_adjust": "изменил(а) баланс мёда",
        }
        raw_activity = await db.g_list_activity(guild_id, limit=15, days=7)
        for ev in raw_activity:
            label = _ACTION_LABELS.get(ev["event_type"], ev["event_type"])
            # v3.18.0: сырые числовые target'ы (ID каналов из старых записей
            # honey_bee_manual, ID юзеров из старых honey_gift) не показываем —
            # «выпустил(а) пчелу» без «1553834041768828256».
            target = ev.get("target_name")
            if target and str(target).isdigit():
                target = None
            action = f"{label} «{target}»" if target else label
            admin_activity.append({
                "discord_id": ev["actor_discord_id"],
                "username": ev["actor_name"],
                "action": action,
                "time_ago": ev["time_ago"],
                "event_type": ev["event_type"],
            })

        # Неоценённые победители
        all_winners = await db.g_get_winners_with_ratings(guild_id, limit=20)
        for w in all_winners:
            if w["ratings_count"] < 3 and len(unrated_winners) < 5:
                unrated_winners.append({
                    "lot_name": w["lot_name"],
                    "ratings_count": w["ratings_count"],
                    "total_count": 4,  # примерный максимум участников
                })

    # Активные участники (виден всем юзерам, не только админ)
    # v2.0.1: берём 22, enriched Discord статусами, сортировка online→idle→dnd→offline
    active_members = await db.list_active_members_with_discord(limit=22)
    # Обогащаем Discord статусами
    # v3.18.0: рамки аватара — как на публичном профиле. Одним запросом
    # (he_frames_all), чтобы не дёргать БД 22 раза.
    # v3.19.0: для загруженных файловых рамок достаём метаданные каталога
    # (file_url + эффекты) — одним проходом по каталогу гильдии.
    try:
        import honey_economy as _he_frames
        frames_map = await _he_frames.he_frames_all(guild_id)
        import cosmetics as _cosm
        cat = {f["key"]: f for f in await _cosm.catalog_list(guild_id)}
        for m in active_members:
            m["frame"] = frames_map.get(m["discord_id"])
            entry = cat.get(m["frame"]) if m["frame"] else None
            if entry is not None and entry.get("file_url"):
                # файловая рамка: ключ не даёт CSS-класс — рендер <img>-оверлеем
                m["frame"] = None
                m["frame_file"] = entry["file_url"]
                m["frame_style"] = _cosm.effect_css(entry["effects"])
                m["frame_pulse"] = bool(entry["effects"].get("pulse"))
    except Exception as e:
        import logging
        logging.getLogger("dashboard").warning("member frames failed: %s", e)
    try:
        import bot as bot_module
        # v3.10: фильтруем ушедших с сервера — но только если бот запущен.
        # Если бот остановлен, get_member_discord_info вернёт None для всех,
        # и фильтр опустошил бы список — поэтому в этом случае показываем всех.
        bot_running = bool(getattr(bot_module, "_bot_running", False))
        status_order = {'online': 0, 'idle': 1, 'dnd': 2, 'offline': 3}
        for m in active_members:
            m["_on_server"] = False  # по умолчанию считаем неизвестным
            try:
                info = await bot_module.get_member_discord_info(m["discord_id"], int(guild_id))
                if info:
                    m["status"] = info["status"]
                    m["status_emoji"] = info["status_emoji"]
                    m["current_game"] = info["current_game"]
                    m["voice_channel"] = info["voice_channel"]
                    m["_on_server"] = True
            except Exception:
                pass
        if bot_running:
            # Бот запущен: info=None значит юзер покинул сервер — убираем из списка
            active_members = [m for m in active_members if m.get("_on_server")]
        # Если бот не запущен — оставляем всех (status останется offline из db-функции)
        active_members.sort(key=lambda m: status_order.get(m.get("status", "offline"), 3))
        active_members = active_members[:22]  # максимум 22
    except Exception:
        pass

    # v2.3.2: Совместные игровые сессии (только если бот запущен)
    joint_sessions = []
    try:
        joint_sessions = await bot_module.get_joint_play_sessions(int(guild_id))
    except Exception as e:
        import logging
        logging.getLogger("dashboard").warning("joint_play_sessions failed: %s", e)

    # v3.10.1: «Тайный Санта» в быстрых кнопках — админам всегда,
    # Пчёлам только во время активного события.
    has_active_santa = False
    if not _user.get("is_admin"):
        try:
            has_active_santa = bool(await db.g_get_active_santa_event(int(guild_id)))
        except Exception as e:
            import logging
            logging.getLogger("dashboard").warning("active santa check failed: %s", e)

    # v3.11: «Мёд» 🍯 — баланс/стрик текущего пользователя + топ-5 лидерборда
    honey = {"balance": 0, "streak": 0, "leaderboard": [], "lottery": None,
             "lottery_last": None}
    if user_discord_id:
        try:
            honey["balance"] = await db.g_honey_balance(guild_id, user_discord_id)
            honey["streak"] = await db.g_activity_streak(guild_id, user_discord_id)
            honey["leaderboard"] = await db.g_honey_leaderboard(guild_id, limit=5)
        except Exception as e:
            import logging
            logging.getLogger("dashboard").warning("honey dashboard failed: %s", e)
        # v3.15.1: лотерея «Улей» переехала с /honey на дашборд — карточка
        # под карточкой мёда (сжатая, 2 карточки в ряд).
        try:
            import honey_economy as he
            honey["lottery"] = await he.he_lottery_info(guild_id, user_discord_id)
            honey["lottery_last"] = await he.he_lottery_last(guild_id)
        except Exception as e:
            import logging
            logging.getLogger("dashboard").warning("lottery dashboard failed: %s", e)

    # v3.11: Лента подписок — активность тех, на кого подписан текущий пользователь
    _FEED_LABELS = {
        "achievement_granted": "получил(а) ачивку",
        "collection_started": "запустил(а) сбор на киновечер",
        "wheel_spun": "крутнул(а) колесо",
        "quote_added": "добавил(а) цитату",
        "steam_linked": "привязал(а) Steam",
        "watchlist_added": "добавил(а) в вишлист",
        "watched": "посмотрел(а) фильм",
        "login": "заходил(а) в панель",
        # v3.18.0: мёд-операции — те же человекочитаемые метки, что в админ-ленте
        "honey_gift": "подарил(а) мёд",
        "honey_bee_manual": "выпустил(а) пчелу",
        "honey_bank_adjust": "скорректировал(а) банк мёда",
        "honey_clan_created": "создал(а) гильдию",
        "honey_admin_adjust": "изменил(а) баланс мёда",
    }
    following_feed = []
    if user_discord_id:
        try:
            for ev in await db.g_following_feed(guild_id, user_discord_id, limit=10):
                label = _FEED_LABELS.get(ev["event_type"], ev["event_type"])
                # v3.18.0: сырые числовые ID в target'ах не показываем (см. выше)
                target = ev.get("target_name")
                if target and str(target).isdigit():
                    target = None
                action = f"{label} «{target}»" if target else label
                following_feed.append({
                    "discord_id": ev["actor_discord_id"],
                    "username": ev["actor_name"],
                    "action": action,
                    "time_ago": ev["time_ago"],
                })
        except Exception as e:
            import logging
            logging.getLogger("dashboard").warning("following feed failed: %s", e)

    return templates.TemplateResponse(request, "panel.html", {
        "user": _user,
        "current_guild_id": guild_id,
        "bot_version": bot_version,
        "honey": honey,
        "following_feed": following_feed,
        "saved_kp": saved_kp,
        "saved_tg": saved_tg,
        "active_collection": active_collection,
        "ready_count": ready_count,
        "total_count": total_count,
        "my_collection_status": my_collection_status,
        "wheel_count": wheel_count,
        "recent_winner": recent_winner,
        "is_tg_linked": is_tg_linked,
        "is_steam_set": is_steam_set,
        "admin_activity": admin_activity,
        "unrated_winners": unrated_winners,
        "active_members": active_members,
        "joint_sessions": joint_sessions,
        "has_active_santa": has_active_santa,
    })


# === Tokens (admin only) ===

KNOWN_TOKENS = [
    ("discord_token", "Discord Bot Token"),
    ("telegram_token", "Telegram Bot Token"),
    ("kinopoisk_token", "Kinopoisk API Token (kinopoiskapiunofficial.tech)"),
    ("steam_api_key", "Steam Web API Key (steamcommunity.com/dev/apikey) — для модуля Тайный Санта"),
    ("github_token", "GitHub Personal Access Token (опционально) — для мониторинга версий. Без него лимит 60 req/hour"),
    ("modrinth_token", "Modrinth Personal Access Token (опционально) — для подписок на приватные/draft модпаки. Создаётся в modrinth.com/settings/pats"),
    # v3.20.0: ChaosLedger отключён — секрет не показываем
    # ("cl_ws_token", "ChaosLedger WS-токен (общий секрет для мода; введите произвольную длинную строку)"),
    # v3.18.0: секрет для входящего webhook событий пчелы POST /api/bee/event
    # (заголовок X-Bee-Token) — внешние системы пишут события в ленту /honey.
    ("bee_webhook_token", "Пчела: токен webhook /api/bee/event (заголовок X-Bee-Token; произвольная длинная строка)"),
]


@app.get("/tokens", response_class=HTMLResponse)
async def tokens_form(request: Request, _user: dict = Depends(require_superuser)):
    saved = {}
    for key, _label in KNOWN_TOKENS:
        v = await db.get_setting(key)
        saved[key] = bool(v)
    return templates.TemplateResponse(request, "tokens.html", {
        "user": _user,
        "tokens": KNOWN_TOKENS,
        "saved": saved,
    })


async def _tokens_store(updates: dict[str, str]) -> None:
    """Сохранить непустые токены (шифруются). Общий хелп для /tokens и /adminpanel/tokens."""
    for key, val in updates.items():
        if val:
            encrypted = crypto.encrypt(val)
            await db.set_setting(key, encrypted, is_secret=True)


@app.post("/tokens")
async def tokens_save(
    request: Request,
    _user: dict = Depends(require_superuser),
    discord_token: str = Form(""),
    telegram_token: str = Form(""),
    kinopoisk_token: str = Form(""),
    steam_api_key: str = Form(""),
    github_token: str = Form(""),
    modrinth_token: str = Form(""),
    # v3.20.0: cl_ws_token убран — ChaosLedger отключён
    bee_webhook_token: str = Form(""),
):
    updates = {
        "discord_token": discord_token.strip(),
        "telegram_token": telegram_token.strip(),
        "kinopoisk_token": kinopoisk_token.strip(),
        "steam_api_key": steam_api_key.strip(),
        "github_token": github_token.strip(),
        "modrinth_token": modrinth_token.strip(),
        # v3.20.0: ChaosLedger отключён
        "bee_webhook_token": bee_webhook_token.strip(),
    }
    await _tokens_store(updates)
    return RedirectResponse(url="/tokens?saved=1", status_code=303)


@app.post("/adminpanel/tokens")
async def adminpanel_tokens_save(
    request: Request,
    _user: dict = Depends(require_superuser),
    discord_token: str = Form(""),
    telegram_token: str = Form(""),
    kinopoisk_token: str = Form(""),
    steam_api_key: str = Form(""),
    github_token: str = Form(""),
    modrinth_token: str = Form(""),
    # v3.20.0: cl_ws_token убран — ChaosLedger отключён
    bee_webhook_token: str = Form(""),
):
    """v3.18.0: сохранение вкладки «Токены» ИЗ админ-панели — остаёмся на месте
    (багфикс: раньше выкидывало на standalone /tokens?saved=1)."""
    updates = {
        "discord_token": discord_token.strip(),
        "telegram_token": telegram_token.strip(),
        "kinopoisk_token": kinopoisk_token.strip(),
        "steam_api_key": steam_api_key.strip(),
        "github_token": github_token.strip(),
        "modrinth_token": modrinth_token.strip(),
        # v3.20.0: ChaosLedger отключён
        "bee_webhook_token": bee_webhook_token.strip(),
    }
    await _tokens_store(updates)
    return RedirectResponse(url="/adminpanel?tab=tokens&saved=1", status_code=303)


# === Channels (admin only) ===

KNOWN_CHANNELS = [
    ("panel_base_url", "URL веб-панели (для кнопок в Telegram, например https://your-bot.bothost.tech)"),
    ("channel_quotes_id", "ID канала #цитатник"),
    ("channel_announce_id", "ID канала анонсов киновечера"),
    ("channel_winners_id", "ID канала #winners (куда постить победителей колеса)"),
    ("channel_achievements_id", "ID канала для анонсов ачивок (куда постить выдачи достижений)"),
    ("channel_updates_id", "ID канала обновлений бота (куда постить changelog)"),
    ("channel_admin_updates_id", "ID канала для админских анонсов (опционально; если пусто — шлём в DM админу)"),
    ("role_movie_ping_id", "ID роли для пинга анонсов"),
    ("telegram_chat_id", "Telegram chat_id для бэклога просмотренных"),
    ("telegram_thread_id", "Telegram thread_id (ID темы форума, опционально)"),
    ("tg_winners_chat_id", "Telegram chat_id для победителей колеса (опционально)"),
    ("tg_winners_thread_id", "Telegram thread_id для победителей колеса (опционально)"),
    # v3.14.0: ChaosLedger WS reverse-tunnel settings (не секреты).
    # v3.20.0: ChaosLedger отключён — настройки мода убраны из админки
    # ("cl_ws_server_id", "ChaosLedger: человекочитаемый id сервера (например dibilki) — для логов и идентификации подключения мода"),
    # ("cl_ws_url", "ChaosLedger: публичный URL бота, на который стучится мод (например wss://your-bot.bothost.tech/ws/chaosledger). Это поле информационное — мод берёт URL из своего chaosledger.properties."),
]


@app.get("/channels", response_class=HTMLResponse)
async def channels_form(request: Request, _user: dict = Depends(require_superuser)):
    values = {key: (await db.get_setting(key) or "") for key, _label in KNOWN_CHANNELS}
    return templates.TemplateResponse(request, "channels.html", {
        "user": _user,
        "channels": KNOWN_CHANNELS,
        "values": values,
    })


@app.post("/channels")
async def channels_save(
    request: Request,
    _user: dict = Depends(require_superuser),
    panel_base_url: str = Form(""),
    channel_quotes_id: str = Form(""),
    channel_announce_id: str = Form(""),
    channel_winners_id: str = Form(""),
    channel_achievements_id: str = Form(""),
    channel_updates_id: str = Form(""),
    channel_admin_updates_id: str = Form(""),
    role_movie_ping_id: str = Form(""),
    telegram_chat_id: str = Form(""),
    telegram_thread_id: str = Form(""),
    tg_winners_chat_id: str = Form(""),
    tg_winners_thread_id: str = Form(""),
    # v3.20.0: ChaosLedger отключён — поля убраны
):
    updates = {
        "panel_base_url": panel_base_url.strip(),
        "channel_quotes_id": channel_quotes_id.strip(),
        "channel_announce_id": channel_announce_id.strip(),
        "channel_winners_id": channel_winners_id.strip(),
        "channel_achievements_id": channel_achievements_id.strip(),
        "channel_updates_id": channel_updates_id.strip(),
        "channel_admin_updates_id": channel_admin_updates_id.strip(),
        "role_movie_ping_id": role_movie_ping_id.strip(),
        "telegram_chat_id": telegram_chat_id.strip(),
        "telegram_thread_id": telegram_thread_id.strip(),
        "tg_winners_chat_id": tg_winners_chat_id.strip(),
        "tg_winners_thread_id": tg_winners_thread_id.strip(),
        # v3.20.0: ChaosLedger отключён
    }
    for key, val in updates.items():
        if val:
            await db.set_setting(key, val, is_secret=False)
        else:
            await db.delete_setting(key)
    return RedirectResponse(url="/channels?saved=1", status_code=303)


@app.post("/adminpanel/channels")
async def adminpanel_channels_save(
    request: Request,
    _user: dict = Depends(require_superuser),
    panel_base_url: str = Form(""),
    channel_quotes_id: str = Form(""),
    channel_announce_id: str = Form(""),
    channel_winners_id: str = Form(""),
    channel_achievements_id: str = Form(""),
    channel_updates_id: str = Form(""),
    channel_admin_updates_id: str = Form(""),
    role_movie_ping_id: str = Form(""),
    telegram_chat_id: str = Form(""),
    telegram_thread_id: str = Form(""),
    tg_winners_chat_id: str = Form(""),
    tg_winners_thread_id: str = Form(""),
    # v3.20.0: ChaosLedger отключён — поля убраны
):
    """v3.18.0: сохранение вкладки «Каналы» ИЗ админ-панели — остаёмся на месте
    (багфикс: раньше выкидывало на standalone /channels?saved=1)."""
    updates = {
        "panel_base_url": panel_base_url.strip(),
        "channel_quotes_id": channel_quotes_id.strip(),
        "channel_announce_id": channel_announce_id.strip(),
        "channel_winners_id": channel_winners_id.strip(),
        "channel_achievements_id": channel_achievements_id.strip(),
        "channel_updates_id": channel_updates_id.strip(),
        "channel_admin_updates_id": channel_admin_updates_id.strip(),
        "role_movie_ping_id": role_movie_ping_id.strip(),
        "telegram_chat_id": telegram_chat_id.strip(),
        "telegram_thread_id": telegram_thread_id.strip(),
        "tg_winners_chat_id": tg_winners_chat_id.strip(),
        "tg_winners_thread_id": tg_winners_thread_id.strip(),
        # v3.20.0: ChaosLedger отключён
    }
    for key, val in updates.items():
        if val:
            await db.set_setting(key, val, is_secret=False)
        else:
            await db.delete_setting(key)
    return RedirectResponse(url="/adminpanel?tab=channels&saved=1", status_code=303)


# === Features toggles ===

KNOWN_FEATURES = [
    ("tg_crosspost_quotes", "Кросс-постить цитаты в Telegram", "0"),
    ("tg_crosspost_announce", "Кросс-постить анонсы киновечера в Telegram", "0"),
    ("santa_enabled", "Включить модуль «Тайный Санта» (Steam-игры)", "0"),
    ("db_backup_enabled", "Еженедельный бэкап БД в Telegram (для админа)", "1"),
    # v3.20.0: ChaosLedger ОТКЛЮЧЁН (мёд начисляется в панели — модуль
    # «Мёд»; Minecraft-мод не используется, роутеры не монтируются).
    # ("cl_ws_enabled", "Включить модуль ChaosLedger (WS reverse-tunnel к моду на Exaroton)", "0"),
    # v3.18.0: Modrinth — мониторинг модпаков. Выключенный тумблер прячет
    # иконку «Модпаки» из сайдбара, останавливает фоновый монитор и закрывает
    # страницу /modpacks с API.
    ("modrinth_enabled", "Включить интеграцию Modrinth (модпаки, анонсы обновлений)", "1"),
]


@app.get("/features", response_class=HTMLResponse)
async def features_form(request: Request, _user: dict = Depends(require_superuser)):
    values = {key: (await db.get_setting(key) or default) for key, _label, default in KNOWN_FEATURES}
    return templates.TemplateResponse(request, "features.html", {
        "user": _user,
        "features": KNOWN_FEATURES,
        "values": values,
        "is_admin": _user.get("is_admin", False),
    })


@app.post("/features")
async def features_save(
    request: Request,
    _user: dict = Depends(require_superuser),
    tg_crosspost_quotes: bool = Form(False),
    tg_crosspost_announce: bool = Form(False),
    santa_enabled: bool = Form(False),
    db_backup_enabled: bool = Form(False),
    # v3.20.0: cl_ws_enabled убран — ChaosLedger отключён
    modrinth_enabled: bool = Form(True),
):
    await db.set_setting("tg_crosspost_quotes", "1" if tg_crosspost_quotes else "0", is_secret=False)
    await db.set_setting("tg_crosspost_announce", "1" if tg_crosspost_announce else "0", is_secret=False)
    await db.set_setting("santa_enabled", "1" if santa_enabled else "0", is_secret=False)
    await db.set_setting("db_backup_enabled", "1" if db_backup_enabled else "0", is_secret=False)
    # v3.20.0: ChaosLedger отключён — тумблер не сохраняем
    await db.set_setting("modrinth_enabled", "1" if modrinth_enabled else "0", is_secret=False)
    return RedirectResponse(url="/features?saved=1", status_code=303)


@app.post("/adminpanel/features")
async def adminpanel_features_save(
    request: Request,
    _user: dict = Depends(require_superuser),
    tg_crosspost_quotes: bool = Form(False),
    tg_crosspost_announce: bool = Form(False),
    santa_enabled: bool = Form(False),
    db_backup_enabled: bool = Form(False),
    # v3.20.0: cl_ws_enabled убран — ChaosLedger отключён
    modrinth_enabled: bool = Form(True),
):
    """v3.18.0: сохранение вкладки «Фичи» ПРЯМО ИЗ админ-панели.

    Багфикс: раньше форма админки постовала на standalone /features и после
    сохранения юзер выкидывался с /adminpanel?tab=features на голую
    страницу /features?saved=1. Теперь постим на /adminpanel/features и
    возвращаемся на ту же вкладку с баннером «Сохранено».
    """
    await db.set_setting("tg_crosspost_quotes", "1" if tg_crosspost_quotes else "0", is_secret=False)
    await db.set_setting("tg_crosspost_announce", "1" if tg_crosspost_announce else "0", is_secret=False)
    await db.set_setting("santa_enabled", "1" if santa_enabled else "0", is_secret=False)
    await db.set_setting("db_backup_enabled", "1" if db_backup_enabled else "0", is_secret=False)
    # v3.20.0: ChaosLedger отключён — тумблер не сохраняем
    await db.set_setting("modrinth_enabled", "1" if modrinth_enabled else "0", is_secret=False)
    return RedirectResponse(url="/adminpanel?tab=features&saved=1", status_code=303)


# === Admin panel (v2.3.1 — только для Матка) ===

@app.get("/adminpanel", response_class=HTMLResponse)
async def admin_panel_page(request: Request, _user: dict = Depends(require_admin)):
    """v3.10.0: Настройки панели с табами.

    require_admin (Трутень+) — Трутень видит только таб «Гифки».
    Матка (is_superuser) видит все табы: Гифки, Юзеры, Токены, Каналы, Фичи, Серверы.
    """
    guild_id = get_current_guild_id(_user)
    is_superuser = _user.get("is_superuser", False)

    # v3.10.0: данные для таба «Гифки» — видны всем admin+
    hub_gif_url = await db.g_get_hub_gif(guild_id)
    hub_gif_library = await db.g_get_hub_gif_library(guild_id)

    # Для Трутня — не загружаем superuser-only данные
    users = []
    saved_tokens = {}
    channel_values = {}
    feature_values = {}
    guilds = []
    KNOWN_TOKENS_LOCAL = []
    KNOWN_CHANNELS_LOCAL = []
    KNOWN_FEATURES_LOCAL = []

    if is_superuser:
        users = await db.list_users()
        KNOWN_TOKENS_LOCAL = KNOWN_TOKENS
        for key, _label in KNOWN_TOKENS:
            saved_tokens[key] = bool(await db.get_setting(key))
        KNOWN_CHANNELS_LOCAL = KNOWN_CHANNELS
        channel_values = {key: (await db.get_setting(key) or "") for key, _label in KNOWN_CHANNELS}
        KNOWN_FEATURES_LOCAL = KNOWN_FEATURES
        feature_values = {key: (await db.get_setting(key) or default) for key, _label, default in KNOWN_FEATURES}
        import guild as guild_module
        guilds = await guild_module.list_guilds(approved_only=False)

    # v3.15.1: «Мёд» — гильдии и общий банк переехали с /honey в админ-панель
    # (только Матка). Читаем здесь, рендерит таб «Мёд» в admin_panel.html.
    honey_clans = []
    honey_bank = None
    honey_bank_log = []
    frames_catalog_admin = []
    if is_superuser:
        try:
            import honey_economy as he
            honey_clans = await he.he_clan_list(guild_id)
            honey_bank = await he.he_bank_balance(guild_id)
            honey_bank_log = await he.he_bank_log(guild_id, limit=25)
        except Exception as e:
            import logging
            logging.getLogger("adminpanel").warning("honey admin context failed: %s", e)
        # v3.19.0: каталог рамок для карточки «Рамки» (legacy + загруженные)
        try:
            import cosmetics as _cosm
            frames_catalog_admin = await _cosm.catalog_list(guild_id)
        except Exception as e:
            import logging
            logging.getLogger("adminpanel").warning("frames catalog admin failed: %s", e)

    # v3.3: latest commit info for self-update button (только для Матки)
    current_version = None
    current_commit = None
    if is_superuser:
        from deps import _get_bot_version, _get_git_commit_id
        current_version = _get_bot_version()
        current_commit = _get_git_commit_id()

    # v3.10.0: default tab зависит от роли
    default_tab = "gifs" if not is_superuser else request.query_params.get("tab", "gifs")
    active_tab = request.query_params.get("tab", default_tab)

    return templates.TemplateResponse(request, "admin_panel.html", {
        "user": _user,
        "users": users,
        "tokens": KNOWN_TOKENS_LOCAL,
        "saved_tokens": saved_tokens,
        "channels": KNOWN_CHANNELS_LOCAL,
        "channel_values": channel_values,
        "features": KNOWN_FEATURES_LOCAL,
        "feature_values": feature_values,
        "guilds": guilds,
        "role_labels": db.ROLE_LABELS,
        "active_tab": active_tab,
        "current_version": current_version,
        "current_commit": current_commit,
        "hub_gif_url": hub_gif_url,
        "hub_gif_library": hub_gif_library,
        "honey_clans": honey_clans,
        "honey_bank": honey_bank,
        "honey_bank_log": honey_bank_log,
        "frames_catalog_admin": frames_catalog_admin,
    })


@app.post("/api/admin/self_update")
async def api_self_update(_user: dict = Depends(require_superuser)):
    """v3.3: Self-update — скачивает zip с GitHub main и заменяет файлы.

    Для BotHost где git не работает. Бот уже имеет httpx (используется для
    Modrinth, GitHub monitor, Kinopoisk) — используем его для скачивания.

    Сохраняет: data/, .env, bot.db, config/, __pycache__/
    Заменяет: все .py, templates/, static/, CHANGELOG.md, и т.д.

    После обновления нужно перезапустить процесс (кнопка Restart на BotHost).
    """
    import httpx
    import zipfile
    import tempfile
    import shutil
    import os

    GITHUB_ZIP_URL = "https://github.com/VinylRUS/dibilkinbot/archive/refs/heads/main.zip"

    try:
        # 1. Download zip from GitHub
        async with httpx.AsyncClient(timeout=120.0, follow_redirects=True) as client:
            r = await client.get(GITHUB_ZIP_URL)
        if r.status_code != 200:
            return JSONResponse(
                {"ok": False, "error": f"GitHub returned HTTP {r.status_code}"},
                status_code=502,
            )

        # 2. Save to temp file
        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
            tmp.write(r.content)
            tmp_path = tmp.name

        try:
            # 3. Extract to temp directory
            extract_dir = tempfile.mkdtemp()
            with zipfile.ZipFile(tmp_path, 'r') as zf:
                zf.extractall(extract_dir)

            # GitHub zip has a top-level dir like "dibilkinbot-main/"
            entries = os.listdir(extract_dir)
            if len(entries) == 1 and os.path.isdir(os.path.join(extract_dir, entries[0])):
                source_dir = os.path.join(extract_dir, entries[0])
            else:
                source_dir = extract_dir

            # 4. Current directory (where the bot runs)
            current_dir = os.path.dirname(os.path.abspath(__file__))

            # 5. Files/dirs to PRESERVE (don't overwrite)
            preserve = {
                'data', '.git', 'config', '__pycache__', '.env',
                'bot.db', '.env.example', '.gitignore', '.dockerignore',
                '.github',  # GitHub Actions workflows
            }

            # 6. Copy new files over current ones
            copied = 0
            skipped = []
            for item in os.listdir(source_dir):
                if item in preserve:
                    skipped.append(item)
                    continue
                src = os.path.join(source_dir, item)
                dst = os.path.join(current_dir, item)
                try:
                    if os.path.isdir(src):
                        if os.path.exists(dst):
                            shutil.rmtree(dst)
                        shutil.copytree(src, dst)
                    else:
                        shutil.copy2(src, dst)
                    copied += 1
                except Exception as e:
                    skipped.append(f"{item} (error: {e})")

            # 7. Get new version from downloaded CHANGELOG
            new_changelog = os.path.join(source_dir, "CHANGELOG.md")
            new_version = "?"
            try:
                with open(new_changelog) as f:
                    for line in f:
                        if line.startswith("## v"):
                            new_version = line.strip().split()[0]
                            break
            except Exception:
                pass

            import logging
            logging.getLogger("deploy").info(
                "Self-update: %d files copied, %d skipped, new version=%s",
                copied, len(skipped), new_version,
            )

            return JSONResponse({
                "ok": True,
                "message": f"Обновлено {copied} файлов. Версия: {new_version}. "
                           f"Перезапустите процесс на BotHost чтобы применить.",
                "files_copied": copied,
                "skipped": skipped,
                "new_version": new_version,
            })
        finally:
            os.unlink(tmp_path)
            shutil.rmtree(extract_dir, ignore_errors=True)

    except Exception as e:
        return JSONResponse(
            {"ok": False, "error": f"Update failed: {e}"},
            status_code=500,
        )


@app.post("/api/admin/add_user")
async def api_add_user(
    _user: dict = Depends(require_superuser),
    discord_id: str = Form(...),
    username: str = Form(""),
):
    """Добавить юзера вручную по Discord ID."""
    discord_id = discord_id.strip()
    if not discord_id.isdigit():
        return JSONResponse({"error": "Discord ID должен быть числом"}, status_code=400)
    discord_id = int(discord_id)
    # Проверяем не существует ли уже
    existing = await db.get_user(discord_id)
    if existing:
        return JSONResponse({"error": "Юзер уже существует"}, status_code=409)
    await db.upsert_user(discord_id, username=username or f"User {discord_id}", display_name=username or None)
    return JSONResponse({"ok": True})


@app.post("/api/admin/delete_user")
async def api_delete_user(
    _user: dict = Depends(require_superuser),
    discord_id: int = Form(...),
):
    """Удалить юзера из БД."""
    # Нельзя удалить env-админа
    if settings.admin_discord_id and discord_id == int(settings.admin_discord_id):
        return JSONResponse({"error": "Нельзя удалить env-админа"}, status_code=400)
    async with db._connect() as conn:
        await conn.execute("DELETE FROM users WHERE discord_id = ?", (discord_id,))
        await conn.commit()
    return JSONResponse({"ok": True})


@app.post("/api/admin/set_steam")
async def api_admin_set_steam(
    _user: dict = Depends(require_superuser),
    discord_id: int = Form(...),
    steam_url: str = Form(...),
):
    """Установить Steam-профиль юзеру через ссылку."""
    import steam
    steam_url = steam_url.strip()
    if not steam_url:
        # Очищаем
        await db.set_user_steam_profile(discord_id, None, None, None, None)
        return JSONResponse({"ok": True, "cleared": True})
    validation = await steam.validate_steam_profile(steam_url)
    if not validation["valid"]:
        return JSONResponse({"error": validation.get("error", "Невалидный профиль")}, status_code=400)
    await db.set_user_steam_profile(
        discord_id,
        validation["steam_profile_url"],
        validation["steam_id64"],
        validation["steam_persona"],
        validation["steam_avatar_url"],
    )
    return JSONResponse({"ok": True, "persona": validation.get("steam_persona", "")})


@app.post("/api/admin/set_role")
async def api_admin_set_role(
    _user: dict = Depends(require_superuser),
    discord_id: int = Form(...),
    role: str = Form(...),
):
    """Изменить роль юзера."""
    if role not in ("superuser", "junior-admin", "user"):
        return JSONResponse({"error": "Неверная роль"}, status_code=400)
    # Нельзя понизить env-админа
    if settings.admin_discord_id and discord_id == int(settings.admin_discord_id) and role != "superuser":
        return JSONResponse({"error": "Нельзя понизить env-админа (управляется через ADMIN_DISCORD_ID в env)"}, status_code=400)
    ok = await db.set_user_role(discord_id, role)
    if not ok:
        # v3.6.1: раньше тут всегда было {"ok": True} — UI показывал «Сохранено»,
        # но в БД ничего не менялось (set_user_role молча возвращал False для env-admin).
        return JSONResponse(
            {"error": "Не удалось изменить роль — возможно это env-админ или юзера нет в БД. Подробности в логах db."},
            status_code=400,
        )
    # v3.10.0 (B3): инвалидировать кеш роли — новый запрос сразу увидит новую роль
    invalidate_role_cache(discord_id)
    return JSONResponse({"ok": True})


@app.get("/api/profile/steam_status")
async def api_steam_status(_user: dict = Depends(require_superuser), discord_id: int = 0):
    """Проверить привязан ли Steam-профиль к юзеру (для админ-панели)."""
    if not discord_id:
        return JSONResponse({"linked": False})
    profile = await db.get_user_steam_profile(discord_id)
    if profile and profile.get("steam_id64"):
        return JSONResponse({"linked": True, "persona": profile.get("steam_persona", "")})
    return JSONResponse({"linked": False})


# === Winners page (для всех залогиненных) ===

@app.get("/winners", response_class=HTMLResponse)
async def winners_page(
    request: Request,
    _user: dict = Depends(require_user),
    q: str = "",
    page: int = 1,
):
    """Победители с агрегированными рейтингами + пагинация + поиск."""
    guild_id = get_current_guild_id(_user)
    page = max(1, page)
    per_page = 20
    offset = (page - 1) * per_page
    search = q.strip() or None
    winners = await db.g_get_winners_with_ratings(guild_id, limit=per_page, offset=offset, search=search)
    total = await db.g_count_winners(guild_id, search)
    user_discord_id = _user.get("discord_id", 0)
    for w in winners:
        w["user_rating"] = await db.g_get_user_rating(guild_id, w["id"], user_discord_id) if user_discord_id else None
    total_pages = max(1, (total + per_page - 1) // per_page)
    # v3.11: счётчики комментариев к фильмам на странице
    comment_counts = {}
    try:
        comment_counts = await db.g_film_comment_counts(guild_id, [w["id"] for w in winners])
    except Exception as e:
        import logging
        logging.getLogger("winners").warning("comment counts failed: %s", e)
    for w in winners:
        w["comment_count"] = comment_counts.get(w["id"], 0)
    # v3.11: «Спорные фильмы» — показываем только на 1-й странице без поиска
    controversial = []
    if page == 1 and not search:
        try:
            controversial = await db.g_controversial_films(guild_id, min_ratings=3, limit=5)
        except Exception as e:
            import logging
            logging.getLogger("winners").warning("controversial failed: %s", e)
    return templates.TemplateResponse(request, "winners.html", {
        "user": _user,
        "winners": winners,
        "is_admin": _user.get("is_admin", False),
        "search": q,
        "page": page,
        "per_page": per_page,
        "total": total,
        "total_pages": total_pages,
        "controversial": controversial,
    })


@app.post("/winners/{winner_id}/delete")
async def delete_winner_endpoint(
    winner_id: int,
    _user: dict = Depends(require_admin),
):
    """Удалить запись победителя (только админ)."""
    guild_id = get_current_guild_id(_user)
    deleted = await db.g_delete_winner(guild_id, winner_id)
    if not deleted:
        return JSONResponse({"error": "not found"}, status_code=404)
    return RedirectResponse(url="/winners?deleted=1", status_code=303)


@app.post("/api/winners/{winner_id}/rate")
async def api_rate_winner(
    winner_id: int,
    _user: dict = Depends(require_user),
    rating: float = Form(...),
    review: str = Form(""),
):
    """Поставить или обновить оценку победителю.
    Любой залогиненный юзер может оценивать. Один юзер = одна оценка (можно переголосовать).
    При первой оценке победитель автоматически переезжает в /watched.

    Шкала 0.5-5 с шагом 0.5 (5 звёзд с половинками).
    """
    if not db._is_valid_rating(rating):
        return JSONResponse({"error": "rating must be 0.5-5 with 0.5 step"}, status_code=400)

    user_discord_id = _user.get("discord_id", 0)
    if not user_discord_id:
        return JSONResponse({"error": "user not identified"}, status_code=400)

    guild_id = get_current_guild_id(_user)
    success = await db.g_upsert_rating(guild_id, winner_id, user_discord_id, rating, review=review or None)
    if not success:
        return JSONResponse({"error": "failed to save rating"}, status_code=500)

    # Авто-выдача ачивок по триггеру ratings_count
    new_achievements = []
    try:
        new_achievements += await db.g_check_and_grant_auto(guild_id, user_discord_id, "ratings_count")
        new_achievements += await db.g_check_and_grant_auto(guild_id, user_discord_id, "first_rating")
        # v3.10.0: новые рейтинговые триггеры
        new_achievements += await db.g_check_and_grant_auto(guild_id, user_discord_id, "high_ratings_count")
        new_achievements += await db.g_check_and_grant_auto(guild_id, user_discord_id, "perfect_rating_count")
        new_achievements += await db.g_check_and_grant_auto(guild_id, user_discord_id, "top_rater")
    except Exception as e:
        import logging
        logging.getLogger("achievements").warning("auto-grant check failed: %s", e)

    avg, count = await db.g_get_average_rating(guild_id, winner_id)
    return JSONResponse({
        "ok": True,
        "winner_id": winner_id,
        "user_rating": rating,
        "avg_rating": avg,
        "ratings_count": count,
        "new_achievements": new_achievements,
    })


@app.get("/api/winners/{winner_id}/ratings")
async def api_get_ratings(
    winner_id: int,
    _user: dict = Depends(require_user),
):
    """Получить все оценки победителя."""
    guild_id = get_current_guild_id(_user)
    # get_ratings_for_winner - используем alias (он работает с guild_0), нужно сделать g_ версию
    table_r = db._guild.guild_table(guild_id, "ratings")
    async with db._connect() as conn:
        async with conn.execute(
            f"SELECT user_discord_id, rating, created_at, updated_at FROM {table_r} WHERE winner_id = ? ORDER BY created_at",
            (winner_id,)
        ) as cur:
            ratings = await cur.fetchall()
    user_discord_id = _user.get("discord_id", 0)
    user_rating = await db.g_get_user_rating(guild_id, winner_id, user_discord_id) if user_discord_id else None
    avg, count = await db.g_get_average_rating(guild_id, winner_id)
    return JSONResponse({
        "ratings": [
            {"user_id": r[0], "rating": r[1], "created_at": r[2], "updated_at": r[3]}
            for r in ratings
        ],
        "avg_rating": avg,
        "ratings_count": count,
        "user_rating": user_rating,
    })


# === Watched page (для всех залогиненных) ===

@app.get("/watched", response_class=HTMLResponse)
async def watched_page(
    request: Request,
    _user: dict = Depends(require_user),
    q: str = "",
    page: int = 1,
    sort: str = "recent",
):
    guild_id = get_current_guild_id(_user)
    page = max(1, page)
    per_page = 20
    offset = (page - 1) * per_page
    search = q.strip() or None
    user_discord_id = _user.get("discord_id", 0)
    watched = await db.g_list_watched(
        guild_id, limit=per_page, offset=offset, search=search,
        user_discord_id=user_discord_id,
        sort=sort,
    )
    total_count = await db.g_count_watched(guild_id, search)
    total_pages = max(1, (total_count + per_page - 1) // per_page)

    # Предзагрузка постеров из кеша movie_meta (0 запросов к API)
    titles = [w[1] for w in watched]  # w = (id, title, watched_at, rating, avg, count, user_rating, winner_id)
    posters = await db.get_posters_for_titles(titles) if titles else {}

    return templates.TemplateResponse(request, "watched.html", {
        "user": _user,
        "watched": watched,
        "is_admin": _user.get("is_admin", False),
        "search": q,
        "sort": sort,
        "page": page,
        "per_page": per_page,
        "total": total_count,
        "total_pages": total_pages,
        "posters": posters,  # dict {lower_title: poster_url}
    })


@app.post("/api/watched/add")
async def api_add_to_watched(
    _user: dict = Depends(require_user),
    title: str = Form(...),
):
    """Добавить фильм в бэклог вручную (без оценки, без winner).
    Оценку можно поставить позже на странице /winners если создать winner.
    Любой юзер может добавлять.
    """
    title = title.strip()
    if not title:
        return JSONResponse({"error": "title required"}, status_code=400)

    guild_id = get_current_guild_id(_user)
    user_discord_id = _user.get("discord_id", 0)

    # Проверяем дубликат (case-insensitive)
    if await db.g_is_watched(guild_id, title):
        return JSONResponse({"error": "already in backlog"}, status_code=409)

    # Добавляем в бэклог (без оценки)
    added = await db.g_add_watched(guild_id, title, None, user_discord_id)
    if not added:
        return JSONResponse({"error": "failed to add"}, status_code=500)

    # v2.3: Проверка авто-ачивок после добавления в бэклог
    try:
        await db.g_check_and_grant_auto(guild_id, user_discord_id, "watched_count")
    except Exception:
        pass

    return JSONResponse({"ok": True, "title": title})


@app.post("/watched/{watched_id}/delete")
async def delete_watched_endpoint(
    watched_id: int,
    _user: dict = Depends(require_admin),
):
    """Удалить запись из бэклога просмотренного (только админ)."""
    guild_id = get_current_guild_id(_user)
    deleted = await db.g_delete_watched(guild_id, watched_id)
    if not deleted:
        return JSONResponse({"error": "not found"}, status_code=404)
    return RedirectResponse(url="/watched?deleted=1", status_code=303)


@app.post("/api/watched/{watched_id}/edit")
async def api_edit_watched(
    watched_id: int,
    _user: dict = Depends(require_user),
    title: str = Form(""),
    rating: int | None = Form(None),
):
    """Редактировать название фильма в бэклоге.

    Параметр rating оставлен для обратной совместимости со старым JS-кодом,
    но больше не используется — оценки теперь per-user через /api/watched/{id}/rate.
    """
    guild_id = get_current_guild_id(_user)

    if title.strip():
        updated = await db.g_update_watched_title(guild_id, watched_id, title.strip())
        if not updated:
            return JSONResponse({"error": "not found"}, status_code=404)

    return JSONResponse({"ok": True})


@app.post("/api/watched/{watched_id}/rate")
async def api_rate_watched(
    watched_id: int,
    _user: dict = Depends(require_user),
    rating: float = Form(...),
    review: str = Form(""),
):
    """Поставить per-user оценку фильму в бэклоге (0.5-5 с половинками).

    Логика:
      1. Найти title фильма по watched_id.
      2. Найти или создать winner по title (если фильм не был победителем колеса —
         создаётся «виртуальный» unconfirmed winner, чтобы было к чему привязать оценки).
      3. g_upsert_rating — per-user оценка (один юзер = одна оценка, можно переголосовать).
      4. Вернуть avg_rating, ratings_count, user_rating для обновления UI без перезагрузки.
    """
    if not db._is_valid_rating(rating):
        return JSONResponse({"error": "rating must be 0.5-5 with 0.5 step"}, status_code=400)

    user_discord_id = _user.get("discord_id", 0)
    if not user_discord_id:
        return JSONResponse({"error": "user not identified"}, status_code=400)

    guild_id = get_current_guild_id(_user)

    # 1. Найти title по watched_id
    table_w = db._guild.guild_table(guild_id, "watched")
    async with db._connect() as conn:
        async with conn.execute(
            f"SELECT title FROM {table_w} WHERE id = ?", (watched_id,)
        ) as cur:
            row = await cur.fetchone()
    if not row:
        return JSONResponse({"error": "watched not found"}, status_code=404)
    title = row[0]

    # 2. Найти или создать winner по title
    winner_id = await db.g_get_or_create_winner_by_title(guild_id, title)

    # 3. Per-user upsert оценки
    success = await db.g_upsert_rating(guild_id, winner_id, user_discord_id, rating, review=review or None)
    if not success:
        return JSONResponse({"error": "failed to save rating"}, status_code=500)

    # Авто-выдача ачивок по триггеру ratings_count
    new_achievements = []
    try:
        new_achievements += await db.g_check_and_grant_auto(guild_id, user_discord_id, "ratings_count")
        new_achievements += await db.g_check_and_grant_auto(guild_id, user_discord_id, "first_rating")
        # v3.10.0: новые рейтинговые триггеры
        new_achievements += await db.g_check_and_grant_auto(guild_id, user_discord_id, "high_ratings_count")
        new_achievements += await db.g_check_and_grant_auto(guild_id, user_discord_id, "perfect_rating_count")
        new_achievements += await db.g_check_and_grant_auto(guild_id, user_discord_id, "top_rater")
    except Exception as e:
        import logging
        logging.getLogger("achievements").warning("auto-grant check failed: %s", e)
    # 4. Вернуть агрегаты
    avg, count = await db.g_get_average_rating(guild_id, winner_id)
    return JSONResponse({
        "ok": True,
        "watched_id": watched_id,
        "winner_id": winner_id,
        "user_rating": rating,
        "avg_rating": avg,
        "ratings_count": count,
        "new_achievements": new_achievements,
    })


@app.get("/api/movie/poster")
async def api_movie_poster(
    _user: dict = Depends(require_user),
    title: str = "",
):
    """Получить постер фильма по названию.
    Сначала проверяет кеш movie_meta (0 запросов к API).
    Если не найден — делает 1 запрос к Кинопоиску, кеширует на 7 дней.
    Возвращает {poster_url, title, year, rating} или {poster_url: null}.
    """
    title = title.strip()
    if not title:
        return JSONResponse({"poster_url": None})

    # 1. Проверяем кеш (cache-first, без TTL — постеры не протухают)
    posters = await db.get_posters_for_titles([title])
    if title.lower() in posters:
        return JSONResponse({"poster_url": posters[title.lower()]})

    # 2. Нет в кеше — идём в Кинопоиск (1 запрос, сохранится в кеш)
    import kinopoisk as kp
    meta = await kp.lookup_movie(title)
    if meta and meta.get("poster_url"):
        return JSONResponse({
            "poster_url": meta["poster_url"],
            "title": meta.get("title"),
            "year": meta.get("year"),
            "rating": meta.get("vote_average"),
        })

    return JSONResponse({"poster_url": None})


# === Users management (admin only) ===

@app.get("/users", response_class=HTMLResponse)
async def users_page(request: Request, _user: dict = Depends(require_superuser),
                     show_left: bool = False):
    """v3.2: show_left=true — показать также покинувших сервер юзеров."""
    users = await db.list_users(include_left=show_left)
    return templates.TemplateResponse(request, "users.html", {
        "user": _user,
        "users": users,
        "show_left": show_left,
    })


# === Guilds admin page ===

@app.get("/guilds", response_class=HTMLResponse)
async def guilds_page(request: Request, _user: dict = Depends(require_superuser)):
    """Админ-страница управления серверами: approve/reject."""
    import guild as guild_module
    guilds = await guild_module.list_guilds(approved_only=False)
    return templates.TemplateResponse(request, "guilds.html", {
        "user": _user,
        "guilds": guilds,
    })


@app.post("/guilds/{guild_id}/approve")
async def approve_guild_endpoint(
    guild_id: int,
    _user: dict = Depends(require_superuser),
):
    """Одобрить сервер."""
    import guild as guild_module
    await guild_module.approve_guild(guild_id, _user.get("discord_id", 0))
    return RedirectResponse(url="/guilds?saved=1", status_code=303)


@app.post("/guilds/{guild_id}/reject")
async def reject_guild_endpoint(
    guild_id: int,
    _user: dict = Depends(require_superuser),
):
    """Отклонить сервер."""
    import guild as guild_module
    await guild_module.reject_guild(guild_id)
    return RedirectResponse(url="/guilds?saved=1", status_code=303)


@app.post("/guilds/{guild_id}/delete")
async def delete_guild_endpoint(
    guild_id: int,
    _user: dict = Depends(require_superuser),
):
    """Удалить сервер и все его данные (irreversible)."""
    import guild as guild_module
    if guild_id == 0:
        return RedirectResponse(url="/guilds?error=cannot_delete_default", status_code=303)
    await guild_module.drop_guild_tables(guild_id)
    # Удаляем запись из реестра
    async with db._connect() as conn:
        await conn.execute("DELETE FROM guilds WHERE guild_id = ?", (guild_id,))
        await conn.commit()
    return RedirectResponse(url="/guilds?deleted=1", status_code=303)


@app.post("/users/{discord_id}/admin")
async def toggle_admin(
    request: Request,
    discord_id: int,
    _user: dict = Depends(require_superuser),
    role: str = Form("user"),
):
    """Изменить роль юзера. Только superuser (Матка).
    Принимает role='user' (Пчела) или role='junior-admin' (Трутень).
    Superuser нельзя установить или изменить через эту форму — только через env.

    v3.6.1: при отказе set_user_role (env-admin / user не в БД) редиректит на
    /users?error=role_change_failed вместо ?saved=1 — раньше всегда писал «Сохранено»,
    из-за чего баг «Трутень→Пчела не получается» был невидим.
    """
    # Валидация: принимаем только user и junior-admin
    if role not in ('user', 'junior-admin'):
        role = 'user'
    ok = await db.set_user_role(discord_id, role)
    if not ok:
        # Подробности уже в логе db.set_user_role — здесь только UI feedback
        return RedirectResponse(url="/users?error=role_change_failed", status_code=303)
    # v3.10.0 (B3): инвалидировать кеш роли — новый запрос сразу увидит новую роль
    invalidate_role_cache(discord_id)
    return RedirectResponse(url="/users?saved=1", status_code=303)


# === Quotes (страница + API) ===

@app.get("/quotes", response_class=HTMLResponse)
async def quotes_page(
    request: Request,
    _user: dict = Depends(require_user),
    q: str = "",
    page: int = 1,
):
    """Страница цитатника: список, поиск, форма создания, удаление."""
    guild_id = get_current_guild_id(_user)
    page = max(1, page)
    per_page = 20
    offset = (page - 1) * per_page
    search = q.strip() or None
    quotes = await db.g_list_quotes(guild_id, limit=per_page, offset=offset, search=search)
    total = await db.g_count_quotes(guild_id, search)
    total_pages = max(1, (total + per_page - 1) // per_page)
    return templates.TemplateResponse(request, "quotes.html", {
        "user": _user,
        "quotes": quotes,
        "search": q,
        "page": page,
        "per_page": per_page,
        "total": total,
        "total_pages": total_pages,
        "is_admin": _user.get("is_admin", False),
        "current_discord_id": _user.get("discord_id", 0),
    })


@app.post("/api/quotes/import-from-discord")
async def api_import_quotes_from_discord(_user: dict = Depends(require_admin)):
    """Импортировать существующие сообщения из Discord-канала #цитатник в БД.

    Логика:
    - Читаем последние 100 сообщений из channel_quotes_id
    - Пропускаем сообщения от ботов (чтобы не было цикла)
    - Для каждого сообщения:
      - author = display_name автора сообщения в Discord
      - text = содержимое сообщения
      - recorded_by = ID автора сообщения (кто отправил — тот и записал)
      - message_link = ссылка на сообщение
    - Пропускаем дубликаты (по message_link)
    """
    guild_id = get_current_guild_id(_user)

    # ID канала #цитатник из настроек
    quotes_channel_id_str = await db.get_setting("channel_quotes_id")
    if not quotes_channel_id_str or not quotes_channel_id_str.isdigit():
        return JSONResponse({"error": "Канал #цитатник не настроен в /channels"}, status_code=400)

    # Получаем инстанс бота
    import bot as bot_module
    bot_instance = bot_module.get_bot_instance()
    if not bot_instance:
        return JSONResponse({"error": "Бот не запущен"}, status_code=500)

    channel = bot_instance.get_channel(int(quotes_channel_id_str))
    if channel is None:
        return JSONResponse({"error": "Канал не найден ботом"}, status_code=404)

    # Предзагружаем существующие message_links для быстрой дедупликации
    existing_quotes = await db.g_list_quotes(guild_id, limit=500, search=None)
    existing_links = {q[7] for q in existing_quotes if q[7]}  # q[7] = message_link

    imported = 0
    skipped_bot = 0
    skipped_duplicate = 0
    skipped_empty = 0

    try:
        async for message in channel.history(limit=100, oldest_first=True):
            # Пропускаем сообщения ботов (чтобы не было цикла самоповтора)
            if message.author.bot:
                skipped_bot += 1
                continue

            text = message.content.strip()
            if not text:
                skipped_empty += 1
                continue  # пустое сообщение (например, только embed)

            # Ссылка на сообщение
            message_link = f"https://discord.com/channels/{message.guild.id}/{message.channel.id}/{message.id}"

            # Проверяем дубликат по message_link
            if message_link in existing_links:
                skipped_duplicate += 1
                continue

            # author = display_name автора сообщения в Discord
            author_display = message.author.display_name or message.author.name or "Неизвестен"

            # Создаём цитату
            await db.g_add_quote(
                guild_id,
                author=author_display,
                author_user_id=message.author.id,
                text=text,
                recorded_by=message.author.id,
                author_avatar_url=str(message.author.display_avatar.url) if message.author.display_avatar else None,
                message_link=message_link,
            )
            existing_links.add(message_link)
            imported += 1

    except Exception as e:
        import logging
        logging.getLogger("web").error("Quotes import failed: %s", e)
        return JSONResponse({"error": f"Ошибка импорта: {e}"}, status_code=500)

    return JSONResponse({
        "ok": True,
        "imported": imported,
        "skipped_bot": skipped_bot,
        "skipped_duplicate": skipped_duplicate,
        "skipped_empty": skipped_empty,
    })


@app.post("/api/quotes")
async def api_create_quote(
    _user: dict = Depends(require_user),
    author: str = Form(...),
    text: str = Form(...),
    author_user_id: int | None = Form(None),
    message_link: str = Form(""),
):
    """Создать цитату через веб-панель.
    НЕ отправляет в Discord — только сохраняет в БД.
    Для постинга в Discord есть /funword.
    """
    author = author.strip()
    text = text.strip()
    message_link = message_link.strip() or None
    if not author or not text:
        return JSONResponse({"error": "author and text are required"}, status_code=400)

    recorded_by = _user.get("discord_id", 0)
    if not recorded_by:
        return JSONResponse({"error": "user not identified"}, status_code=400)

    # Если есть author_user_id — пробуем достать аватар через бота
    author_avatar_url = None
    if author_user_id:
        try:
            import bot as bot_module
            _, member_info = await bot_module.is_guild_member(author_user_id)
            if member_info and member_info.get("avatar_url"):
                author_avatar_url = member_info["avatar_url"]
        except Exception:
            pass

    guild_id = get_current_guild_id(_user)
    quote_id = await db.g_add_quote(
        guild_id, author, author_user_id, text, recorded_by, author_avatar_url, message_link,
    )
    # v3.10: журнал активности — новая цитата
    try:
        snippet = text if len(text) <= 60 else text[:57] + "…"
        await db.g_log_activity(guild_id, "quote_added", recorded_by,
                                actor_name=_user.get("username") or _user.get("display_name"),
                                target_name=snippet)
    except Exception:
        pass
    # Авто-выдача ачивок по триггеру quotes_count (для записавшего)
    new_achievements = []
    try:
        new_achievements += await db.g_check_and_grant_auto(guild_id, recorded_by, "quotes_count")
        new_achievements += await db.g_check_and_grant_auto(guild_id, recorded_by, "first_quote")
    except Exception as e:
        import logging
        logging.getLogger("achievements").warning("auto-grant check failed: %s", e)
    return JSONResponse({"ok": True, "id": quote_id, "new_achievements": new_achievements})


@app.get("/api/quotes/export")
async def api_export_quotes(_user: dict = Depends(require_user)):
    """Экспортировать ВСЕ цитаты как TXT файл (только текст, без автора)."""
    from fastapi.responses import PlainTextResponse

    guild_id = get_current_guild_id(_user)
    quotes = await db.g_list_quotes(guild_id, limit=10000, offset=0, search=None)

    # Каждая цитата — отдельная строка. Без автора, без метаданных.
    lines = []
    for q in quotes:
        text = q[4]  # q[4] = text
        lines.append(text)

    content = "\n".join(lines)

    return PlainTextResponse(
        content=content,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=quotes.txt"},
    )


@app.delete("/api/quotes/{quote_id}")
async def api_delete_quote(
    quote_id: int,
    _user: dict = Depends(require_user),
):
    """Удалить цитату. Правила:
    - Автор цитаты (recorded_by) может удалить свою
    - Админ может удалить любую
    """
    guild_id = get_current_guild_id(_user)
    quote = await db.g_get_quote(guild_id, quote_id)
    if not quote:
        return JSONResponse({"error": "not found"}, status_code=404)

    # quote tuple: (id, author, author_user_id, author_avatar_url, text, recorded_by, recorded_at, message_link)
    recorded_by = quote[5]
    user_discord_id = _user.get("discord_id", 0)
    is_admin = _user.get("is_admin", False)

    if recorded_by != user_discord_id and not is_admin:
        return JSONResponse({"error": "forbidden: only author or admin can delete"}, status_code=403)

    deleted = await db.g_delete_quote(guild_id, quote_id)
    return JSONResponse({"ok": deleted})


@app.post("/quotes/{quote_id}/delete")
async def delete_quote_endpoint(
    quote_id: int,
    _user: dict = Depends(require_user),
):
    """Удалить цитату через POST-форму (HTML редирект на /quotes)."""
    guild_id = get_current_guild_id(_user)
    quote = await db.g_get_quote(guild_id, quote_id)
    if not quote:
        return RedirectResponse(url="/quotes?error=not_found", status_code=303)

    recorded_by = quote[5]
    user_discord_id = _user.get("discord_id", 0)
    is_admin = _user.get("is_admin", False)

    if recorded_by != user_discord_id and not is_admin:
        return RedirectResponse(url="/quotes?error=forbidden", status_code=303)

    await db.g_delete_quote(guild_id, quote_id)
    return RedirectResponse(url="/quotes?deleted=1", status_code=303)


# === Profile (связь с TG) ===

@app.get("/profile", response_class=HTMLResponse)
async def profile_page(request: Request, _user: dict = Depends(require_user)):
    discord_id = _user.get("discord_id")
    guild_id = get_current_guild_id(_user)
    tg_link = await db.get_tg_link(discord_id) if discord_id else None
    tg_settings = await db.get_user_tg_settings(discord_id) if discord_id else {}
    is_tg_linked = await db.is_tg_linked(discord_id) if discord_id else False
    steam_profile = await db.get_user_steam_profile(discord_id) if discord_id else None
    # Список желаемого (только свой)
    watchlist = []
    if discord_id:
        import guild as guild_module
        # init_guild_tables уже вызывается при on_ready бота
        watchlist = await db.g_list_watchlist(guild_id, discord_id, include_watched=True)
    # v2.3.2: показывать ли Steam-вишлист в публичном профиле
    show_wishlist = await db.get_user_show_wishlist(discord_id) if discord_id else False
    # v3.17.0: ДР юзера — настройка в профиле, витрина в публичном
    my_birthday = await db.get_user_birthday(discord_id) if discord_id else None
    # v3.11: витрина accent-цветов (стили) — перенесена в настройки
    accent_shop = None
    if discord_id:
        try:
            owned = await db.g_cosmetics_owned(guild_id, discord_id, "accent")
            accent_shop = {
                "accents": HONEY_ACCENTS,
                "owned": owned,
                "cost": HONEY_ACCENT_COST,
                "current": request.cookies.get("accent", "amber"),
                "balance": await db.g_honey_balance(guild_id, discord_id),
            }
        except Exception as e:
            import logging
            logging.getLogger("profile").warning("accent shop (settings) failed: %s", e)
    # v3.15.1: магазин рамок переехал с /honey в настройки профиля (секция «Рамки»)
    frames = None
    if discord_id:
        try:
            import honey_economy as he
            frames = await he.he_frames_catalog(guild_id, discord_id)
            # v3.19.0: в каталог магазина добавляются загруженные рамки
            # (файл-оверлеи) — покупка через те же роуты honey, т.к.
            # владение/цены живут в user_cosmetics как у legacy.
            import cosmetics as _cosm
            owned_f = set(frames.get("owned", {}).get("frame", []))
            owned_g = set(frames.get("owned", {}).get("gif_frame", []))
            equipped = frames.get("equipped")
            for entry in await _cosm.catalog_list(guild_id):
                if entry["kind"] == "legacy_css":
                    continue  # уже в frames/gif_frames из словарей
                item = {
                    "key": entry["key"], "name": entry["name"],
                    "cost": entry["cost"],
                    "owned": entry["key"] in owned_f or entry["key"] in owned_g,
                    "equipped": entry["key"] == equipped,
                    "file_url": entry["file_url"],
                    "effects": entry["effects"],
                }
                # animated → в GIF-секцию, static → в обычные
                bucket = (frames["gif_frames"] if entry["kind"] == "animated"
                          else frames["frames"])
                bucket.append(item)
        except Exception as e:
            import logging
            logging.getLogger("profile").warning("frames catalog failed: %s", e)
    return templates.TemplateResponse(request, "profile.html", {
        "user": _user,
        "tg_link": tg_link,
        "tg_settings": tg_settings,
        "is_tg_linked": is_tg_linked,
        "tg_notify_settings": db.TG_NOTIFY_SETTINGS,
        "steam_profile": steam_profile,
        "show_wishlist": show_wishlist,
        "my_birthday": my_birthday,
        "is_santa_enabled": await is_santa_enabled(),
        "watchlist": watchlist,
        "accent_shop": accent_shop,
        "frames": frames,
        # v3.20.4: секция «Внешние API» — реестр scope'ов для чекбоксов
        "api_scopes": api_tokens.SCOPES,
    })


# === Публичный профиль (v1.9.0) ===

@app.get("/u/{discord_id}", response_class=HTMLResponse)
async def public_profile_page(
    request: Request,
    discord_id: int,
    _user: dict = Depends(require_user),
):
    """Публичный профиль пользователя. Виден всем залогиненным юзерам.

    v3.10.0 (A5): валидация discord_id — если вне int64 диапазона, отдаём 404
    вместо OverflowError 500 в db.get_user.
    """
    # v3.10.0 (A5): валидация диапазона
    if discord_id < 0 or discord_id > (2**63 - 1):
        return templates.TemplateResponse(request, "profile_public.html", {
            "user": _user,
            "target": None,
            "not_found": True,
        }, status_code=404)
    target = await db.get_user(discord_id)
    if not target:
        return templates.TemplateResponse(request, "profile_public.html", {
            "user": _user,
            "target": None,
            "not_found": True,
        }, status_code=404)

    guild_id = get_current_guild_id(_user)
    target_discord_id = target[0]
    username = target[1]
    display_name = target[2]
    is_target_admin = bool(target[3])
    avatar_url = target[4]
    top_role = target[6]
    guild_name = target[7]
    last_login_at = target[8]
    target_role = target[9] if len(target) > 9 else 'user'  # role column (v1.9.6)
    target_role_label = db.ROLE_LABELS.get(target_role, 'Пчела')

    # Статистика
    stats = await db.g_get_user_stats(guild_id, target_discord_id)
    # Последние оценки
    recent_ratings = await db.g_get_user_recent_ratings(guild_id, target_discord_id, limit=5)
    # Последние цитаты
    recent_quotes = await db.g_get_user_recent_quotes(guild_id, target_discord_id, limit=5)
    # Достижения (ачивки)
    user_achievements = await db.g_list_user_achievements(guild_id, target_discord_id, active_only=True)

    # Taste match с текущим юзером
    current_discord_id = _user.get("discord_id", 0)
    taste_match = None
    watched_together = 0
    if current_discord_id and current_discord_id != target_discord_id:
        taste_match = await db.g_get_taste_match(guild_id, current_discord_id, target_discord_id)
        watched_together = await db.g_get_watched_together_count(guild_id, current_discord_id, target_discord_id)

    is_self = (current_discord_id == target_discord_id)

    # v2.0: Discord data — статус, игра, войс
    discord_info = None
    voice_stats = None
    voice_co = None
    top_games = None
    try:
        import bot as bot_module
        discord_info = await bot_module.get_member_discord_info(target_discord_id, int(guild_id))
    except Exception:
        pass
    # Voice stats
    try:
        voice_stats = await db.g_get_voice_stats(guild_id, target_discord_id)
        if voice_stats["total_seconds"] > 0:
            voice_co = await db.g_get_voice_co_occurrence(guild_id, target_discord_id, limit=3)
            top_games = await db.g_get_top_games(guild_id, target_discord_id, limit=3)
    except Exception:
        pass

    # v2.0.3: Последние игры + game_compat
    recent_games = None
    game_compat = None
    try:
        recent_games = await db.g_get_user_recent_games(guild_id, target_discord_id, limit=5)
        if current_discord_id and current_discord_id != target_discord_id:
            game_compat = await db.g_get_game_compat(guild_id, current_discord_id, target_discord_id)
    except Exception:
        pass

    # v2.1.0: Steam игры (lazy refresh — кеш на 1 час, потом обновление из Steam API)
    recent_steam_games = None
    steam_profile_check = None
    try:
        steam_profile_check = await db.get_user_steam_profile(target_discord_id)
        if steam_profile_check and steam_profile_check.get("steam_id64"):
            # У юзера привязан Steam-профиль — получаем топ-5 недавно игр
            recent_steam_games = await db.g_get_user_steam_games(
                guild_id, target_discord_id, limit=5
            )
    except Exception as e:
        import logging
        logging.getLogger("steam").warning("Steam games fetch failed for %s: %s",
                                            target_discord_id, e)

    # v2.3: Merged games (Steam приоритет + Discord доп) + pinned achievements
    merged_games = None
    pinned_achievements = None
    try:
        merged_games = await db.g_get_user_games_merged(guild_id, target_discord_id, limit=10)
    except Exception as e:
        import logging
        logging.getLogger("games").warning("Merged games fetch failed for %s: %s", target_discord_id, e)
    try:
        pinned_achievements = await db.g_get_pinned_achievements(guild_id, target_discord_id)
    except Exception:
        pass

    # v2.0.3: Если юзер смотрит свой профиль — отмечаем ачивки как просмотренные
    if is_self and current_discord_id:
        try:
            await db.g_mark_achievements_viewed(current_discord_id)
        except Exception:
            pass

    # v2.3.2: Steam-вишлист (если юзер разрешил показ)
    steam_wishlist = None
    try:
        if steam_profile_check and steam_profile_check.get("steam_id64"):
            show_wl = await db.get_user_show_wishlist(target_discord_id)
            if show_wl:
                import steam as steam_module
                api_key = await steam_module.get_steam_api_key()
                if api_key:
                    wl = await steam_module.get_top_wishlist_games(
                        steam_profile_check["steam_id64"], limit=10
                    )
                    steam_wishlist = wl if wl else []
                    # v3.11: «нормальные» квадратные значки как у «Игр» — из кеша сервера по appid
                    if steam_wishlist:
                        try:
                            icons = await db.g_steam_icons_for_appids(
                                guild_id, [g.get("appid") for g in steam_wishlist])
                            for g in steam_wishlist:
                                ic = icons.get(g.get("appid"))
                                if ic:
                                    g["icon_url"] = ic
                        except Exception as e:
                            import logging
                            logging.getLogger("wishlist").warning("wishlist icons failed: %s", e)
    except Exception as e:
        import logging
        logging.getLogger("wishlist").warning(
            "Wishlist fetch failed for %s: %s", target_discord_id, e
        )

    # v3.11: «Мёд» 🍯 целевого пользователя
    honey = {"balance": 0, "streak": 0}
    try:
        honey["balance"] = await db.g_honey_balance(guild_id, target_discord_id)
        honey["streak"] = await db.g_activity_streak(guild_id, target_discord_id)
    except Exception as e:
        import logging
        logging.getLogger("profile").warning("honey profile failed: %s", e)

    # v3.15.1: уровень пасечника — маленький значок 🐝 в хедере профиля
    honey_level = None
    gift_commission = 0
    try:
        import honey_economy as he
        honey_level = await he.he_level(guild_id, target_discord_id)
        gift_commission = he.HONEY_GIFT_COMMISSION
    except Exception as e:
        import logging
        logging.getLogger("profile").warning("honey level profile failed: %s", e)

    # v3.16.0: надетая рамка аватара цели — косметика за мёд, видна всем.
    # Серверное состояние (honey_user_frame), не кука — см. api_honey_frame_equip.
    # v3.19.0: гард больше не хардкод-список из 5 CSS-рамок — ключ валиден,
    # если он есть в каталоге (legacy FRAMES/GIF_FRAMES или загруженный
    # файл-оверлей). Для файловых рамок отдаём file_url + CSS-эффекты.
    target_frame = None
    target_frame_file = None      # URL оверлея (<img>) загруженной рамки
    target_frame_style = None     # inline CSS эффектов (filter)
    target_frame_pulse = False    # класс пульсации свечения
    try:
        import db as _db
        target_frame = await _db.g_frame_get(guild_id, target_discord_id)
        if target_frame is not None:
            import cosmetics
            entry = await cosmetics.catalog_get(guild_id, target_frame)
            if entry is None:
                target_frame = None  # неизвестный ключ — не рендерим
            elif entry.get("file_url"):
                target_frame_file = entry["file_url"]
                target_frame_style = cosmetics.effect_css(entry["effects"])
                target_frame_pulse = bool(entry["effects"].get("pulse"))
    except Exception as e:
        import logging
        logging.getLogger("profile").warning("frame get profile failed: %s", e)

    # v3.17.0: ДР цели — витрина в публичном профиле («когда у X день рождения»)
    target_birthday = None
    try:
        target_birthday = await db.get_user_birthday(target_discord_id)
        if target_birthday and not db.validate_birthday(target_birthday):
            target_birthday = None  # битая строка в БД — не показываем
    except Exception as e:
        import logging
        logging.getLogger("profile").warning("birthday get profile failed: %s", e)

    # v3.11: «Вам может понравиться» — только на своём профиле
    recommendations = []
    if is_self:
        try:
            recommendations = await db.g_recommend_films(guild_id, target_discord_id, limit=5)
        except Exception as e:
            import logging
            logging.getLogger("profile").warning("recommendations failed: %s", e)

    # v3.11: витрина accent-цветов — только на своём профиле
    accent_shop = None
    if is_self:
        try:
            owned = await db.g_cosmetics_owned(guild_id, target_discord_id, "accent")
            accent_shop = {
                "accents": HONEY_ACCENTS,
                "owned": owned,
                "cost": HONEY_ACCENT_COST,
                "current": request.cookies.get("accent", "amber"),
                "balance": honey["balance"],
            }
        except Exception as e:
            import logging
            logging.getLogger("profile").warning("accent shop failed: %s", e)

    # v3.11: Follow — счётчики подписчиков/подписок и подписан ли текущий юзер
    follow_counts = {"followers": 0, "following": 0}
    is_following = False
    try:
        follow_counts = await db.g_follow_counts(guild_id, target_discord_id)
        viewer_id = _user.get("discord_id", 0)
        if viewer_id and not is_self:
            is_following = await db.g_is_following(guild_id, viewer_id, target_discord_id)
    except Exception as e:
        import logging
        logging.getLogger("profile").warning("follow info failed: %s", e)

    return templates.TemplateResponse(request, "profile_public.html", {
        "user": _user,
        "honey": honey,
        "honey_level": honey_level,
        "target_frame": target_frame,
        "target_frame_file": target_frame_file,
        "target_frame_style": target_frame_style,
        "target_frame_pulse": target_frame_pulse,
        "target_birthday": target_birthday,
        "today_mmdd": datetime.utcnow().strftime("%m-%d"),
        "gift_commission": gift_commission,
        "recommendations": recommendations,
        "target": {
            "discord_id": target_discord_id,
            "username": username,
            "display_name": display_name or username,
            "avatar_url": avatar_url,
            "is_admin": is_target_admin,
            "is_superuser": target_role == 'superuser',
            "role": target_role,
            "role_label": target_role_label,
            "top_role": top_role,
            "guild_name": guild_name,
            "last_login_at": last_login_at,
        },
        "stats": stats,
        "recent_ratings": recent_ratings,
        "recent_quotes": recent_quotes,
        "user_achievements": user_achievements,
        "taste_match": taste_match,
        "watched_together": watched_together,
        "follow_counts": follow_counts,
        "is_following": is_following,
        "accent_shop": accent_shop,
        "is_self": is_self,
        "not_found": False,
        "discord_info": discord_info,
        "voice_stats": voice_stats,
        "voice_co": voice_co,
        "top_games": top_games,
        "recent_games": recent_games,
        "game_compat": game_compat,
        "recent_steam_games": recent_steam_games,
        "has_steam_linked": bool(steam_profile_check and steam_profile_check.get("steam_id64")),
        "merged_games": merged_games,
        "pinned_achievements": pinned_achievements,
        "steam_wishlist": steam_wishlist,
    })


@app.get("/api/winners/{winner_id}/ratings_list")
async def api_get_ratings_list(
    winner_id: int,
    _user: dict = Depends(require_user),
):
    """Список всех оценок победителя (для модалки «кто как оценил»).

    Возвращает [{user_discord_id, username, display_name, avatar_url, rating, updated_at}, ...].
    """
    guild_id = get_current_guild_id(_user)
    ratings = await db.g_get_ratings_for_winner(guild_id, winner_id)
    return JSONResponse({"ratings": ratings, "count": len(ratings)})


# === Комментарии к фильмам (v3.11) ===

@app.get("/api/winners/{winner_id}/comments")
async def api_get_film_comments(winner_id: int, _user: dict = Depends(require_user)):
    guild_id = get_current_guild_id(_user)
    comments = await db.g_list_film_comments(guild_id, winner_id)
    return JSONResponse({
        "comments": comments,
        "count": len(comments),
        "me": _user.get("discord_id", 0),
        "is_admin": _user.get("is_admin", False),
    })


@app.post("/api/winners/{winner_id}/comments")
async def api_add_film_comment(winner_id: int, _user: dict = Depends(require_user),
                               text: str = Form(...)):
    guild_id = get_current_guild_id(_user)
    uid = _user.get("discord_id", 0)
    if not uid:
        return JSONResponse({"error": "no user"}, status_code=400)
    cid = await db.g_add_film_comment(guild_id, winner_id, uid, text)
    if not cid:
        return JSONResponse({"error": "Пустой комментарий."}, status_code=400)
    count = await db.g_count_film_comments(guild_id, winner_id)
    return JSONResponse({"ok": True, "id": cid, "count": count})


@app.post("/api/winners/{winner_id}/comments/{comment_id}/delete")
async def api_delete_film_comment(winner_id: int, comment_id: int,
                                  _user: dict = Depends(require_user)):
    guild_id = get_current_guild_id(_user)
    ok = await db.g_delete_film_comment(
        guild_id, comment_id, _user.get("discord_id", 0), _user.get("is_admin", False))
    count = await db.g_count_film_comments(guild_id, winner_id)
    return JSONResponse({"ok": ok, "count": count}, status_code=200 if ok else 403)


# === Follow API (v3.11) ===

@app.post("/api/follow/{discord_id}")
async def api_follow(discord_id: int, _user: dict = Depends(require_user)):
    """Подписаться на пользователя. Нельзя на себя."""
    guild_id = get_current_guild_id(_user)
    viewer_id = _user.get("discord_id", 0)
    if not viewer_id or viewer_id == discord_id:
        return JSONResponse({"error": "cannot follow self"}, status_code=400)
    await db.g_follow(guild_id, viewer_id, discord_id)
    counts = await db.g_follow_counts(guild_id, discord_id)
    return JSONResponse({"following": True, "followers": counts["followers"]})


@app.post("/api/unfollow/{discord_id}")
async def api_unfollow(discord_id: int, _user: dict = Depends(require_user)):
    """Отписаться от пользователя."""
    guild_id = get_current_guild_id(_user)
    viewer_id = _user.get("discord_id", 0)
    if not viewer_id:
        return JSONResponse({"error": "no user"}, status_code=400)
    await db.g_unfollow(guild_id, viewer_id, discord_id)
    counts = await db.g_follow_counts(guild_id, discord_id)
    return JSONResponse({"following": False, "followers": counts["followers"]})


# === Косметика за «мёд»: accent-цвета (v3.11) ===
# value → человекочитаемое имя. "amber" — дефолт (бесплатно).
HONEY_ACCENTS = {
    "amber": "Янтарь",
    "rose": "Роза",
    "violet": "Фиалка",
    "teal": "Бирюза",
    "lime": "Лайм",
}
HONEY_ACCENT_COST = 150  # мёда за один не-дефолтный акцент (разовая покупка)


@app.post("/api/honey/accent/{accent}")
async def api_set_accent(accent: str, _user: dict = Depends(require_user)):
    """Купить (если ещё не куплен) и применить accent-цвет. amber — бесплатно."""
    if accent not in HONEY_ACCENTS:
        return JSONResponse({"error": "unknown accent"}, status_code=400)
    guild_id = get_current_guild_id(_user)
    uid = _user.get("discord_id", 0)
    if not uid:
        return JSONResponse({"error": "no user"}, status_code=400)
    if accent == "amber":
        data = {"ok": True, "owned": True, "balance": await db.g_honey_balance(guild_id, uid)}
    else:
        data = await db.g_cosmetic_buy(guild_id, uid, "accent", accent, HONEY_ACCENT_COST)
    resp = JSONResponse(data, status_code=200 if data.get("ok") else 402)
    if data.get("ok"):
        # Кука читается клиентским JS (sidebar.html) — httponly выключен намеренно.
        resp.set_cookie("accent", accent, max_age=31536000, samesite="lax")
    return resp


# === Турнир фильмов (bracket, v3.11) ===

def _round_label(n_matches: int) -> str:
    return {1: "Финал", 2: "1/2 финала", 4: "1/4 финала", 8: "1/8 финала"}.get(
        n_matches, f"{n_matches} пар")


@app.get("/tournament", response_class=HTMLResponse)
async def tournament_page(request: Request, _user: dict = Depends(require_user)):
    guild_id = get_current_guild_id(_user)
    uid = _user.get("discord_id", 0)
    tour = await db.g_get_active_tournament(guild_id)
    bracket = []            # [{round, label, is_current, matches:[...]}] — чистая сетка слева направо
    current_matches = []    # матчи текущего раунда (для голосования)
    my_votes = {}           # {match_id: 'left'|'right'} — мои голоса в текущем раунде
    ready = {"ready": 0, "total": 0, "all_ready": False, "me_ready": False}
    if tour:
        import math
        all_matches = await db.g_get_tournament_matches(guild_id, tour["id"])
        by_round: dict[int, list] = {}
        for m in all_matches:
            by_round.setdefault(m["round"], []).append(m)
        r1 = by_round.get(1, [])
        participants = sum((1 if m["left_name"] else 0) + (1 if m["right_name"] else 0) for m in r1)
        total_rounds = max(1, math.ceil(math.log2(participants))) if participants > 1 else 1
        for r in range(1, total_rounds + 1):
            matches = sorted(by_round.get(r, []), key=lambda x: x["slot"])
            n_expected = max(1, len(r1) // (2 ** (r - 1))) if r1 else 1
            if not matches:
                matches = [{"placeholder": True} for _ in range(n_expected)]
            bracket.append({
                "round": r,
                "label": _round_label(n_expected),
                "is_current": (r == tour["current_round"] and tour["status"] != "completed"),
                "matches": matches,
            })
        if tour["status"] != "completed":
            current_matches = sorted(by_round.get(tour["current_round"], []), key=lambda x: x["slot"])
            if uid:
                my_votes = await db.g_tournament_user_votes(guild_id, tour["id"], tour["current_round"], uid)
                ready = await db.g_tournament_ready_status(guild_id, tour["id"], tour["current_round"], uid)
    return templates.TemplateResponse(request, "tournament.html", {
        "user": _user,
        "current_guild_id": guild_id,
        "is_admin": _user.get("is_admin", False),
        "tournament": tour,
        "bracket": bracket,
        "current_matches": current_matches,
        "my_votes": my_votes,
        "ready": ready,
        "active": "tournament",
    })


@app.post("/api/tournament/create")
async def api_tournament_create(
    _user: dict = Depends(require_admin),
    title: str = Form("Турнир фильмов"),
    items: str = Form(...),
):
    """Создать турнир (только админ). items — список фильмов, по одному на строку."""
    guild_id = get_current_guild_id(_user)
    existing = await db.g_get_active_tournament(guild_id)
    if existing:
        return JSONResponse({"error": "already active"}, status_code=400)
    names = [ln.strip() for ln in items.splitlines() if ln.strip()]
    tid = await db.g_create_tournament(guild_id, title.strip() or "Турнир фильмов", names,
                                       _user.get("discord_id", 0))
    if not tid:
        return JSONResponse({"error": "need >= 2 films"}, status_code=400)
    return JSONResponse({"ok": True, "tournament_id": tid})


@app.post("/api/tournament/vote/{match_id}")
async def api_tournament_vote(
    match_id: int,
    _user: dict = Depends(require_user),
    choice: str = Form(...),
):
    guild_id = get_current_guild_id(_user)
    res = await db.g_vote_match(guild_id, match_id, _user.get("discord_id", 0), choice)
    return JSONResponse(res, status_code=200 if res.get("ok") else 400)


async def _tournament_post_champion(winner: str) -> None:
    """Постит чемпиона турнира в Discord-канал анонсов (как колесо). Best-effort."""
    try:
        import bot as bot_module
        bot_instance = bot_module.get_bot_instance()
        cid = await db.get_setting("channel_announce_id")
        if bot_instance and cid and str(cid).isdigit():
            channel = bot_instance.get_channel(int(cid))
            if channel is not None:
                await channel.send(
                    f"🏆 **Победитель кинотурнира:** «{winner}»! "
                    f"Голосованием выбран чемпион — его и смотрим. 🎬🍿"
                )
    except Exception as e:
        import logging
        logging.getLogger("tournament").warning("Discord champion post failed: %s", e)


@app.get("/api/tournament/status")
async def api_tournament_status(_user: dict = Depends(require_user)):
    """Статус активного турнира для синхронизации клиентов (polling)."""
    guild_id = get_current_guild_id(_user)
    tour = await db.g_get_active_tournament(guild_id)
    if not tour:
        return JSONResponse({"active": False})
    uid = _user.get("discord_id", 0)
    st = await db.g_tournament_ready_status(guild_id, tour["id"], tour["current_round"], uid)
    return JSONResponse({
        "active": True,
        "id": tour["id"],
        "status": tour["status"],
        "current_round": tour["current_round"],
        "winner": tour["winner_name"],
        "ready": st["ready"],
        "total": st["total"],
        "all_ready": st["all_ready"],
        "me_ready": st["me_ready"],
    })


@app.post("/api/tournament/ready")
async def api_tournament_ready(_user: dict = Depends(require_user)):
    """Отметить «Готов» к завершению текущего раунда. Если все готовы — раунд закрывается."""
    guild_id = get_current_guild_id(_user)
    uid = _user.get("discord_id", 0)
    tour = await db.g_get_active_tournament(guild_id)
    if not tour:
        return JSONResponse({"error": "no active tournament"}, status_code=400)
    await db.g_tournament_set_ready(guild_id, tour["id"], tour["current_round"], uid)
    res = await db.g_tournament_try_advance(guild_id, tour["id"], force=False)
    if res.get("advanced") and res.get("status") == "completed" and res.get("winner"):
        await _tournament_post_champion(res["winner"])
    st = await db.g_tournament_ready_status(guild_id, tour["id"],
                                            res.get("round", tour["current_round"]), uid)
    return JSONResponse({**res, **st})


@app.post("/api/tournament/unready")
async def api_tournament_unready(_user: dict = Depends(require_user)):
    guild_id = get_current_guild_id(_user)
    uid = _user.get("discord_id", 0)
    tour = await db.g_get_active_tournament(guild_id)
    if not tour:
        return JSONResponse({"error": "no active tournament"}, status_code=400)
    await db.g_tournament_unset_ready(guild_id, tour["id"], tour["current_round"], uid)
    st = await db.g_tournament_ready_status(guild_id, tour["id"], tour["current_round"], uid)
    return JSONResponse({"ok": True, **st})


@app.post("/api/tournament/advance")
async def api_tournament_advance(_user: dict = Depends(require_admin)):
    """Принудительно завершить раунд (админ) — не ждёт готовности всех."""
    guild_id = get_current_guild_id(_user)
    tour = await db.g_get_active_tournament(guild_id)
    if not tour:
        return JSONResponse({"error": "no active tournament"}, status_code=400)
    res = await db.g_tournament_try_advance(guild_id, tour["id"], force=True)
    if res.get("advanced") and res.get("status") == "completed" and res.get("winner"):
        await _tournament_post_champion(res["winner"])
    return JSONResponse(res, status_code=200 if res.get("ok") else 400)


# === Watchlist API ===

@app.post("/api/watchlist/add")
async def api_watchlist_add(
    _user: dict = Depends(require_user),
    title: str = Form(...),
):
    """Добавить фильм в личный список желаемого.
    Проверяет дубликаты по tmdb_id (или по title если tmdb_id нет) среди ВСЕХ юзеров guild.
    """
    title = title.strip()
    if not title:
        return JSONResponse({"error": "title required"}, status_code=400)
    guild_id = get_current_guild_id(_user)
    user_discord_id = _user.get("discord_id", 0)
    if not user_discord_id:
        return JSONResponse({"error": "user not identified"}, status_code=400)
    # init_guild_tables уже вызывается при on_ready бота
    # Ищем метаданные
    import kinopoisk as kp
    meta = await kp.lookup_movie(title)
    name = meta["title"] if meta else title
    tmdb_id = meta["tmdb_id"] if meta else None
    watchlist_id, error = await db.g_add_to_watchlist(guild_id, user_discord_id, name, tmdb_id)
    if error == "already_in_other_watchlist":
        return JSONResponse({
            "error": f"Фильм «{name}» уже кем-то добавлен в список желаемого. Это сюрприз для колеса — нельзя иметь у двух людей сразу.",
            "error_code": "already_in_other_watchlist",
        }, status_code=409)
    if error == "already_yours":
        return JSONResponse({
            "error": f"Фильм «{name}» уже в вашем списке желаемого.",
            "error_code": "already_yours",
        }, status_code=409)
    # v2.3: Проверка авто-ачивок после добавления в вишлист
    try:
        await db.g_check_and_grant_auto(guild_id, user_discord_id, "watchlist_count")
    except Exception:
        pass
    # v3.10: журнал активности — фильм в вишлист
    try:
        await db.g_log_activity(guild_id, "watchlist_added", user_discord_id,
                                actor_name=_user.get("username") or _user.get("display_name"),
                                target_name=name)
    except Exception:
        pass
    return JSONResponse({"ok": True, "id": watchlist_id, "title": name})


@app.delete("/api/watchlist/{watchlist_id}")
async def api_watchlist_delete(
    watchlist_id: int,
    _user: dict = Depends(require_user),
):
    """Удалить фильм из списка желаемого (только владелец)."""
    guild_id = get_current_guild_id(_user)
    user_discord_id = _user.get("discord_id", 0)
    deleted = await db.g_remove_from_watchlist(guild_id, watchlist_id, user_discord_id)
    if not deleted:
        return JSONResponse({"error": "not found or not yours"}, status_code=404)
    return JSONResponse({"ok": True})


@app.post("/api/watchlist/{watchlist_id}/edit")
async def api_watchlist_edit(
    watchlist_id: int,
    _user: dict = Depends(require_user),
    title: str = Form(...),
):
    """Изменить название фильма в списке желаемого (только владелец)."""
    guild_id = get_current_guild_id(_user)
    user_discord_id = _user.get("discord_id", 0)
    updated = await db.g_update_watchlist_title(guild_id, watchlist_id, user_discord_id, title)
    if not updated:
        return JSONResponse({"error": "not found or not yours"}, status_code=404)
    return JSONResponse({"ok": True})


# === TG Notification settings API (v1.7.4) ===

@app.post("/api/profile/tg_settings")
async def api_set_tg_settings(
    _user: dict = Depends(require_user),
    setting_key: str = Form(...),
    value: bool = Form(False),
):
    """Установить одну настройку TG-уведомлений.
    Требует привязки TG (иначе зачем).
    """
    user_discord_id = _user.get("discord_id", 0)
    if not user_discord_id:
        return JSONResponse({"error": "user not identified"}, status_code=400)

    if not await db.is_tg_linked(user_discord_id):
        return JSONResponse({
            "error": "Telegram не привязан. Используйте /linktg в Discord чтобы привязать аккаунт.",
            "error_code": "not_linked",
        }, status_code=400)

    try:
        updated = await db.set_user_tg_setting(user_discord_id, setting_key, value)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)

    return JSONResponse({"ok": updated, "setting_key": setting_key, "value": value})


# v2.3.2: показать/скрыть Steam-вишлист в публичном профиле
# === v3.20.4: Внешние API — управление токенами ===

@app.get("/api/profile/tokens")
async def api_profile_tokens(_user: dict = Depends(require_user)):
    """Список активных токенов юзера (сами токены не отдаются — только суффиксы)."""
    discord_id = _user.get("discord_id", 0)
    if not discord_id:
        return JSONResponse({"error": "user not identified"}, status_code=400)
    await api_tokens.ensure_table()
    tokens = await api_tokens.list_tokens(discord_id)
    return {"ok": True, "tokens": tokens}


@app.post("/api/profile/tokens")
async def api_profile_tokens_create(
    _user: dict = Depends(require_user),
    name: str = Form("Токен"),
    scopes: str = Form("[]"),
):
    """Создать токен. Токен возвращается РОВНО ОДИН РАЗ — хранится хэшем."""
    import json
    discord_id = _user.get("discord_id", 0)
    if not discord_id:
        return JSONResponse({"error": "user not identified"}, status_code=400)
    await api_tokens.ensure_table()
    try:
        scope_list = json.loads(scopes) if scopes else []
    except Exception:
        scope_list = []
    created = await api_tokens.create_token(discord_id, name, scope_list)
    if created is None:
        return JSONResponse(
            {"error": "Достигнут лимит активных токенов (10). Отзовите неиспользуемые."},
            status_code=409)
    _logging.getLogger("web").info(
        "api_token created: user=%s name=%s suffix=%s", discord_id, created["name"], created["suffix"])
    return {"ok": True, "token": created["token"], "id": created["id"]}


@app.post("/api/profile/tokens/revoke")
async def api_profile_tokens_revoke(
    _user: dict = Depends(require_user),
    id: int = Form(...),
):
    """Отозвать свой токен (не чужой — проверка по discord_id)."""
    discord_id = _user.get("discord_id", 0)
    if not discord_id:
        return JSONResponse({"error": "user not identified"}, status_code=400)
    await api_tokens.ensure_table()
    revoked = await api_tokens.revoke_token(discord_id, id)
    if not revoked:
        return JSONResponse({"error": "Токен не найден"}, status_code=404)
    _logging.getLogger("web").info("api_token revoked: user=%s id=%s", discord_id, id)
    return {"ok": True}


@app.post("/api/profile/tokens/reveal")
async def api_profile_tokens_reveal(
    _user: dict = Depends(require_user),
    id: int = Form(...),
):
    """v3.20.5: показать свой токен повторно (обратимая копия, см. api_tokens)."""
    discord_id = _user.get("discord_id", 0)
    if not discord_id:
        return JSONResponse({"error": "user not identified"}, status_code=400)
    await api_tokens.ensure_table()
    token = await api_tokens.reveal_token(discord_id, id)
    if token is None:
        return JSONResponse(
            {"error": "Токен недоступен для показа — перевыпустите его.", "need_reissue": True},
            status_code=404)
    return {"ok": True, "token": token, "id": id}


@app.post("/api/profile/tokens/reissue")
async def api_profile_tokens_reissue(
    _user: dict = Depends(require_user),
    id: int = Form(...),
):
    """v3.20.5: перевыпустить свой токен (старый отзывается, имя/scopes сохраняются)."""
    discord_id = _user.get("discord_id", 0)
    if not discord_id:
        return JSONResponse({"error": "user not identified"}, status_code=400)
    await api_tokens.ensure_table()
    new = await api_tokens.reissue_token(discord_id, id)
    if new is None:
        return JSONResponse({"error": "Токен не найден"}, status_code=404)
    _logging.getLogger("web").info(
        "api_token reissued: user=%s old_id=%s new_id=%s suffix=%s",
        discord_id, id, new["id"], new["suffix"])
    return {"ok": True, "token": new["token"], "id": new["id"]}


@app.post("/api/profile/show_wishlist")
async def api_set_show_wishlist(
    _user: dict = Depends(require_user),
    value: bool = Form(False),
):
    """Переключатель show_wishlist: показывать ли Steam-вишлист в публичном профиле.

    Работает только если у юзера задан Steam-профиль.
    """
    user_discord_id = _user.get("discord_id", 0)
    if not user_discord_id:
        return JSONResponse({"error": "user not identified"}, status_code=400)
    if not await db.is_steam_profile_set(user_discord_id):
        return JSONResponse({
            "error": "Сначала укажите Steam-профиль.",
            "error_code": "no_steam",
        }, status_code=400)
    updated = await db.set_user_show_wishlist(user_discord_id, value)
    return JSONResponse({"ok": updated, "value": value})


@app.post("/api/profile/birthday")
async def api_set_birthday(
    _user: dict = Depends(require_user),
    value: str = Form(""),
):
    """v3.17.0: установить ('MM-DD') или убрать (пустая строка) свой ДР.

    Год не храним — приватность. Валидация длины месяца в db.validate_birthday.
    """
    user_discord_id = _user.get("discord_id", 0)
    if not user_discord_id:
        return JSONResponse({"error": "user not identified"}, status_code=400)
    value = (value or "").strip()
    if not value:
        await db.set_user_birthday(user_discord_id, None)
        return JSONResponse({"ok": True, "birthday": None})
    normalized = db.validate_birthday(value)
    if not normalized:
        return JSONResponse({"error": "invalid", "hint": "Формат: MM-DD (например 03-14)"}, status_code=400)
    await db.set_user_birthday(user_discord_id, normalized)
    return JSONResponse({"ok": True, "birthday": normalized})


# === Календарь дней рождения (v3.17.0) ===

@app.get("/birthdays", response_class=HTMLResponse)
async def birthdays_page(request: Request, _user: dict = Depends(require_user)):
    """Календарь ДР гильдии. Попасть — кнопка 🎂 на дашборде (не из меню).

    Группировка по месяцам, ближайший сверху; у юзеров с ДР сегодня — плашка
    «сегодня 🎂» и подсветка подарить мёд без комиссии.
    """
    guild_id = get_current_guild_id(_user)
    people = await db.list_guild_birthdays(guild_id)

    # «Сегодня» считаем в UTC — как и весь остальной код дат панели
    today = datetime.utcnow().date()
    today_mmdd = f"{today.month:02d}-{today.day:02d}"

    # Сортировка «от сегодня»: у кого ДР ближе — выше (переход через год ок)
    from datetime import date as _date_cls

    def days_until(b: dict) -> int:
        try:
            this_year = _date_cls(today.year, b["month"], min(b["day"], 28 if b["month"] == 2 and not (today.year % 4 == 0) else 29))
        except ValueError:
            this_year = _date_cls(today.year, b["month"], 28)
        if this_year < today:
            try:
                next_y = _date_cls(today.year + 1, b["month"], min(b["day"], 28 if b["month"] == 2 else 29))
            except ValueError:
                next_y = _date_cls(today.year + 1, b["month"], 28)
            return (next_y - today).days
        return (this_year - today).days

    for b in people:
        b["days_until"] = days_until(b)
        b["is_today"] = b["birthday"] == today_mmdd
    people.sort(key=lambda b: (b["days_until"], b["display_name"].lower()))

    months: dict[int, list] = {}
    for b in people:
        months.setdefault(b["month"], []).append(b)

    return templates.TemplateResponse(request, "birthdays.html", {
        "user": _user,
        "people": people,
        "months": months,
        "today_mmdd": today_mmdd,
        "month_names": db.MONTH_NAMES_RU,
        "today_any": any(b["is_today"] for b in people),
        "active": "dashboard",
    })


@app.post("/api/profile/steam")
async def api_set_steam_profile(
    _user: dict = Depends(require_user),
    steam_profile_url: str = Form(...),
):
    """Сохранить Steam-профиль юзера.
    Валидирует через Steam API, сохраняет steam_id64, persona, avatar в users.
    """
    user_discord_id = _user.get("discord_id", 0)
    if not user_discord_id:
        return JSONResponse({"error": "user not identified"}, status_code=400)

    import steam
    validation = await steam.validate_steam_profile(steam_profile_url.strip())
    if not validation["valid"]:
        return JSONResponse({
            "error": validation["error"] or "Steam-профиль невалиден.",
            "error_code": "invalid_steam_profile",
        }, status_code=400)

    await db.set_user_steam_profile(
        user_discord_id,
        validation["steam_profile_url"],
        validation["steam_id64"],
        validation["steam_persona"],
        validation["steam_avatar_url"],
    )

    # v3.10: журнал активности — Steam привязан
    try:
        guild_id = get_current_guild_id(_user)
        await db.g_log_activity(guild_id, "steam_linked", user_discord_id,
                                actor_name=_user.get("username") or _user.get("display_name"),
                                target_name=validation["steam_persona"])
    except Exception:
        pass

    return JSONResponse({
        "ok": True,
        "steam_persona": validation["steam_persona"],
        "steam_avatar_url": validation["steam_avatar_url"],
        "steam_profile_url": validation["steam_profile_url"],
        "wishlist_public": validation["wishlist_public"],
    })


@app.delete("/api/profile/steam")
async def api_delete_steam_profile(_user: dict = Depends(require_user)):
    """Очистить Steam-профиль юзера."""
    user_discord_id = _user.get("discord_id", 0)
    if not user_discord_id:
        return JSONResponse({"error": "user not identified"}, status_code=400)
    await db.set_user_steam_profile(user_discord_id, None, None, None, None)
    return JSONResponse({"ok": True})


# === Wheel (собственное колесо в панели) ===

# v2.3.3: santa и achievements роуты вынесены в отдельные модули
import santa_routes
import achievements_routes
import modrinth_routes
# v3.20.0: ChaosLedger ОТКЛЮЧЁН по решению владельца (мёд начисляется в
# панели — «Мёд»; Minecraft-модуль не используется). Роутеры /ledger,
# /api/ledger/* и /ws/chaosledger больше не монтируются; cog и пункт
# сайдбара сняты. Файлы cl_*.py оставлены в репо — если модуль вернут,
# достаточно вернуть 4 строки монтирования + cog + пункт сайдбара.
# import cl_routes
# import cl_ws  # v3.14.0: WebSocket reverse-tunnel server (мод → бот)
app.include_router(santa_routes.router)
app.include_router(achievements_routes.router)
app.include_router(modrinth_routes.router)
# app.include_router(cl_routes.router)
# app.include_router(cl_ws.router)  # /ws/chaosledger

