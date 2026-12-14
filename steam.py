"""Steam Web API клиент для модуля Тайный Санта.

Парсит ссылку на профиль Steam → достаёт steam64 ID → получает инфо профиля + wishlist.

Steam API key: https://steamcommunity.com/dev/apikey
Документация: https://partner.steamgames.com/doc/webapi
"""
from __future__ import annotations

import logging
import re
from typing import Optional

import httpx

import crypto
import db
from config import settings

log = logging.getLogger("steam")

STEAM_API_BASE = "https://api.steampowered.com"
STEAM_STORE_BASE = "https://store.steampowered.com/api"

# v3.0.3: suppress «Steam wishlist for X is private» log spam —
# log INFO only the FIRST time we see a given steam_id64 fail,
# then DEBUG for subsequent occurrences (per process lifetime).
# Browser auto-refresh / pre-fetch of /u/{id} can hit this every 30s
# which was filling the logs with hundreds of identical entries.
_private_wishlist_already_logged: set[str] = set()


async def get_steam_api_key() -> str | None:
    """Получить Steam API key из БД (зашифрован) или из env."""
    raw = await db.get_setting("steam_api_key")
    if raw:
        return crypto.decrypt(raw)
    return getattr(settings, "steam_api_key", None) or None


def parse_steam_profile_url(url: str) -> tuple[str | None, str | None]:
    """Парсит ссылку на профиль Steam. Возвращает (тип, значение).

    Поддерживаемые форматы:
    - https://steamcommunity.com/profiles/76561198012345678 → ('id64', '76561198012345678')
    - https://steamcommunity.com/id/vinylrus → ('vanity', 'vinylrus')
    - 76561198012345678 → ('id64', '76561198012345678')
    - vinylrus → ('vanity', 'vinylrus')

    Возвращает (None, None) если не распознано.
    """
    if not url:
        return None, None
    url = url.strip()

    # Прямой steam64 ID (17-значное число, начинается с 765611)
    if re.match(r"^765611\d{11}$", url):
        return ("id64", url)

    # vanity name (только буквы/цифры/дефисы, не длиннее 32)
    if re.match(r"^[a-zA-Z0-9_-]{3,32}$", url) and "/" not in url:
        return ("vanity", url)

    # URL с /profiles/
    m = re.search(r"steamcommunity\.com/profiles/(\d+)", url)
    if m:
        return ("id64", m.group(1))

    # URL с /id/
    m = re.search(r"steamcommunity\.com/id/([a-zA-Z0-9_-]+)", url)
    if m:
        return ("vanity", m.group(1))

    return None, None


async def resolve_vanity_to_id64(vanity_name: str, api_key: str) -> str | None:
    """Преобразовать vanity name в steam64 ID через Steam API.
    Возвращает steam64 ID или None если не найден.
    """
    url = f"{STEAM_API_BASE}/ISteamUser/ResolveVanityURL/v1/"
    params = {"key": api_key, "vanityurl": vanity_name}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(url, params=params)
        if r.status_code != 200:
            log.warning("Steam ResolveVanityURL HTTP %s: %s", r.status_code, r.text[:200])
            return None
        data = r.json()
        if data.get("response", {}).get("success") != 1:
            log.info("Steam vanity '%s' not resolved: %s", vanity_name, data.get("response", {}).get("message"))
            return None
        return data["response"].get("steamid")
    except Exception as e:
        log.warning("Steam ResolveVanityURL failed: %s", e)
        return None


async def get_player_summaries(steam_id64: str, api_key: str) -> dict | None:
    """Получить инфо о профиле через Steam API.
    Возвращает dict: {steamid, personaname, avatar, avatarmedium, avatarfull, profileurl, communityvisibilitystate}
    или None если не найден.

    communityvisibilitystate: 1 = приватный, 3 = публичный.
    """
    url = f"{STEAM_API_BASE}/ISteamUser/GetPlayerSummaries/v2/"
    params = {"key": api_key, "steamids": steam_id64}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(url, params=params)
        if r.status_code != 200:
            log.warning("Steam GetPlayerSummaries HTTP %s: %s", r.status_code, r.text[:200])
            return None
        data = r.json()
        players = data.get("response", {}).get("players", [])
        if not players:
            return None
        p = players[0]
        return {
            "steamid": p.get("steamid"),
            "personaname": p.get("personaname"),
            "avatar": p.get("avatar"),
            "avatarmedium": p.get("avatarmedium"),
            "avatarfull": p.get("avatarfull"),
            "profileurl": p.get("profileurl"),
            "communityvisibilitystate": p.get("communityvisibilitystate", 1),
            "is_public": p.get("communityvisibilitystate") == 3,
        }
    except Exception as e:
        log.warning("Steam GetPlayerSummaries failed: %s", e)
        return None


# v2.1.0: Новые функции для трекинга игр пользователя

async def get_recently_played_games(steam_id64: str, api_key: str, count: int = 10) -> list[dict] | None:
    """Получить последние сыгранные игры пользователя (за последние 2 недели).

    Endpoint: IPlayerService/GetRecentlyPlayedGames/v1/
    Требует публичный профиль (communityvisibilitystate=3).

    Возвращает список dict'ов (имена полей с _min суффиксом, чтобы совпадать с кешем в БД):
    - appid: int — Steam app ID
    - name: str — название игры
    - playtime_2weeks_min: int — минуты за последние 2 недели
    - playtime_forever_min: int — общее время в минутах
    - img_icon_url: str — hash иконки (для построения URL Steam CDN)
    - img_logo_url: str — hash логотипа
    - icon_url: str — готовый URL иконки (построен из img_icon_url)
    - logo_url: str — готовый URL логотипа

    Возвращает None если профиль приватный или нет данных.
    Возвращает [] если профиль публичный, но юзер ничего не играл за 2 недели.
    """
    url = f"{STEAM_API_BASE}/IPlayerService/GetRecentlyPlayedGames/v1/"
    params = {"key": api_key, "steamid": steam_id64, "count": count}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(url, params=params)
        if r.status_code != 200:
            log.warning("Steam GetRecentlyPlayedGames HTTP %s: %s", r.status_code, r.text[:200])
            return None
        data = r.json().get("response", {})
        if data.get("total_count", 0) == 0:
            return []
        games = data.get("games", [])
        result = []
        for g in games:
            icon_hash = g.get("img_icon_url", "")
            logo_hash = g.get("img_logo_url", "")
            result.append({
                "appid": g.get("appid"),
                "name": g.get("name", "Unknown"),
                "playtime_2weeks_min": g.get("playtime_2weeks", 0),
                "playtime_forever_min": g.get("playtime_forever", 0),
                "rtime_last_played": g.get("rtime_last_played", 0),
                "img_icon_url": icon_hash,
                "img_logo_url": logo_hash,
                "icon_url": f"https://media.steampowered.com/steamcommunity/public/images/apps/{g['appid']}/{icon_hash}.jpg" if icon_hash else None,
                "logo_url": f"https://media.steampowered.com/steamcommunity/public/images/apps/{g['appid']}/{logo_hash}.jpg" if logo_hash else None,
            })
        return result
    except Exception as e:
        log.warning("Steam GetRecentlyPlayedGames failed: %s", e)
        return None


async def get_owned_games(steam_id64: str, api_key: str, include_appinfo: bool = True, include_free_games: bool = True) -> list[dict] | None:
    """Получить полную библиотеку игр пользователя (со временем игры).

    Endpoint: IPlayerService/GetOwnedGames/v1/
    Требует публичный профиль.

    Возвращает список dict'ов (имена полей с _min суффиксом, чтобы совпадать с кешем в БД):
    - appid: int
    - name: str (только если include_appinfo=True)
    - playtime_forever_min: int — минуты за всё время
    - playtime_2weeks_min: int — минуты за последние 2 недели (есть не всегда)
    - img_icon_url: str — hash для построения URL иконки
    - icon_url: str — готовый URL

    Возвращает None если профиль приватный или нет данных.
    Возвращает [] если профиль публичный, но юзер не имеет игр.
    """
    url = f"{STEAM_API_BASE}/IPlayerService/GetOwnedGames/v1/"
    params = {
        "key": api_key,
        "steamid": steam_id64,
        "include_appinfo": "true" if include_appinfo else "false",
        "include_played_free_games": "true" if include_free_games else "false",
    }
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.get(url, params=params)
        if r.status_code != 200:
            log.warning("Steam GetOwnedGames HTTP %s: %s", r.status_code, r.text[:200])
            return None
        data = r.json().get("response", {})
        if data.get("game_count", 0) == 0:
            return []
        games = data.get("games", [])
        result = []
        for g in games:
            icon_hash = g.get("img_icon_url", "")
            appid = g.get("appid")
            result.append({
                "appid": appid,
                "name": g.get("name", "Unknown"),
                "playtime_forever_min": g.get("playtime_forever", 0),
                "playtime_2weeks_min": g.get("playtime_2weeks", 0),
                "rtime_last_played": g.get("rtime_last_played", 0),
                "img_icon_url": icon_hash,
                "icon_url": f"https://media.steampowered.com/steamcommunity/public/images/apps/{appid}/{icon_hash}.jpg" if icon_hash and appid else None,
            })
        # Сортируем по убыванию playtime_forever — топ игр первыми
        result.sort(key=lambda x: x.get("playtime_forever_min", 0), reverse=True)
        return result
    except Exception as e:
        log.warning("Steam GetOwnedGames failed: %s", e)
        return None


async def get_app_details(appid: int) -> dict | None:
    """Получить метаданные игры из Steam Store API.

    Endpoint: https://store.steampowered.com/api/appdetails?appids={appid}
    Не требует API key — публичный.

    Возвращает dict с полями:
    - success: bool
    - name: str
    - type: str ('game' | 'dlc' | 'demo' | 'mod' | ...)
    - categories: list[dict] — каждая {'id': int, 'description': str}
      нас интересуют категории с description:
      'Single-player', 'Multi-player', 'Co-op', 'Cross-Platform Multiplayer',
      'Online Co-op', 'PvP', 'LAN PvP', 'Shared/Split Screen PvP', etc.
    - genres: list[dict]
    - capsule_image: str — URL капсулы (можно для preview)

    Возвращает None при ошибке/таймауте.
    """
    if not appid:
        return None
    url = f"{STEAM_STORE_BASE}/appdetails"
    params = {"appids": str(appid), "l": "english"}  # english чтобы categories были стандартные
    try:
        headers = {"User-Agent": "Mozilla/5.0 (compatible; DeeBeelkinBot/1.0)"}
        async with httpx.AsyncClient(timeout=10.0, headers=headers) as client:
            r = await client.get(url, params=params)
        if r.status_code != 200:
            log.warning("Steam appdetails HTTP %s for appid %s", r.status_code, appid)
            return None
        data = r.json()
        if not isinstance(data, dict) or str(appid) not in data:
            return None
        entry = data[str(appid)]
        if not entry.get("success"):
            return None
        return entry.get("data", {})
    except Exception as e:
        log.warning("Steam appdetails failed for appid %s: %s", appid, e)
        return None


async def get_app_review_ru(appid: int) -> str | None:
    """v3.20.3: отзыв на РУССКОМ языке из Steam appreviews.

    Endpoint: /appreviews/{appid}?json=1&language=russian&num_per_page=5
    (публичный, ключа не требует). Берём самый «полезный» (top rated)
    отзыв с русским текстом; чистим переносы. None — если русских
    отзывов нет или Steam недоступен.
    """
    if not appid:
        return None
    url = f"https://store.steampowered.com/appreviews/{int(appid)}"
    params = {"json": "1", "language": "russian", "num_per_page": "5",
              "filter": "recent"}
    try:
        headers = {"User-Agent": "Mozilla/5.0 (compatible; DeeBeelkinBot/1.0)"}
        async with httpx.AsyncClient(timeout=10.0, headers=headers) as client:
            r = await client.get(url, params=params)
        if r.status_code != 200:
            log.warning("Steam appreviews HTTP %s for appid %s", r.status_code, appid)
            return None
        data = r.json()
        if not data.get("success"):
            return None
        for rev in (data.get("reviews") or []):
            text = (rev.get("review") or "").strip()
            # только осмысленный русский отзыв (не пара смайликов)
            if len(text) >= 80 and re.search(r"[а-яА-ЯёЁ]", text):
                return " ".join(text.split())
        return None
    except Exception as e:
        log.warning("Steam appreviews failed for appid %s: %s", appid, e)
        return None


# Кэш для is_multiplayer_game (appid → bool), чтобы не дёргать API каждый раз
_APP_MULTIPLAYER_CACHE: dict[int, tuple[bool, float]] = {}
_APP_CACHE_TTL = 7 * 24 * 3600  # 7 дней — категории редко меняются


async def is_multiplayer_game(appid: int) -> bool | None:
    """Проверить, является ли игра мультиплеерной.

    Возвращает True если в категориях есть 'Multi-player' или любой вид Co-op/PvP.
    Возвращает False если только Single-player или других solo-категорий.
    Возвращает None если метаданные недоступны (ошибка API, неизвестная игра и т.д.)

    Кэширует результат на 7 дней.
    """
    import time as _time
    if not appid:
        return None
    now = _time.time()
    cached = _APP_MULTIPLAYER_CACHE.get(appid)
    if cached and (now - cached[1]) < _APP_CACHE_TTL:
        return cached[0]
    details = await get_app_details(appid)
    if details is None:
        return None
    categories = details.get("categories", []) or []
    cat_descriptions = {c.get("description", "").lower() for c in categories if isinstance(c, dict)}
    # Категории которые говорят «это multiplayer»
    multi_keywords = {
        "multi-player", "cross-platform multiplayer",
        "online co-op", "lan co-op", "co-op",
        "pvp", "lan pvp", "shared/split screen pvp",
        "shared/split screen co-op",
        "online pvp",
    }
    is_mp = bool(cat_descriptions & multi_keywords)
    _APP_MULTIPLAYER_CACHE[appid] = (is_mp, now)
    return is_mp


# v3.11: кеш названий/капсул игр вишлиста (appid → (name, release, ts))
_WISHLIST_APP_CACHE: dict[int, tuple[str, str, float]] = {}
_WISHLIST_APP_TTL = 24 * 3600


def _capsule_url(appid: int) -> str:
    """URL капсулы игры по appid (без обращения к API)."""
    return f"https://cdn.cloudflare.steamstatic.com/steam/apps/{appid}/capsule_231x87.jpg"


async def get_wishlist(steam_id64: str, limit: int = 12) -> list[dict] | None:
    """Получить wishlist игр Steam-профиля.

    v3.11: старый endpoint store.steampowered.com/api/wishlist/... Steam ЗАДЕПРЕКЕЙТИЛ
    (отдаёт пусто/404). Используем официальный публичный Web API:
      https://api.steampowered.com/IWishlistService/GetWishlist/v1/?steamid=...
    Он возвращает только appid + priority, поэтому названия/дату добираем через
    appdetails (с суточным кешем), капсулу строим по appid.

    Возвращает list[{appid, name, capsule, release_date, review_percent, review_total}]
    или None (приватный/ошибка), [] если пусто.
    """
    import time as _time
    url = f"{STEAM_API_BASE}/IWishlistService/GetWishlist/v1/"
    try:
        headers = {"User-Agent": "Mozilla/5.0 (compatible; DeeBeelkinBot/1.0)",
                   "Accept": "application/json"}
        async with httpx.AsyncClient(timeout=15.0, headers=headers) as client:
            r = await client.get(url, params={"steamid": steam_id64})
        if r.status_code in (401, 403):
            if steam_id64 not in _private_wishlist_already_logged:
                log.info("Steam wishlist for %s is private (HTTP %s)", steam_id64, r.status_code)
                _private_wishlist_already_logged.add(steam_id64)
            return None
        if r.status_code != 200:
            log.warning("Steam wishlist HTTP %s: %s", r.status_code, r.text[:200])
            return None
        data = r.json()
        items = ((data or {}).get("response") or {}).get("items") or []
        if not items:
            return []
        # priority: 0 = верх списка; при равенстве — позже добавленные выше
        items.sort(key=lambda it: (it.get("priority", 10 ** 9),
                                   -int(it.get("date_added", 0) or 0)))
        now = _time.time()
        games = []
        for it in items[:limit]:
            try:
                appid = int(it.get("appid"))
            except (TypeError, ValueError):
                continue
            cached = _WISHLIST_APP_CACHE.get(appid)
            if cached and (now - cached[2]) < _WISHLIST_APP_TTL:
                name, release = cached[0], cached[1]
            else:
                details = await get_app_details(appid)
                name = (details or {}).get("name") or f"App {appid}"
                rd = (details or {}).get("release_date") or {}
                release = rd.get("date", "") if isinstance(rd, dict) else ""
                _WISHLIST_APP_CACHE[appid] = (name, release, now)
            games.append({
                "appid": appid,
                "name": name,
                "capsule": _capsule_url(appid),
                "review_desc": "",
                "review_total": 0,
                "review_percent": 0,
                "type": "",
                "release_date": release,
                "subtitle": "",
            })
        return games
    except Exception as e:
        log.warning("Steam get_wishlist failed for %s: %s", steam_id64, e)
        return None


async def validate_steam_profile(profile_url_or_id: str) -> dict:
    """Полная валидация Steam-профиля.
    Возвращает dict с полями:
    - valid: bool
    - error: str | None (сообщение об ошибке если invalid)
    - steam_id64: str | None
    - steam_persona: str | None
    - steam_avatar_url: str | None
    - steam_profile_url: str | None
    - is_public: bool (профиль публичный?)
    - wishlist_public: bool | None (None если не удалось проверить)
    """
    result = {
        "valid": False, "error": None,
        "steam_id64": None, "steam_persona": None,
        "steam_avatar_url": None, "steam_profile_url": None,
        "is_public": False, "wishlist_public": None,
    }

    # Парсим URL
    profile_type, value = parse_steam_profile_url(profile_url_or_id)
    if not profile_type:
        result["error"] = "Не удалось распознать ссылку. Поддерживаются форматы: steamcommunity.com/profiles/7656... или steamcommunity.com/id/username или просто steam64 ID."
        return result

    # Получаем API key
    api_key = await get_steam_api_key()
    if not api_key:
        result["error"] = "Steam API key не задан. Попросите админа добавить его в /tokens."
        return result

    # Если vanity — резолвим в steam64
    if profile_type == "vanity":
        steam_id64 = await resolve_vanity_to_id64(value, api_key)
        if not steam_id64:
            result["error"] = f"Имя '{value}' не найдено в Steam. Проверьте правильность."
            return result
    else:
        steam_id64 = value

    result["steam_id64"] = steam_id64

    # Получаем инфо профиля
    summary = await get_player_summaries(steam_id64, api_key)
    if not summary:
        result["error"] = "Профиль не найден. Возможно, steam64 ID неверный."
        return result

    result["steam_persona"] = summary.get("personaname")
    result["steam_avatar_url"] = summary.get("avatarfull") or summary.get("avatarmedium") or summary.get("avatar")
    result["steam_profile_url"] = summary.get("profileurl") or f"https://steamcommunity.com/profiles/{steam_id64}"
    result["is_public"] = summary.get("is_public", False)

    if not result["is_public"]:
        result["error"] = "Профиль приватный. Сделайте профиль публичным (Steam → Настройки → Приватность), чтобы санта мог увидеть ваш вишлист."
        return result

    # Проверяем wishlist
    wishlist = await get_wishlist(steam_id64)
    if wishlist is None:
        result["wishlist_public"] = False
        # Не блокируем — профиль публичный, но вишлист может быть скрыт отдельно
        result["valid"] = True
        result["error"] = None  # профиль валиден, но вишлист недоступен
        return result

    result["wishlist_public"] = True
    result["valid"] = True
    return result


async def get_top_wishlist_games(steam_id64: str, limit: int = 10) -> list[dict]:
    """Получить топ N игр из вишлиста (по количеству отзывов = популярность).
    Возвращает список: [{appid, name, ...}] или пустой список.
    """
    wishlist = await get_wishlist(steam_id64)
    if not wishlist:
        return []
    return wishlist[:limit]
