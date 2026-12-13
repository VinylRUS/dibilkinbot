"""
Multi-tenant: управление guild-specific таблицами.

Каждый Discord-сервер (guild) получает свой набор таблиц с префиксом guild_{id}_.
Глобальные таблицы (users, tg_links, movie_meta, settings для токенов) — общие.

Таблица `guilds` хранит список всех серверов с флагом approved.
Данные появятся в веб-панели только после апрува админом.
"""
from __future__ import annotations

import aiosqlite
import logging
from datetime import datetime

from config import settings

log = logging.getLogger("guild")

# Суффиксы guild-таблиц — единый контракт
GUILD_TABLES = ["watched", "quotes", "winners", "wheel_items", "ratings", "movie_nights", "settings", "filmnights", "watchlist", "collections", "collection_participants", "collection_picks", "santa_events", "santa_participants", "santa_assignments", "achievements", "user_achievements", "voice_sessions", "member_activities", "discord_roles", "user_steam_games", "user_pinned_achievements", "modrinth_subs", "activity_log", "honey_ledger", "follows", "user_cosmetics", "tournaments", "tournament_matches", "tournament_votes", "tournament_ready", "santa_messages", "movie_night_rsvp", "film_comments", "cl_links", "honey_bank", "honey_bank_log", "honey_lottery_rounds", "honey_lottery_tickets", "honey_bets", "honey_bee_rounds", "honey_bee_claims", "honey_bee_feed", "honey_clans", "honey_clan_members", "honey_user_frame", "honey_frame_catalog", "moderation_mutes", "games_guess_rounds", "games_guess_guesses", "games_seabattle", "games_sb_rooms"]


def validate_guild_id(guild_id: int | str) -> int:
    """Валидация guild_id — должен быть положительным числом.
    Бросает ValueError если невалидный (защита от SQL injection через имя таблицы).
    """
    gid = int(guild_id)
    if gid < 0:
        raise ValueError(f"guild_id must be >= 0, got {gid}")
    return gid


def guild_table(guild_id: int | str, base: str) -> str:
    """Имя guild-специфичной таблицы. Например guild_table(123, 'watched') → 'guild_123_watched'.
    base должен быть из GUILD_TABLES — иначе ValueError.
    """
    gid = validate_guild_id(guild_id)
    if base not in GUILD_TABLES:
        raise ValueError(f"Unknown guild table base: {base!r}. Must be one of {GUILD_TABLES}")
    return f"guild_{gid}_{base}"


def _connect():
    return aiosqlite.connect(settings.database_path)


# === Схема для guild_{id}_* таблиц ===
# Идентична схеме существующих глобальных таблиц, но без UNIQUE на title
# (на разных серверах могут смотреть одинаковые фильмы)

GUILD_SCHEMA_TEMPLATES = {
    "watched": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            watched_at TEXT NOT NULL,
            rating INTEGER,
            watcher_user_id INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_watched_at ON {table}(watched_at DESC);
    """,
    "quotes": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            author TEXT NOT NULL,
            author_user_id INTEGER,
            author_avatar_url TEXT,
            text TEXT NOT NULL,
            recorded_by INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            message_link TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_recorded_at ON {table}(recorded_at DESC);
    """,
    "winners": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            lot_id TEXT,
            lot_name TEXT NOT NULL,
            tmdb_id INTEGER,
            confidence TEXT NOT NULL,
            detected_at TEXT NOT NULL,
            confirmed_at TEXT,
            confirmed_by INTEGER,
            is_test INTEGER DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_detected ON {table}(detected_at DESC);
        CREATE INDEX IF NOT EXISTS idx_{table}_test ON {table}(is_test);
    """,
    "wheel_items": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            tmdb_id INTEGER,
            color TEXT,
            added_by INTEGER NOT NULL,
            added_at TEXT NOT NULL,
            is_active INTEGER DEFAULT 1,
            is_test INTEGER DEFAULT 0,
            gif_path TEXT,
            gif_poster_path TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_active ON {table}(is_active);
        CREATE INDEX IF NOT EXISTS idx_{table}_test ON {table}(is_test);
    """,
    "ratings": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            winner_id INTEGER NOT NULL,
            user_discord_id INTEGER NOT NULL,
            rating REAL NOT NULL,
            review TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            UNIQUE(winner_id, user_discord_id)
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_winner ON {table}(winner_id);
    """,
    "movie_nights": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT,
            scheduled_at TEXT NOT NULL,
            created_by INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            event_id INTEGER,
            countdown_sent INTEGER DEFAULT 0,
            rate_prompt_sent INTEGER DEFAULT 0,
            is_marathon INTEGER DEFAULT 0
        );
    """,
    "settings": """
        CREATE TABLE IF NOT EXISTS {table} (
            key TEXT PRIMARY KEY,
            value TEXT,
            is_secret INTEGER DEFAULT 0
        );
    """,
    "filmnights": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            status TEXT NOT NULL DEFAULT 'active',
            max_per_user INTEGER NOT NULL DEFAULT 3,
            started_by INTEGER NOT NULL,
            started_at TEXT NOT NULL,
            completed_at TEXT,
            completed_by INTEGER,
            wheel_items_count INTEGER DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_status ON {table}(status);
    """,
    "watchlist": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_discord_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            tmdb_id INTEGER,
            added_at TEXT NOT NULL,
            is_watched INTEGER DEFAULT 0,
            watched_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_user ON {table}(user_discord_id);
        CREATE INDEX IF NOT EXISTS idx_{table}_watched ON {table}(is_watched);
        CREATE INDEX IF NOT EXISTS idx_{table}_tmdb ON {table}(tmdb_id);
    """,
    "collections": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            status TEXT NOT NULL DEFAULT 'active',
            max_per_user INTEGER NOT NULL DEFAULT 5,
            started_by INTEGER NOT NULL,
            started_at TEXT NOT NULL,
            completed_at TEXT,
            completed_by INTEGER,
            cancelled_at TEXT,
            cancelled_by INTEGER,
            token TEXT NOT NULL,
            spin_started_at TEXT,
            spin_started_by INTEGER,
            mode TEXT DEFAULT 'wheel'
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_status ON {table}(status);
        CREATE INDEX IF NOT EXISTS idx_{table}_token ON {table}(token);
    """,
    "collection_participants": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            collection_id INTEGER NOT NULL,
            user_discord_id INTEGER NOT NULL,
            username TEXT,
            display_name TEXT,
            avatar_url TEXT,
            joined_at TEXT NOT NULL,
            is_ready INTEGER DEFAULT 0,
            ready_at TEXT,
            kicked_at TEXT,
            kicked_by INTEGER,
            UNIQUE(collection_id, user_discord_id)
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_collection ON {table}(collection_id);
        CREATE INDEX IF NOT EXISTS idx_{table}_ready ON {table}(collection_id, is_ready);
    """,
    "collection_picks": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            collection_id INTEGER NOT NULL,
            user_discord_id INTEGER NOT NULL,
            watchlist_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            tmdb_id INTEGER,
            picked_at TEXT NOT NULL,
            UNIQUE(collection_id, user_discord_id, watchlist_id)
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_collection ON {table}(collection_id);
        CREATE INDEX IF NOT EXISTS idx_{table}_user ON {table}(collection_id, user_discord_id);
    """,
    # === v1.8.0: Тайный Санта ===
    "santa_events": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL DEFAULT 'Тайный Санта',
            status TEXT NOT NULL DEFAULT 'collecting',
            deadline TEXT NOT NULL,
            budget_note TEXT,
            created_by INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            assigned_at TEXT,
            revealed_at TEXT,
            revealed_by INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_status ON {table}(status);
    """,
    "santa_participants": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id INTEGER NOT NULL,
            user_discord_id INTEGER NOT NULL,
            username TEXT,
            display_name TEXT,
            avatar_url TEXT,
            steam_profile_url TEXT,
            steam_id64 TEXT,
            steam_persona TEXT,
            steam_avatar_url TEXT,
            preferences TEXT,
            is_ready INTEGER DEFAULT 0,
            ready_at TEXT,
            joined_at TEXT NOT NULL,
            gift_sent_at TEXT,
            UNIQUE(event_id, user_discord_id)
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_event ON {table}(event_id);
    """,
    "santa_assignments": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id INTEGER NOT NULL,
            santa_discord_id INTEGER NOT NULL,
            recipient_discord_id INTEGER NOT NULL,
            assigned_at TEXT NOT NULL,
            gift_sent_at TEXT,
            gift_note TEXT,
            UNIQUE(event_id, santa_discord_id),
            UNIQUE(event_id, recipient_discord_id)
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_event ON {table}(event_id);
        CREATE INDEX IF NOT EXISTS idx_{table}_santa ON {table}(santa_discord_id);
    """,
    # === v1.9.1: Achievements ===
    "achievements": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            description TEXT,
            icon_config TEXT NOT NULL,
            trigger_type TEXT NOT NULL,
            trigger_threshold INTEGER DEFAULT 0,
            discord_role_id INTEGER,
            is_active INTEGER DEFAULT 1,
            created_at TEXT NOT NULL,
            created_by INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_trigger ON {table}(trigger_type);
        CREATE INDEX IF NOT EXISTS idx_{table}_active ON {table}(is_active);
    """,
    "user_achievements": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            achievement_id INTEGER NOT NULL,
            user_discord_id INTEGER NOT NULL,
            granted_at TEXT NOT NULL,
            granted_by INTEGER,
            is_active INTEGER DEFAULT 1,
            UNIQUE(achievement_id, user_discord_id)
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_user ON {table}(user_discord_id);
        CREATE INDEX IF NOT EXISTS idx_{table}_achievement ON {table}(achievement_id);
        CREATE INDEX IF NOT EXISTS idx_{table}_active ON {table}(is_active);
    """,
    # === v2.0: Discord integration ===
    "voice_sessions": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_discord_id INTEGER NOT NULL,
            guild_id INTEGER NOT NULL,
            channel_id INTEGER,
            channel_name TEXT,
            joined_at TEXT NOT NULL,
            left_at TEXT,
            duration_seconds INTEGER DEFAULT 0,
            was_solo INTEGER DEFAULT 0,
            games_played TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_user ON {table}(user_discord_id);
        CREATE INDEX IF NOT EXISTS idx_{table}_guild ON {table}(guild_id);
        CREATE INDEX IF NOT EXISTS idx_{table}_channel ON {table}(channel_id);
    """,
    "member_activities": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_discord_id INTEGER NOT NULL,
            guild_id INTEGER NOT NULL,
            activity_type TEXT NOT NULL,
            activity_name TEXT NOT NULL,
            started_at TEXT NOT NULL,
            ended_at TEXT,
            duration_seconds INTEGER DEFAULT 0,
            UNIQUE(user_discord_id, guild_id, activity_type, activity_name, started_at)
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_user ON {table}(user_discord_id);
        CREATE INDEX IF NOT EXISTS idx_{table}_type ON {table}(activity_type);
        CREATE INDEX IF NOT EXISTS idx_{table}_name ON {table}(activity_name);
    """,
    # === v2.0.2: Discord roles cache (auto-synced from Discord) ===
    "discord_roles": """
        CREATE TABLE IF NOT EXISTS {table} (
            role_id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            color TEXT,
            position INTEGER NOT NULL DEFAULT 0,
            hoisted INTEGER DEFAULT 0,
            mentionable INTEGER DEFAULT 0,
            permissions INTEGER DEFAULT 0,
            synced_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_position ON {table}(position DESC);
    """,
    # === v2.1.0: Steam games cache (lazy refresh from Steam API) ===
    "user_steam_games": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_discord_id INTEGER NOT NULL,
            appid INTEGER NOT NULL,
            name TEXT NOT NULL,
            playtime_forever_min INTEGER DEFAULT 0,
            playtime_2weeks_min INTEGER DEFAULT 0,
            icon_url TEXT,
            last_fetched_at TEXT NOT NULL,
            rtime_last_played INTEGER DEFAULT 0,
            UNIQUE(user_discord_id, appid)
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_user ON {table}(user_discord_id);
        CREATE INDEX IF NOT EXISTS idx_{table}_recent ON {table}(user_discord_id, playtime_2weeks_min DESC);
        CREATE INDEX IF NOT EXISTS idx_{table}_last_played ON {table}(user_discord_id, rtime_last_played DESC);
    """,
    # === v2.3: Pinned achievements (user selects 3 to show under nickname) ===
    "user_pinned_achievements": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_discord_id INTEGER NOT NULL,
            achievement_id INTEGER NOT NULL,
            position INTEGER DEFAULT 0,
            pinned_at TEXT NOT NULL,
            UNIQUE(user_discord_id, achievement_id)
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_user ON {table}(user_discord_id);
    """,
    # === v2.4.1: Modrinth modpack subscriptions (per-guild, polled every 30 min) ===
    "modrinth_subs": """
        CREATE TABLE IF NOT EXISTS {table} (
            project_id TEXT PRIMARY KEY,
            slug TEXT,
            title TEXT,
            icon_url TEXT,
            project_type TEXT,
            last_version_id TEXT,
            last_version_date TEXT,
            last_checked_at TEXT,
            added_by INTEGER NOT NULL,
            added_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_added_at ON {table}(added_at DESC);
    """,
    "activity_log": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT NOT NULL,
            actor_discord_id INTEGER NOT NULL,
            actor_name TEXT,
            target_name TEXT,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_created ON {table}(created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_{table}_actor ON {table}(actor_discord_id);
    """,
    # v3.11: «Мёд» 🍯 — корректировки баланса (траты = отрицательные, бонусы = положительные).
    # Заработок НЕ хранится здесь — он выводится SQL'ом из существующих таблиц
    # (watched/ratings/quotes/user_achievements). Баланс = заработано + SUM(delta).
    "honey_ledger": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_discord_id INTEGER NOT NULL,
            delta INTEGER NOT NULL,
            reason TEXT,
            created_by INTEGER,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_user ON {table}(user_discord_id);
    """,
    # v3.11: подписки (follow) — лента активности тех, на кого подписан.
    "follows": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            follower_discord_id INTEGER NOT NULL,
            following_discord_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(follower_discord_id, following_discord_id)
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_follower ON {table}(follower_discord_id);
        CREATE INDEX IF NOT EXISTS idx_{table}_following ON {table}(following_discord_id);
    """,
    # v3.11: купленная за «мёд» косметика (например, accent-цвета).
    "user_cosmetics": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_discord_id INTEGER NOT NULL,
            cosmetic_type TEXT NOT NULL,
            cosmetic_value TEXT NOT NULL,
            acquired_at TEXT NOT NULL,
            UNIQUE(user_discord_id, cosmetic_type, cosmetic_value)
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_user ON {table}(user_discord_id, cosmetic_type);
    """,
    # v3.11: Турнир фильмов (bracket) — single-elimination голосование.
    "tournaments": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'voting',
            current_round INTEGER NOT NULL DEFAULT 1,
            winner_name TEXT,
            created_by INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            completed_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_status ON {table}(status);
    """,
    "tournament_matches": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tournament_id INTEGER NOT NULL,
            round INTEGER NOT NULL,
            slot INTEGER NOT NULL,
            left_name TEXT,
            right_name TEXT,
            left_votes INTEGER DEFAULT 0,
            right_votes INTEGER DEFAULT 0,
            winner_name TEXT,
            status TEXT NOT NULL DEFAULT 'open'
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_tournament ON {table}(tournament_id, round);
    """,
    "tournament_votes": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            match_id INTEGER NOT NULL,
            user_discord_id INTEGER NOT NULL,
            choice TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(match_id, user_discord_id)
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_match ON {table}(match_id);
    """,
    # v3.11: готовность участников к завершению раунда турнира.
    "tournament_ready": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tournament_id INTEGER NOT NULL,
            round INTEGER NOT NULL,
            user_discord_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(tournament_id, round, user_discord_id)
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_tr ON {table}(tournament_id, round);
    """,
    # v3.11: анонимный чат Санта ↔ получатель внутри назначения.
    "santa_messages": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id INTEGER NOT NULL,
            santa_discord_id INTEGER NOT NULL,
            recipient_discord_id INTEGER NOT NULL,
            sender TEXT NOT NULL,
            text TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_thread
            ON {table}(event_id, santa_discord_id, recipient_discord_id);
    """,
    # v3.11: комментарии к фильмам (привязаны к победителю колеса).
    "film_comments": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            winner_id INTEGER NOT NULL,
            user_discord_id INTEGER NOT NULL,
            text TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_winner ON {table}(winner_id);
    """,
    # v3.11: RSVP «Интересно» к киновечеру (из Discord Scheduled Event).
    "movie_night_rsvp": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id INTEGER NOT NULL,
            user_discord_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(event_id, user_discord_id)
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_event ON {table}(event_id);
    """,
    # v3.13: ChaosLedger — link Discord ID ↔ Minecraft UUID (одна запись на юзера).
    "cl_links": """
        CREATE TABLE IF NOT EXISTS {table} (
            discord_id INTEGER PRIMARY KEY,
            mc_uuid TEXT NOT NULL,
            mc_name TEXT NOT NULL,
            linked_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_mc_uuid ON {table}(mc_uuid);
    """,
    # === v3.15: «Мёд» — экономика, ставки, банк, гильдии ===
    # Общий банк сервера: одна строка (id=1). Пополнение — комиссии
    # (подарки #31, ставки #15) и ручные операции Матки. Расход — только Матка.
    "honey_bank": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            balance INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT
        );
    """,
    # История операций банка (каждое движение с причиной и актором).
    "honey_bank_log": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            delta INTEGER NOT NULL,
            balance_after INTEGER NOT NULL,
            reason TEXT,
            actor_discord_id INTEGER,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_created ON {table}(created_at DESC);
    """,
    # Лотерея «Улей» (#14): еженедельный раунд. week_key UNIQUE — один раунд в неделю.
    "honey_lottery_rounds": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            week_key TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            ticket_cost INTEGER NOT NULL,
            prize INTEGER NOT NULL,
            min_participants INTEGER NOT NULL,
            draw_at TEXT NOT NULL,
            winner_discord_id INTEGER,
            rng_seed TEXT,
            rng_roll INTEGER,
            drawn_at TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(week_key)
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_status ON {table}(status);
    """,
    # Билеты лотереи (один юзер может купить несколько).
    "honey_lottery_tickets": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            round_id INTEGER NOT NULL,
            user_discord_id INTEGER NOT NULL,
            qty INTEGER NOT NULL,
            cost INTEGER NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_round ON {table}(round_id);
    """,
    # Ставки мёдом на сектор колеса (#15). status: open/won/lost/refunded.
    "honey_bets": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_discord_id INTEGER NOT NULL,
            item_name TEXT NOT NULL,
            amount INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            payout INTEGER,
            created_at TEXT NOT NULL,
            settled_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_status ON {table}(status);
        CREATE INDEX IF NOT EXISTS idx_{table}_user ON {table}(user_discord_id);
    """,
    # «Поймай пчелу» (#16): раунд = одно сообщение 🐝. Первые 3 успевших.
    # v3.18.0: tier — тир пчелы ('common'|'rare'|'legendary'), определяет
    # награду раунда (5/50/150 мёда) и вид сообщения в Discord.
    "honey_bee_rounds": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            tier TEXT NOT NULL DEFAULT 'common',
            created_at TEXT NOT NULL,
            closed_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_status ON {table}(status);
    """,
    # Клеймы пчелы: position 1..3, UNIQUE(round_id, user) — атомарный выбор первых 3.
    "honey_bee_claims": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            round_id INTEGER NOT NULL,
            user_discord_id INTEGER NOT NULL,
            position INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(round_id, user_discord_id)
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_round ON {table}(round_id);
    """,
    # v3.18.0: лента событий пчелы для панели — кто/что/сколько. Пишет бот
    # при спавне/ловле/закрытии раунда и внешний webhook POST /api/bee/event
    # (токен bee_webhook_token). Читает страница /honey (лента «Пчелиный улей»).
    "honey_bee_feed": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            round_id INTEGER,
            kind TEXT NOT NULL,
            tier TEXT NOT NULL DEFAULT 'common',
            user_discord_id INTEGER,
            amount INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_created ON {table}(created_at);
    """,
    # Гильдии (кланы) — создаёт и управляет только Матка (замена лиг #51).
    "honey_clans": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            tag TEXT,
            description TEXT,
            created_by INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(name)
        );
    """,
    "honey_clan_members": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            clan_id INTEGER NOT NULL,
            user_discord_id INTEGER NOT NULL,
            joined_at TEXT NOT NULL,
            UNIQUE(clan_id, user_discord_id)
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_user ON {table}(user_discord_id);
    """,
    # v3.16.0: надетая рамка аватара (эквип за мёд). Серверное состояние —
    # рамка видна ВСЕМ на публичном профиле (в отличие от accent-цвета,
    # который живёт в куках и виден только самому юзеру).
    # UNIQUE(user_discord_id) — надета максимум одна рамка.
    "honey_user_frame": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_discord_id INTEGER NOT NULL,
            frame_key TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(user_discord_id)
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_user ON {table}(user_discord_id);
    """,

    # v3.19.0: каталог рамок-оверлеев (загружаемые Маткой файлы).
    # key — строковый идентификатор (как у legacy FRAMES);
    # kind: static | animated | legacy_css; file_ext — png/webp/apng/svg;
    # effects — JSON (глоу/hue/пульсация); cost — цена в мёде при создании.
    "honey_frame_catalog": """
        CREATE TABLE IF NOT EXISTS {table} (
            key TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'static',
            file_ext TEXT,
            cost INTEGER NOT NULL DEFAULT 100,
            effects TEXT NOT NULL DEFAULT '{{}}',
            enabled INTEGER NOT NULL DEFAULT 1,
            created_by INTEGER,
            created_at TEXT NOT NULL
        );
    """,
    # === v3.19.1: Модерация — активные муты (снапшот ролей до мута) ===
    "moderation_mutes": """
        CREATE TABLE IF NOT EXISTS {table} (
            user_discord_id INTEGER PRIMARY KEY,
            roles_snapshot TEXT NOT NULL DEFAULT '[]',
            reason TEXT,
            muted_by INTEGER,
            muted_at TEXT NOT NULL
        );
    """,
    # === v3.20.0: Игры за мёд — «Угадай игру по тегам» (Wordle) ===
    # Один раунд = одна загаданная игра; 10 попыток; выплата по попытке.
    "games_guess_rounds": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_discord_id INTEGER NOT NULL,
            appid INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'active',
            attempts INTEGER NOT NULL DEFAULT 0,
            started_at TEXT NOT NULL,
            finished_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_user ON {table}(user_discord_id);
        CREATE INDEX IF NOT EXISTS idx_{table}_started ON {table}(started_at);
    """,
    # Догадки раунда: попытка №, appid, correct — история для перезагрузки.
    "games_guess_guesses": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            round_id INTEGER NOT NULL,
            appid INTEGER NOT NULL,
            correct INTEGER NOT NULL DEFAULT 0,
            attempt_no INTEGER NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_round ON {table}(round_id);
    """,
    # === v3.20.0: «Морской бой» — 10×10, победа +100 мёда, ≤5 игр/день ===
    # Доски/выстрелы — JSON (мало запросов, много клеток). hit_cells —
    # выстрелы игрока, попавшие в корабли бота (для рендера после перезагрузки).
    "games_seabattle": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_discord_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'active',
            player_board TEXT NOT NULL,
            enemy_board TEXT NOT NULL,
            player_shots TEXT NOT NULL DEFAULT '[]',
            enemy_shots TEXT NOT NULL DEFAULT '[]',
            hit_cells TEXT NOT NULL DEFAULT '[]',
            started_at TEXT NOT NULL,
            finished_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_{table}_user ON {table}(user_discord_id);
        CREATE INDEX IF NOT EXISTS idx_{table}_started ON {table}(started_at);
    """,
    # === v3.20.2: «Морской бой» PVP — комнаты по коду приглашения ===
    # Комната живёт до финала; код — 6 цифр, уникален среди открытых комнат.
    # Ходит тот, чей turn_uid в БД; после выстрела ход переходит ОДНОМУ
    # сопернику (мимо — переход, попадание — ход остаётся по классике? нет:
    # в этой реализации ход строго чередуется после каждого выстрела,
    # «корабль потоплен» не даёт доп. хода — упрощение против зависаний).
    "games_sb_rooms": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'waiting',      -- waiting|placing|active|finished|abandoned
            host_uid INTEGER NOT NULL,                    -- создатель
            guest_uid INTEGER,                            -- присоединившийся
            host_board TEXT,                               -- JSON: ships[[r,c],...]
            guest_board TEXT,
            host_shots TEXT NOT NULL DEFAULT '[]',        -- выстрелы host по guest
            guest_shots TEXT NOT NULL DEFAULT '[]',       -- выстрелы guest по host
            turn_uid INTEGER,                             -- чей ход (placing/active)
            winner_uid INTEGER,
            reward INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            finished_at TEXT
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_{table}_code ON {table}(code)
            WHERE status IN ('waiting','placing','active');
        CREATE INDEX IF NOT EXISTS idx_{table}_host ON {table}(host_uid);
        CREATE INDEX IF NOT EXISTS idx_{table}_guest ON {table}(guest_uid);
    """,
}


async def init_guild_tables(guild_id: int | str) -> None:
    """Создать все guild-специфичные таблицы для данного сервера.
    Безопасно вызывать многократно (CREATE TABLE IF NOT EXISTS).

    v3.7.0: также применяет миграции ALTER TABLE ADD COLUMN для wheel_items
    (gif_path, gif_poster_path) — для гильдий созданных до v3.7.0.
    """
    gid = validate_guild_id(guild_id)
    t_ledger = guild_table(gid, "honey_ledger")
    async with _connect() as db:
        for base in GUILD_TABLES:
            table = guild_table(gid, base)
            schema = GUILD_SCHEMA_TEMPLATES[base].format(table=table)
            await db.executescript(schema)
        # v3.15: миграция honey_ledger — колонка dedupe_key (UNIQUE-индекс ниже).
        # Без неё разовые бонусы (Steam #8, пчела #16, дивиденды #18) задваиваются
        # при рестарте фоновых задач.
        await _migrate_add_columns(db, gid, "honey_ledger", {
            "dedupe_key": "TEXT",
        })
        # UNIQUE-индекс по dedupe_key: NULL-ключи (обычные траты/бонусы) не
        # конфликтуют между собой — SQLite разрешает множество NULL в UNIQUE.
        await db.execute(
            f"CREATE UNIQUE INDEX IF NOT EXISTS idx_{t_ledger}_dedupe ON {t_ledger}(dedupe_key)")
        await db.commit()
        # v3.7.0: миграция wheel_items для существующих гильдий
        await _migrate_wheel_items_add_gif_columns(db, gid)

        # v3.11: миграция movie_nights (countdown_sent / rate_prompt_sent / is_marathon)
        await _migrate_add_columns(db, gid, "movie_nights", {
            "countdown_sent": "INTEGER DEFAULT 0",
            "rate_prompt_sent": "INTEGER DEFAULT 0",
            "is_marathon": "INTEGER DEFAULT 0",
        })
        # v3.11: режим сбора (колесо/турнир)
        await _migrate_add_columns(db, gid, "collections", {
            "mode": "TEXT DEFAULT 'wheel'",
        })
        await db.commit()
    log.info("Initialized guild tables for guild_id=%s", gid)


async def _migrate_wheel_items_add_gif_columns(db_conn, gid: int) -> None:
    """v3.7.0: ALTER TABLE ADD COLUMN gif_path / gif_poster_path для guild_wheel_items.

    CREATE TABLE IF NOT EXISTS не добавит новые колонки в существующую таблицу —
    поэтому для гильдий, созданных до v3.7.0, нужно явно ALTER-нуть.
    Идемпотентно: если колонки уже есть — пропускает.
    """
    table = guild_table(gid, "wheel_items")
    async with db_conn.execute(f"PRAGMA table_info({table})") as cur:
        rows = await cur.fetchall()
    existing_cols = {r[1] for r in rows}  # row[1] = column name
    new_cols = {
        "gif_path": "TEXT",
        "gif_poster_path": "TEXT",
    }
    for col_name, col_type in new_cols.items():
        if col_name not in existing_cols:
            log.info("v3.7.0 migration: adding column %s to %s", col_name, table)
            await db_conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_type}")


async def _migrate_add_columns(db_conn, gid: int, base: str, new_cols: dict[str, str]) -> None:
    """v3.11: идемпотентный ALTER TABLE ADD COLUMN для существующих гильдий."""
    table = guild_table(gid, base)
    async with db_conn.execute(f"PRAGMA table_info({table})") as cur:
        rows = await cur.fetchall()
    existing_cols = {r[1] for r in rows}
    for col_name, col_type in new_cols.items():
        if col_name not in existing_cols:
            log.info("v3.11 migration: adding column %s to %s", col_name, table)
            await db_conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_type}")


async def drop_guild_tables(guild_id: int | str) -> None:
    """Удалить все guild-таблицы (используется при удалении бота с сервера).
    ВАЖНО: только для админа, irreversible.
    """
    gid = validate_guild_id(guild_id)
    async with _connect() as db:
        for base in GUILD_TABLES:
            table = guild_table(gid, base)
            await db.execute(f"DROP TABLE IF EXISTS {table}")
        await db.commit()
    log.warning("Dropped guild tables for guild_id=%s", gid)


# === Глобальная таблица `guilds` ===

GUILD_REGISTRY_SCHEMA = """
CREATE TABLE IF NOT EXISTS guilds (
    guild_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    icon_url TEXT,
    owner_id INTEGER,
    member_count INTEGER DEFAULT 0,
    approved INTEGER DEFAULT 0,
    created_at TEXT NOT NULL,
    approved_at TEXT,
    approved_by INTEGER
);
"""


async def init_guild_registry() -> None:
    """Создать таблицу `guilds` если её нет."""
    async with _connect() as db:
        await db.executescript(GUILD_REGISTRY_SCHEMA)
        await db.commit()


async def upsert_guild(
    guild_id: int,
    name: str,
    icon_url: str | None = None,
    owner_id: int | None = None,
    member_count: int = 0,
    auto_approve: bool = False,
) -> bool:
    """Зарегистрировать или обновить guild. Возвращает True если создан новый.
    Если уже существует — обновляет name/icon/owner/member_count.
    Если auto_approve=True — также устанавливает approved=1 (даже для существующих).
    """
    is_new = False
    async with _connect() as db:
        async with db.execute("SELECT 1 FROM guilds WHERE guild_id = ?", (guild_id,)) as cur:
            existing = await cur.fetchone()
        if existing:
            # Обновляем базовую информацию
            await db.execute(
                "UPDATE guilds SET name = ?, icon_url = COALESCE(?, icon_url), "
                "owner_id = COALESCE(?, owner_id), member_count = ? WHERE guild_id = ?",
                (name, icon_url, owner_id, member_count, guild_id),
            )
            # Если auto_approve — переапруваем (например при re-add бота на сервер)
            if auto_approve:
                await db.execute(
                    "UPDATE guilds SET approved = 1, approved_at = ?, approved_by = 0 WHERE guild_id = ?",
                    (datetime.utcnow().isoformat(), guild_id),
                )
                log.info("Re-approved guild %s (auto_approve=True)", guild_id)
        else:
            await db.execute(
                "INSERT INTO guilds (guild_id, name, icon_url, owner_id, member_count, approved, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (guild_id, name, icon_url, owner_id, member_count,
                 1 if auto_approve else 0, datetime.utcnow().isoformat()),
            )
            is_new = True
        await db.commit()
    return is_new


async def approve_guild(guild_id: int, approved_by: int) -> bool:
    """Одобрить сервер. Только админ."""
    async with _connect() as db:
        cur = await db.execute(
            "UPDATE guilds SET approved = 1, approved_at = ?, approved_by = ? WHERE guild_id = ?",
            (datetime.utcnow().isoformat(), approved_by, guild_id),
        )
        await db.commit()
        return cur.rowcount > 0


async def reject_guild(guild_id: int) -> bool:
    """Отклонить (отозвать апрув). Только админ."""
    async with _connect() as db:
        cur = await db.execute(
            "UPDATE guilds SET approved = 0, approved_at = NULL WHERE guild_id = ?",
            (guild_id,),
        )
        await db.commit()
        return cur.rowcount > 0


async def get_guild(guild_id: int) -> dict | None:
    """Получить инфу о сервере."""
    async with _connect() as db:
        async with db.execute(
            "SELECT guild_id, name, icon_url, owner_id, member_count, approved, created_at, approved_at, approved_by "
            "FROM guilds WHERE guild_id = ?",
            (guild_id,)
        ) as cur:
            row = await cur.fetchone()
            if not row:
                return None
            return {
                "guild_id": row[0], "name": row[1], "icon_url": row[2], "owner_id": row[3],
                "member_count": row[4], "approved": bool(row[5]), "created_at": row[6],
                "approved_at": row[7], "approved_by": row[8],
            }


async def list_guilds(approved_only: bool = False) -> list[dict]:
    """Список всех серверов."""
    async with _connect() as db:
        if approved_only:
            sql = "SELECT guild_id, name, icon_url, owner_id, member_count, approved, created_at, approved_at FROM guilds WHERE approved = 1 ORDER BY name"
        else:
            sql = "SELECT guild_id, name, icon_url, owner_id, member_count, approved, created_at, approved_at FROM guilds ORDER BY approved DESC, name"
        async with db.execute(sql) as cur:
            rows = await cur.fetchall()
        return [
            {
                "guild_id": r[0], "name": r[1], "icon_url": r[2], "owner_id": r[3],
                "member_count": r[4], "approved": bool(r[5]), "created_at": r[6],
                "approved_at": r[7],
            }
            for r in rows
        ]


async def is_guild_approved(guild_id: int) -> bool:
    """Проверить, одобрен ли сервер."""
    async with _connect() as db:
        async with db.execute(
            "SELECT approved FROM guilds WHERE guild_id = ?", (guild_id,)
        ) as cur:
            row = await cur.fetchone()
            return bool(row and row[0])


# === Миграция v1.0.0: старые данные → guild_0_* (default) ===

async def migrate_legacy_data_to_default_guild() -> int:
    """Мигрировать существующие данные из глобальных таблиц (watched, quotes, winners,
    wheel_items, ratings, movie_nights, settings) в guild_0_* таблицы.

    Это происходит один раз при первом запуске v1.0.0.
    Возвращает количество мигрированных строк.
    """
    # Создаём default guild таблицы (guild_id=0)
    await init_guild_tables(0)

    total_migrated = 0
    async with _connect() as db:
        # Проверяем есть ли уже данные в guild_0_* (идемпотентность)
        async with db.execute(f"SELECT COUNT(*) FROM {guild_table(0, 'watched')}") as cur:
            existing = (await cur.fetchone())[0]
        if existing > 0:
            log.info("Legacy migration already done (guild_0 has %d watched records), skipping", existing)
            return 0

        # Копируем данные из старых таблиц в guild_0_*
        migrations = [
            ("watched", "id, title, watched_at, rating, watcher_user_id"),
            ("quotes", "id, author, author_user_id, author_avatar_url, text, recorded_by, recorded_at, message_link"),
            ("winners", "id, lot_id, lot_name, tmdb_id, confidence, detected_at, confirmed_at, confirmed_by"),
            ("wheel_items", "id, name, tmdb_id, color, added_by, added_at, is_active"),
            ("ratings", "id, winner_id, user_discord_id, rating, created_at, updated_at"),
            ("movie_nights", "id, title, scheduled_at, created_by, created_at, event_id"),
        ]
        for base, cols in migrations:
            src = base  # старое имя таблицы
            dst = guild_table(0, base)
            try:
                # Копируем только если исходная таблица существует
                async with db.execute(f"SELECT name FROM sqlite_master WHERE type='table' AND name=?", (src,)) as cur:
                    if not await cur.fetchone():
                        continue
                cur = await db.execute(f"INSERT INTO {dst} ({cols}) SELECT {cols} FROM {src}")
                total_migrated += cur.rowcount
                log.info("Migrated %d rows from %s → %s", cur.rowcount, src, dst)
            except Exception as e:
                log.warning("Migration %s → %s failed: %s (table may not exist)", src, dst, e)

        # Копируем настройки — но только guild-специфичные (channel_ids, role_id, telegram_chat_id)
        # Глобальные токены остаются в settings
        guild_setting_keys = {
            "channel_quotes_id", "channel_announce_id", "channel_winners_id",
            "role_movie_ping_id", "telegram_chat_id", "tg_winners_chat_id",
            "tg_crosspost_quotes", "tg_crosspost_announce",
        }
        dst_settings = guild_table(0, "settings")
        try:
            async with db.execute("SELECT key, value, is_secret FROM settings") as cur:
                rows = await cur.fetchall()
            for key, value, is_secret in rows:
                if key in guild_setting_keys:
                    await db.execute(
                        f"INSERT OR IGNORE INTO {dst_settings} (key, value, is_secret) VALUES (?, ?, ?)",
                        (key, value, is_secret),
                    )
                    total_migrated += 1
        except Exception as e:
            log.warning("Settings migration failed: %s", e)

        await db.commit()

    if total_migrated > 0:
        log.info("Legacy migration complete: %d rows migrated to guild_0_*", total_migrated)
    return total_migrated


# === Помощники для db.py — guild-scoped аналоги существующих функций ===

async def get_guild_setting(guild_id: int, key: str) -> str | None:
    """Получить guild-специфичную настройку."""
    table = guild_table(guild_id, "settings")
    async with _connect() as db:
        async with db.execute(f"SELECT value FROM {table} WHERE key = ?", (key,)) as cur:
            row = await cur.fetchone()
            return row[0] if row else None


async def set_guild_setting(guild_id: int, key: str, value: str | None, is_secret: bool = False) -> None:
    """Установить guild-специфичную настройку."""
    table = guild_table(guild_id, "settings")
    async with _connect() as db:
        await db.execute(
            f"INSERT INTO {table} (key, value, is_secret) VALUES (?, ?, ?) "
            f"ON CONFLICT(key) DO UPDATE SET value = excluded.value, is_secret = excluded.is_secret",
            (key, value, 1 if is_secret else 0),
        )
        await db.commit()


async def delete_guild_setting(guild_id: int, key: str) -> None:
    """Удалить guild-специфичную настройку."""
    table = guild_table(guild_id, "settings")
    async with _connect() as db:
        await db.execute(f"DELETE FROM {table} WHERE key = ?", (key,))
        await db.commit()
