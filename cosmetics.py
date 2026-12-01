"""Модуль косметики-рамок v3.19.0 — загружаемые рамки-оверлеи как ДАННЫЕ.

Раньше рамки жили хардкодом: словари FRAMES/GIF_FRAMES + вручную
подогнанный CSS в style.css. Добавить рамку = задача программиста.

Теперь рамка = файл-картинка (PNG/WebP/APNG/SVG) + метаданные,
загруженные Маткой через админку. Косметика выделена в отдельный
изолированный модуль (идея §8): каталог, загрузка, эффекты и удаление
живут здесь; экономика мёда (g_honey_*/g_cosmetic_* в db.py) и
legacy-CSS-рамки (FRAMES/GIF_FRAMES) переиспользуются как есть.

Хранилище каталога — guild-таблица `honey_frame_catalog`, файлы —
/data/frames/{guild}_{key}.{ext} (паттерн avatar_cache: родитель
DATABASE_PATH). Раздача — роут в cosmetics_routes.py.

Legacy-сосуществование (идея §9, рекомендация): 5 CSS-рамок остаются
как есть; каталог умеет kind='legacy_css' для них, новые — 'static' /
'animated' (файл-оверлей <img> + CSS-слой эффектов).
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path

import aiosqlite

import db
import guild as _guild
from config import settings

log = logging.getLogger("cosmetics")

# ============================================================
# Константы
# ============================================================

# Лимиты загрузки (идея §9: валидация)
MAX_FILE_BYTES = 2 * 1024 * 1024          # 2 MB — оверлей с альфой хватит
ALLOWED_MIME = {
    "image/png":        ("png",  "static"),    # PNG-статика
    "image/webp":       ("webp", "animated"),  # WebP — анимация детектится PIL
    "image/apng":       ("apng", "animated"),  # APNG (mime от расширения)
    "image/svg+xml":    ("svg",  "static"),     # SVG (без скриптов)
}
# Расширения-алиасы для mime-сноба (бразуеры шлют как умеют)
EXT_TO_MIME = {
    ".png": "image/png", ".apng": "image/apng",
    ".webp": "image/webp", ".svg": "image/svg+xml",
}

# Эффекты (идея §6): глоу/подкраска/пульсация — параметры админа
EFFECT_DEFAULTS = {
    "glow_color": "",      # hex ('#FFD700') или пусто — без глоу
    "glow_strength": 0,    # 0..10 (пиксели размытия drop-shadow)
    "hue_shift": 0,        # градусы hue-rotate (-360..360)
    "pulse": False,        # пульсация свечения (prefers-reduced-motion выключит)
}
KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")   # ключ рамки: a-z0-9_ до 32

# Ленивая миграция каталога (паттерн ensure_bee_v318)
_catalog_ready: set[int] = set()

TABLE = "honey_frame_catalog"
TABLE_COLUMNS = """
    key TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'static',      -- static | animated | legacy_css
    file_ext TEXT,                            -- png/webp/apng/svg (NULL у legacy)
    cost INTEGER NOT NULL DEFAULT 100,
    effects TEXT NOT NULL DEFAULT '{}',      -- JSON: glow/hue/pulse
    enabled INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER,
    created_at TEXT NOT NULL
"""


def frames_dir() -> Path:
    """Папка файлов-оверлеев: родитель DATABASE_PATH (как avatar_cache)."""
    p = Path(settings.database_path).parent / "frames"
    p.mkdir(parents=True, exist_ok=True)
    return p


def frame_file_path(guild_id: int, key: str, ext: str | None) -> Path | None:
    return frames_dir() / f"{int(guild_id)}_{key}.{ext}" if ext else None


def frame_file_url(guild_id: int, key: str, ext: str | None) -> str | None:
    """URL раздачи: /frames/{guild}_{key}.{ext} (роут в cosmetics_routes)."""
    return f"/frames/{int(guild_id)}_{key}.{ext}" if ext else None


def normalize_effects(raw: dict | str | None) -> dict:
    """Валидация и нормализация эффектов к whitelist-полям."""
    if raw is None:
        return dict(EFFECT_DEFAULTS)
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else {}
        except ValueError:
            return dict(EFFECT_DEFAULTS)
    if not isinstance(raw, dict):
        return dict(EFFECT_DEFAULTS)
    out = dict(EFFECT_DEFAULTS)
    gc = str(raw.get("glow_color") or "").strip()
    if re.fullmatch(r"#[0-9a-fA-F]{6}|#[0-9a-fA-F]{3}", gc):
        out["glow_color"] = gc.lower()
    try:
        gs = int(raw.get("glow_strength") or 0)
        out["glow_strength"] = max(0, min(10, gs))
    except (TypeError, ValueError):
        pass
    try:
        hs = int(raw.get("hue_shift") or 0)
        out["hue_shift"] = max(-360, min(360, hs))
    except (TypeError, ValueError):
        pass
    out["pulse"] = bool(raw.get("pulse"))
    return out


def effect_css(effects: dict) -> str:
    """CSS filter для <img>-оверлея по метаданным эффектов (идея §6).

    drop-shadow даёт мягкое свечение (цвет/сила), hue-rotate — подкраску.
    Пульсация — класс .frame-overlay-pulse (animation в style.css,
    уважает prefers-reduced-motion).
    """
    parts = []
    if effects.get("glow_color") and effects.get("glow_strength"):
        px = int(effects["glow_strength"])
        parts.append(f"drop-shadow(0 0 {px}px {effects['glow_color']})")
    if effects.get("hue_shift"):
        parts.append(f"hue-rotate({int(effects['hue_shift'])}deg)")
    return "; ".join(parts)


# ============================================================
# Ленивая миграция каталога
# ============================================================

async def ensure_catalog(guild_id: int) -> None:
    """CREATE TABLE IF NOT EXISTS honey_frame_catalog + legacy-загрузка."""
    gid = int(guild_id)
    if gid in _catalog_ready:
        return
    table = _guild.guild_table(gid, TABLE)
    async with aiosqlite.connect(settings.database_path) as conn:
        await conn.execute(f"CREATE TABLE IF NOT EXISTS {table} ({TABLE_COLUMNS})")
        await conn.commit()
    _catalog_ready.add(gid)
    await _seed_legacy(gid)


async def _seed_legacy(guild_id: int) -> None:
    """v3.19.0: 5 CSS-рамок заносятся в каталог как kind='legacy_css'.

    Отдельная косметика не вводится: ключи/цены/владение остаются в
    FRAMES/GIF_FRAMES + user_cosmetics — каталог лишь отражает их для
    единого UI магазина. Идемпотентно: INSERT OR IGNORE.
    """
    import honey_economy as he
    table = _guild.guild_table(int(guild_id), TABLE)
    now = _now_iso()
    rows = [(k, name, "legacy_css", None, he.GIF_FRAME_COST if k in he.GIF_FRAMES else he.FRAME_COST, now)
            for k, name in {**he.FRAMES, **he.GIF_FRAMES}.items()]
    async with aiosqlite.connect(settings.database_path) as conn:
        await conn.executemany(
            f"INSERT OR IGNORE INTO {table} "
            f"(key, name, kind, file_ext, cost, effects, enabled, created_at) "
            f"VALUES (?, ?, ?, ?, ?, '{{}}', 1, ?)", rows)
        await conn.commit()


def _now_iso() -> str:
    from datetime import datetime
    return datetime.utcnow().isoformat()


# ============================================================
# Каталог: CRUD поверх ensure
# ============================================================

async def catalog_list(guild_id: int) -> list[dict]:
    """Все рамки каталога (legacy + загруженные), поля как в he_frames_catalog
    + file_url/effects/kind. Порядок: загруженные новые сверху, legacy ниже."""
    await ensure_catalog(guild_id)
    table = _guild.guild_table(int(guild_id), TABLE)
    async with aiosqlite.connect(settings.database_path) as conn:
        async with conn.execute(
                f"SELECT key, name, kind, file_ext, cost, effects, enabled "
                f"FROM {table}") as cur:
            rows = await cur.fetchall()
    out = []
    for key, name, kind, ext, cost, effects, enabled in rows:
        out.append({
            "key": key, "name": name, "kind": kind, "cost": int(cost),
            "ext": ext,
            "file_url": frame_file_url(guild_id, key, ext),
            "effects": normalize_effects(effects if isinstance(effects, dict)
                                         else json.loads(effects or "{}")),
            "enabled": bool(enabled),
        })
    out.sort(key=lambda f: (f["kind"] == "legacy_css", f["key"]))
    return out


def _catalog_ext(frame: dict) -> str | None:
    return frame.get("ext")


async def catalog_get(guild_id: int, key: str) -> dict | None:
    for f in await catalog_list(guild_id):
        if f["key"] == key:
            return f
    return None


async def frame_add(guild_id: int, key: str, name: str, kind: str,
                    ext: str | None, cost: int, effects: dict,
                    created_by: int | None, file_bytes: bytes | None) -> dict:
    """Загрузка/создание рамки (Матка). Файл пишется на диск.

    Возвращает {ok, error?}: errors = duplicate_key | bad_key | bad_cost.
    """
    if not KEY_RE.fullmatch(key or ""):
        return {"ok": False, "error": "bad_key"}
    if not (name := (name or "").strip()) or len(name) > 64:
        return {"ok": False, "error": "bad_name"}
    cost = int(cost)
    if cost < 0 or cost > 100000:
        return {"ok": False, "error": "bad_cost"}
    await ensure_catalog(guild_id)
    existing = await catalog_get(guild_id, key)
    if existing is not None:
        return {"ok": False, "error": "duplicate_key"}
    if kind not in ("static", "animated"):
        return {"ok": False, "error": "bad_kind"}
    path = None
    if ext:
        path = frame_file_path(guild_id, key, ext)
        if file_bytes is None or not path:
            return {"ok": False, "error": "no_file"}
        path.write_bytes(file_bytes)
    table = _guild.guild_table(int(guild_id), TABLE)
    async with aiosqlite.connect(settings.database_path) as conn:
        await conn.execute(
            f"INSERT INTO {table} (key, name, kind, file_ext, cost, effects, "
            f"enabled, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)",
            (key, name, kind, ext, cost,
             json.dumps(normalize_effects(effects), ensure_ascii=False),
             created_by, _now_iso()))
        await conn.commit()
    log.info("frame added: guild=%s key=%s kind=%s cost=%s",
             guild_id, key, kind, cost)
    return {"ok": True}


async def frame_delete(guild_id: int, key: str) -> dict:
    """Жёсткое удаление рамки с миграцией (идея §7): атомарно по шагам.

    1) снять у всех носящих (honey_user_frame)
    2) удалить владение (user_cosmetics)
    3) вернуть мёд каждому бывшему владельцу (reason refund:frame_removed)
    4) удалить запись каталога + файл с диска.

    Возвращает {ok, affected, refunded} для подтверждения UI.
    """
    import honey_economy as he
    frame = await catalog_get(guild_id, key)
    if frame is None:
        return {"ok": False, "error": "not_found"}
    if frame["kind"] == "legacy_css":
        return {"ok": False, "error": "legacy_readonly"}
    cost = frame["cost"]
    # 1) носящие
    t_frame = _guild.guild_table(int(guild_id), "honey_user_frame")
    async with aiosqlite.connect(settings.database_path) as conn:
        async with conn.execute(
                f"SELECT user_discord_id FROM {t_frame} WHERE frame_key = ?",
                (key,)) as cur:
            wearers = [int(r[0]) for r in await cur.fetchall()]
        # 2) владельцы (до удаления)
        t_cosm = _guild.guild_table(int(guild_id), "user_cosmetics")
        async with conn.execute(
                f"SELECT user_discord_id FROM {t_cosm} "
                f"WHERE cosmetic_type IN ('frame', 'gif_frame') "
                f"AND cosmetic_value = ?", (key,)) as cur:
            owners = [int(r[0]) for r in await cur.fetchall()]
        # снять + удалить владение
        await conn.execute(f"DELETE FROM {t_frame} WHERE frame_key = ?", (key,))
        await conn.execute(
            f"DELETE FROM {t_cosm} WHERE cosmetic_type IN ('frame', 'gif_frame') "
            f"AND cosmetic_value = ?", (key,))
        # 4а) запись каталога
        t_cat = _guild.guild_table(int(guild_id), TABLE)
        await conn.execute(f"DELETE FROM {t_cat} WHERE key = ?", (key,))
        await conn.commit()
    # 3) возврат мёда каждому владельцу (после успешного коммита удаления)
    refunded = 0
    for uid in owners:
        await db.g_honey_grant(int(guild_id), uid, cost,
                               reason=f"refund:frame_removed:{key}")
        refunded += cost
    # 4б) файл с диска
    path = frame_file_path(guild_id, key,
                           _catalog_ext(frame))
    if path is None:
        # ext неизвестен — ищем файл по любому допустимому расширению
        for guess in ("png", "webp", "apng", "svg"):
            p = frame_file_path(guild_id, key, guess)
            if p and p.exists():
                p.unlink()
    elif path.exists():
        path.unlink()
    log.info("frame deleted: guild=%s key=%s wearers=%d owners=%d refund=%d",
             guild_id, key, len(wearers), len(owners), refunded)
    return {"ok": True, "affected": len(owners), "refunded": refunded}


async def delete_stats(guild_id: int, key: str) -> dict | None:
    """Предпросмотр удаления для подтверждения UI: {affected, refund}."""
    frame = await catalog_get(guild_id, key)
    if frame is None:
        return None
    t_cosm = _guild.guild_table(int(guild_id), "user_cosmetics")
    async with aiosqlite.connect(settings.database_path) as conn:
        async with conn.execute(
                f"SELECT COUNT(*) FROM {t_cosm} WHERE cosmetic_type IN "
                f"('frame', 'gif_frame') AND cosmetic_value = ?", (key,)) as cur:
            n = int((await cur.fetchone())[0])
    return {"affected": n, "refund": n * frame["cost"]}


# ============================================================
# Валидация загружаемого файла (идея §9)
# ============================================================

def validate_upload(filename: str, data: bytes) -> tuple[str | None, str | None, str | None]:
    """Возвращает (error, mime, ext). error=None — файл валиден.

    Проверки: размер, mime по содержимому (magic) с fallback на
    расширение, PNG-квадратность (для растровых), SVG — санитизация
    (только растровые теги, без <script>/onload).
    """
    if len(data) > MAX_FILE_BYTES:
        return "file_too_large", None, None
    if len(data) < 16:
        return "file_too_small", None, None
    mime = _sniff_mime(data)
    ext = None
    if mime == "image/png":
        # APNG? acTL-чанк
        if b"acTL" in data[:200]:
            mime = "image/apng"
        ext = "apng" if mime == "image/apng" else "png"
        err = _check_raster_square(data)
        if err:
            return err, None, None
    elif mime == "image/webp":
        ext = "webp"
    elif mime == "image/svg+xml":
        ext = "svg"
        err = _sanitize_svg(data)
        if err:
            return err, None, None
    else:
        # фолбэк на расширение имени
        low = (filename or "").lower()
        for suffix, m in EXT_TO_MIME.items():
            if low.endswith(suffix):
                mime, ext = m, suffix.lstrip(".")
                break
        else:
            return "unsupported_format", None, None
    kind = ALLOWED_MIME[mime][1]
    return None, mime, ext if ext else ALLOWED_MIME[mime][0]


def _sniff_mime(data: bytes) -> str | None:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    s = data[:512].lstrip()
    if s.startswith(b"<svg") or s.startswith(b"<?xml"):
        return "image/svg+xml"
    return None


def _check_raster_square(data: bytes) -> str | None:
    """PNG-квадратность по IHDR (w==h) + предупреждение о центре не делаем —
    прозрачный центр на художнике (идея §4).

    IHDR ищется по чанку (offset 8 не фиксирован: acTL может стоять
    рядом), w/h читаются из первых 8 байт данных IHDR.
    """
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return None  # не наш случай
    pos = 8
    while pos + 8 <= len(data):
        length = int.from_bytes(data[pos:pos + 4], "big")
        tag = data[pos + 4:pos + 8]
        if tag == b"IHDR" and pos + 8 + 13 <= len(data):
            ihdr = data[pos + 8:pos + 8 + 13]
            w = int.from_bytes(ihdr[0:4], "big")
            h = int.from_bytes(ihdr[4:8], "big")
            if w != h:
                return "not_square"
            if w < 256:
                return "too_small"
            return None
        pos += 12 + length  # length + tag + data + crc
        if tag == b"IEND":
            break
    return None  # IHDR не найден — квадратность не проверяем


_SVG_FORBIDDEN = re.compile(rb"(<script|<foreignObject|on\w+\s*=|javascript:|<use\b)",
                            re.IGNORECASE)


def _sanitize_svg(data: bytes) -> str | None:
    if _SVG_FORBIDDEN.search(data):
        return "svg_forbidden_tag"
    return None


__all__ = [
    "MAX_FILE_BYTES", "ALLOWED_MIME", "KEY_RE",
    "ensure_catalog", "catalog_list", "catalog_get",
    "frame_add", "frame_delete", "delete_stats",
    "validate_upload", "normalize_effects", "effect_css",
    "frames_dir", "frame_file_path", "frame_file_url",
]
