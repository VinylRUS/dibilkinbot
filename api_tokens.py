"""v3.20.4: Публичный API-токены (диапазон /api/v1/*).

Токены для внешних интеграций (виджет Haze для рабочего стола и будущие
клиенты). Схема:

- Токены привязаны к аккаунту панели (users.discord_id) — не к сессии.
- Формат: dib_<20 случайных символов>_<20 случайных символов>
  (A-Z a-z 0-9 без неоднозначных 0/O/1/l — читается с экрана без ошибок).
- В БД хранится ТОЛЬКО SHA-256 хэш — токен показывается один раз при
  создании, восстановить нельзя (только перевыпустить).
- У каждого токена список scopes — гранулярные права. Новая фича API =
  новый scope в SCOPES ниже, добавляется в один словарь.
- Rate-limit: 60 запросов/мин на токен (скользящее окно в памяти).

Секция в профиле: «Внешние API» — создание/список/отзыв токенов.
Роуты /api/v1/* — в api_routes_v1.py (там жеDepends require_api_token).
"""
from __future__ import annotations

import hashlib
import logging
import secrets
import time
from datetime import datetime

import aiosqlite

from config import settings

log = logging.getLogger("api_tokens")

# Символы без неоднозначных (0/O, 1/l/I) — токен печатается на экране
_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"
_SEGMENT_LEN = 20
_MAX_TOKENS_PER_USER = 10
_RATE_LIMIT_PER_MIN = 60

# v3.20.4: реестр scope'ов — НОВЫЙ функционал API добавляется сюда одной
# строкой, и роуты ниже просто указывают required_scope="...".
SCOPES: dict[str, str] = {
    "honey:balance": "Баланс Мёда (чтение)",
    "movienight:manage": "Запуск сбора фильмов на киновечер",
    "movienight:backlog": "Добавление фильмов в бэклог",
    "movienight:wishlist": "Добавление фильмов в список желаемого",
    "quotes:add": "Добавление цитат в цитатник",
    # v3.20.8: лента оповещений для внешних клиентов (виджет Haze)
    "notifications:read": "Оповещения: сбор фильмов, обновления панели, лотерея, ачивки",
}

# все scopes нового токена по умолчанию (в UI можно снять галочки)
DEFAULT_SCOPES = list(SCOPES.keys())


def _connect() -> aiosqlite.Connection:
    return aiosqlite.connect(settings.database_path)


def _now() -> str:
    return datetime.utcnow().isoformat()


def generate_token() -> tuple[str, str, str]:
    """Сгенерировать токен. Возвращает (token, token_hash, suffix).

    suffix — последние 4 символа, показываются в списке токенов, чтобы
    пользователь мог отличить несколько токенов друг от друга.
    """
    seg1 = "".join(secrets.choice(_ALPHABET) for _ in range(_SEGMENT_LEN))
    seg2 = "".join(secrets.choice(_ALPHABET) for _ in range(_SEGMENT_LEN))
    token = f"dib_{seg1}_{seg2}"
    return token, hash_token(token), token[-4:]


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def ensure_table() -> None:
    """Создать таблицу api_tokens если её нет (идемпотентно)."""
    async with _connect() as db:
        await db.execute(
            "CREATE TABLE IF NOT EXISTS api_tokens ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "token_hash TEXT NOT NULL UNIQUE, "
            "discord_id INTEGER NOT NULL, "
            "name TEXT NOT NULL DEFAULT 'Токен', "
            "suffix TEXT NOT NULL, "
            "scopes TEXT NOT NULL, "           # JSON array
            "last_used_at TEXT, "
            "created_at TEXT NOT NULL, "
            "revoked_at TEXT)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_api_tokens_discord "
            "ON api_tokens (discord_id)")
        # v3.20.5: обратимая (зашифрованная) копия токена — чтобы его можно
        # было показать/скопировать повторно. token_hash остаётся для auth.
        try:
            await db.execute("ALTER TABLE api_tokens ADD COLUMN token_enc TEXT")
        except aiosqlite.OperationalError:
            pass  # колонка уже есть
        await db.commit()


async def create_token(discord_id: int, name: str, scopes: list[str]) -> dict | None:
    """Создать токен. None — если у юзера уже лимит активных токенов."""
    # валидация scopes
    scopes = [s for s in scopes if s in SCOPES]
    if not scopes:
        scopes = list(DEFAULT_SCOPES)
    async with _connect() as db:
        async with db.execute(
            "SELECT COUNT(*) FROM api_tokens "
            "WHERE discord_id = ? AND revoked_at IS NULL", (int(discord_id),)) as cur:
            count = (await cur.fetchone())[0]
        if count >= _MAX_TOKENS_PER_USER:
            return None
        import json
        token, token_hash, suffix = generate_token()
        cur = await db.execute(
            "INSERT INTO api_tokens (token_hash, discord_id, name, suffix, scopes, created_at, token_enc) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (token_hash, int(discord_id), name.strip()[:40] or "Токен",
             suffix, json.dumps(scopes), _now(), _encrypt(token)))
        await db.commit()
        return {"id": cur.lastrowid, "token": token, "name": name, "suffix": suffix,
                "scopes": scopes}


async def list_tokens(discord_id: int) -> list[dict]:
    """Активные токены юзера (без самих токенов — только хэши не отдаём,
    отдаём suffix для различения)."""
    import json as _json
    async with _connect() as db:
        async with db.execute(
            "SELECT id, name, suffix, scopes, last_used_at, created_at "
            "FROM api_tokens WHERE discord_id = ? AND revoked_at IS NULL "
            "ORDER BY id DESC", (int(discord_id),)) as cur:
            rows = await cur.fetchall()
    out = []
    for r in rows:
        try:
            scopes = _json.loads(r[3])
        except Exception:
            scopes = []
        out.append({"id": r[0], "name": r[1], "suffix": r[2], "scopes": scopes,
                    "last_used_at": r[4], "created_at": r[5]})
    return out


async def revoke_token(discord_id: int, token_id: int) -> bool:
    """Отозвать токен (только свой). Возвращает True если отозван."""
    async with _connect() as db:
        cur = await db.execute(
            "UPDATE api_tokens SET revoked_at = ? "
            "WHERE id = ? AND discord_id = ? AND revoked_at IS NULL",
            (_now(), int(token_id), int(discord_id)))
        await db.commit()
        return cur.rowcount > 0


async def reveal_token(discord_id: int, token_id: int) -> str | None:
    """v3.20.5: показать токен повторно (свой, активный). None — нет/отозван/
    создан до v3.20.5 (обратимой копии нет)."""
    async with _connect() as db:
        async with db.execute(
            "SELECT token_enc FROM api_tokens "
            "WHERE id = ? AND discord_id = ? AND revoked_at IS NULL",
            (int(token_id), int(discord_id))) as cur:
            row = await cur.fetchone()
    if not row or not row[0]:
        return None
    return _decrypt(row[0])


async def reissue_token(discord_id: int, token_id: int) -> dict | None:
    """v3.20.5: перевыпустить токен — отозвать старый и создать новый с теми же
    именем и scopes. None — токен не найден/не свой/уже отозван."""
    import json
    async with _connect() as db:
        async with db.execute(
            "SELECT name, scopes FROM api_tokens "
            "WHERE id = ? AND discord_id = ? AND revoked_at IS NULL",
            (int(token_id), int(discord_id))) as cur:
            row = await cur.fetchone()
        if not row:
            return None
        name, scopes_json = row[0], row[1]
        try:
            scopes = json.loads(scopes_json)
        except Exception:
            scopes = list(DEFAULT_SCOPES)
        now = _now()
        await db.execute(
            "UPDATE api_tokens SET revoked_at = ? WHERE id = ?",
            (now, int(token_id)))
        token, token_hash, suffix = generate_token()
        cur = await db.execute(
            "INSERT INTO api_tokens (token_hash, discord_id, name, suffix, scopes, "
            "created_at, token_enc) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (token_hash, int(discord_id), name, suffix, json.dumps(scopes),
             now, _encrypt(token)))
        await db.commit()
        return {"id": cur.lastrowid, "token": token, "name": name,
                "suffix": suffix, "scopes": scopes, "old_id": int(token_id)}


def _encrypt(plain: str) -> str | None:
    from crypto import encrypt
    return encrypt(plain)


def _decrypt(enc: str) -> str | None:
    from crypto import decrypt
    return decrypt(enc)


# ---------------------------------------------------------------------------
# Аутентификация запросов /api/v1/*
# ---------------------------------------------------------------------------

# скользящий rate-limit: token_hash → deque of timestamps
_rate: dict[str, list[float]] = {}


def _rate_ok(token_hash: str) -> bool:
    now = time.monotonic()
    window = [t for t in _rate.get(token_hash, []) if now - t < 60]
    if len(window) >= _RATE_LIMIT_PER_MIN:
        _rate[token_hash] = window
        return False
    window.append(now)
    _rate[token_hash] = window
    return True


async def authenticate(token: str, required_scope: str) -> dict:
    """Проверить Bearer-токен. Возвращает dict-пайлоад юзера или
    {"error": ...} с HTTP-кодом.

    Пайлоад совместим с сессией (require_user): discord_id, username,
    display_name, is_admin — чтобы роуты могли переиспользовать хелперы.
    """
    from deps import get_current_guild_id  # noqa: F401  (документация)
    import json as _json
    if not token or not token.startswith("dib_"):
        return {"error": "invalid_token", "status": 401}
    token_hash = hash_token(token)
    if not _rate_ok(token_hash):
        return {"error": "rate_limited", "status": 429}
    async with _connect() as db:
        async with db.execute(
            "SELECT id, discord_id, scopes FROM api_tokens "
            "WHERE token_hash = ? AND revoked_at IS NULL", (token_hash,)) as cur:
            row = await cur.fetchone()
    if not row:
        return {"error": "invalid_token", "status": 401}
    _, discord_id, scopes_json = row
    try:
        scopes = _json.loads(scopes_json)
    except Exception:
        scopes = []
    if required_scope not in scopes:
        return {"error": "insufficient_scope", "status": 403}
    # async with блок выше закрыт — второй коннект для touch last_used_at
    async with _connect() as db:
        await db.execute(
            "UPDATE api_tokens SET last_used_at = ? WHERE token_hash = ?",
            (_now(), token_hash))
        await db.commit()
    # поднимаем юзера (юзер мог покинуть сервер — токен остаётся, но
    # is_admin/имя подтягиваем актуальные; юзера нет в users — токен мёртв)
    async with _connect() as db:
        async with db.execute(
            "SELECT username, display_name, is_admin FROM users WHERE discord_id = ?",
            (int(discord_id),)) as cur:
            u = await cur.fetchone()
    if not u:
        return {"error": "invalid_token", "status": 401}
    # гильдия: у сессии есть current_guild_id, у токена его нет — берём
    # первую approved-гильдию (для большинства юзеров она одна), чтобы
    # внешние клиенты без «выбора сервера» работали из коробки.
    # В будущем можно добавить scope выбора гильдии.
    async with _connect() as db:
        async with db.execute(
            "SELECT guild_id FROM guilds WHERE approved = 1 "
            "ORDER BY guild_id LIMIT 1") as cur:
            g = await cur.fetchone()
    return {
        "discord_id": int(discord_id),
        "username": u[0],
        "display_name": u[1] or u[0],
        "is_admin": bool(u[2]),
        "current_guild_id": int(g[0]) if g else 0,
        "token_id": row[0],
        "scopes": scopes if isinstance(scopes, list) else [],
    }
