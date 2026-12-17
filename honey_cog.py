"""v3.15 «Мёд» 🍯 — Discord-рантайм: фоновые задачи и события.

HoneyCog (подключается в main.py — без правок bot.py):
- «Поймай пчелу» #16: цикл постит пчелу в СЛУЧАЙНЫЙ публичный текстовый канал
  (видимый @everyone, не админский — для справедливости; v3.15.1 — раньше был
  фиксированный honey_bee_channel_id). На страницах панели пчела НЕ
  упоминается — сюрприз. Раунд живёт 30 минут, первые 3 успевших получают
  мёд (атомарный клейм в honey_economy.he_bee_claim, приз идемпотентен
  через dedupe_key).
  v3.16.1: пчела НЕ залетает в служебные каналы (цитатник, анонсы апдейтов —
  см. _BEE_EXCLUDED_CHANNEL_KEYS); к сообщению раунда с вероятностью
  BEE_FACT_PROBABILITY добавляется случайный факт о пчёлах из static/bee_facts.json.
  v3.18.0: тиры пчелы — обычная (80%, 5 мёда), редкая (15%, 50), легендарная
  (5%, 150); ловля — КНОПКОЙ в сообщении (custom_id 'bee:catch', слушатель
  on_interaction в этом коге), реакция больше не работает; события раундов
  пишутся в ленту honey_bee_feed (её читает /honey и внешний webhook
  POST /api/bee/event). Дефолтный интервал — 60 мин (было 240 — слишком
  редко, пчела почти не спавнилась).
- Лотерея «Улей» #14: еженедельный розыгрыш (воскресенье 20:00 UTC) —
  розыгрыш + анонс победителя с прозрачным RNG-сидом.
- Дивиденды #18: 1-го числа месяца — % от банка активным участникам.
- Ставки #15: расчёт открытых ставок по новому победителю колеса
  (polling таблицы winners + маркер honey_bets_last_winner_id — без
  врезки в wheel_routes; выигрыши ≤ 5 минут после крутки).
- Steam-бонус #8: идемпотентный бэкфилл юзерам с привязанным Steam
  (dedupe_key гарантирует разовость; работает и для старых привязок).
- v3.15.1: чистка вишлистов — просмотренные фильмы старше 7 дней
  удаляются (фильмы сбора помечаются просмотренными при появлении колеса,
  см. movienight_routes.api_collection_start_spin).

Настройки per-guild (guild_{id}_settings):
- honey_bee_interval_min — интервал между раундами пчелы (мин, дефолт 60
  с v3.18.0; было 240 — пчела спавнилась раз в ~4.5 часа)
  (v3.15.1: канал пчелы больше не настраивается — он случайный публичный)
- honey_announce_channel_id — анонсы лотереи/дивидендов/ставок
- honey_dividend_percent — % дивидендов (дефолт 5)
- honey_bets_last_winner_id — служебный маркер расчёта ставок (тех.)
"""
from __future__ import annotations

import json
import logging
import random
from datetime import datetime
from pathlib import Path

import aiosqlite
import discord
from discord.ext import commands, tasks

import db
import honey_economy as he
from config import settings

log = logging.getLogger("honey")

# v3.16.1: каналы, в которых пчела НЕ спавнится — служебные (цитатник, анонсы).
# Пчела — развлечение; постить её в цитатник или ленту анонсов апдейтов
# неуместно. ID этих каналов читаются из guild-настроек в рантайме.
_BEE_EXCLUDED_CHANNEL_KEYS = (
    "channel_quotes_id",          # #цитатник — авто-захват цитат
    "channel_updates_id",         # анонсы обновлений бота (changelog)
    "channel_admin_updates_id",   # админские анонсы обновлений
    "honey_announce_channel_id",  # анонсы лотереи/дивидендов/ставок
)

# v3.16.1: факты о пчёлах — случайная приписка к сообщению раунда.
# Файл грузится ОДИН раз при импорте модуля (не на каждый раунд).
# Если файла нет / он битый — список пустой и фича тихо отключается.
_BEE_FACTS_PATH = Path(__file__).resolve().parent / "static" / "bee_facts.json"
# Вероятность, что к раунду добавится факт (не на каждом раунде — чтобы не приедалось).
BEE_FACT_PROBABILITY = 0.5


def _load_bee_facts() -> list[str]:
    try:
        with open(_BEE_FACTS_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            facts = [str(x).strip() for x in data if str(x).strip()]
            log.info("bee facts loaded: %d", len(facts))
            return facts
        log.warning("bee facts file is not a list: %s", _BEE_FACTS_PATH)
    except FileNotFoundError:
        log.warning("bee facts file not found: %s", _BEE_FACTS_PATH)
    except Exception as e:
        log.warning("bee facts load failed: %s", e)
    return []


BEE_FACTS: list[str] = _load_bee_facts()


def _bee_fact_suffix() -> str:
    """Случайная приписка-факт к сообщению пчелы (или пусто).

    С вероятностью BEE_FACT_PROBABILITY добавляет случайный факт в формате
    blockquote. Пусто, если фактов нет или не выпала вероятность.
    """
    if not BEE_FACTS or random.random() >= BEE_FACT_PROBABILITY:
        return ""
    fact = random.choice(BEE_FACTS)
    return f"\n\n> 💡 А пока ты реагируешь, знай: {fact}"


# v3.18.0: custom_id кнопки «Поймать пчелу» в сообщении раунда. Один общий
# для всех раундов — раунд ищется по (channel_id, message_id) интеракции
# через he_bee_open_by_message, поэтому кнопка переживает рестарт бота
# (клики ловит on_interaction в этом коге, экземпляр View не обязан жить).
BEE_CATCH_CUSTOM_ID = "bee:catch"


def _bee_tier_line(tier: str) -> str:
    """Первая строка сообщения раунда — по тиру (эмодзи + подпись тира)."""
    cfg = he.he_bee_tier_cfg(tier)
    if tier == "legendary":
        return f"{cfg['emoji']} **ПОЙМАЙ ПЧЕЛУ — ЛЕГЕНДАРНАЯ!**"
    if tier == "rare":
        return f"{cfg['emoji']} **Поймай пчелу — редкая!**"
    return f"{cfg['emoji']} **Поймай пчелу!**"


async def _approved_guilds() -> list[int]:
    """ID апрувнутых гильдий (реестр guilds)."""
    async with aiosqlite.connect(settings.database_path) as conn:
        async with conn.execute(
            "SELECT guild_id FROM guilds WHERE approved = 1") as cur:
            rows = await cur.fetchall()
    return [int(r[0]) for r in rows]


def _fmt_discord_ids(ids: list[int]) -> str:
    return ", ".join(f"<@{i}>" for i in ids)


class HoneyCog(commands.Cog):
    """Экономика мёда: пчела, лотерея, дивиденды, ставки, Steam-бонус."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._dividends_last_month: dict[int, str] = {}  # guild_id -> YYYY-MM
        self.bee_loop.start()
        self.maintenance_loop.start()
        log.info("HoneyCog loaded (bee + maintenance loops)")

    def cog_unload(self) -> None:
        self.bee_loop.cancel()
        self.maintenance_loop.cancel()

    # ---------- Каналы ----------

    async def _channel(self, guild_id: int, key: str) -> discord.abc.Messageable | None:
        ch_id = await db.g_get_setting(guild_id, key)
        if not ch_id or not str(ch_id).isdigit():
            return None
        return self.bot.get_channel(int(ch_id))

    async def _bee_excluded_channel_ids(self, guild_id: int) -> set[int]:
        """v3.16.1: ID служебных каналов, где пчела не спавнится.

        Собирает ID из guild-настроек (цитатник, анонсы апдейтов/админ-анонсы,
        анонсы мёда). Ненастроенные/невалидные ключи просто пропускаются.
        """
        excluded: set[int] = set()
        for key in _BEE_EXCLUDED_CHANNEL_KEYS:
            ch_id = await db.g_get_setting(guild_id, key)
            if ch_id and str(ch_id).isdigit():
                excluded.add(int(ch_id))
        return excluded

    def _random_public_channel(
        self, guild: discord.Guild,
        exclude_ids: set[int] | None = None,
    ) -> discord.abc.Messageable | None:
        """v3.15.1: случайный ПУБЛИЧНЫЙ текстовый канал гильдии для пчелы.

        Публичный = @everyone может его видеть (view_channel). Админские каналы,
        где @everyone не имеет доступа, исключаются — чтобы у всех участников
        был равный шанс поймать пчелу (справедливость). Бот должен уметь
        постить. Возвращает None, если подходящих каналов нет.

        v3.16.1: exclude_ids — служебные каналы (цитатник, анонсы), в которые
        пчела не должна залетать (см. _bee_excluded_channel_ids).
        """
        exclude_ids = exclude_ids or set()
        everyone = guild.default_role
        me = guild.me
        candidates: list[discord.TextChannel] = []
        for ch in guild.text_channels:
            try:
                if ch.id in exclude_ids:
                    continue  # служебный канал (цитатник/анонсы) — мимо
                if not ch.permissions_for(everyone).view_channel:
                    continue  # админский/приватный канал — мимо
                if me and not ch.permissions_for(me).send_messages:
                    continue  # бот не может постить
            except Exception:
                continue
            candidates.append(ch)
        return random.choice(candidates) if candidates else None

    # ---------- «Поймай пчелу» (#16): постинг раундов ----------

    @tasks.loop(minutes=15)
    async def bee_loop(self) -> None:
        """Каждые 15 минут проверяет интервалы по гильдиям.

        Раунд запускается не чаще honey_bee_interval_min (дефолт 60 с v3.18.0 —
        было 240, пчела почти не спавнилась) — кулдаун между раундами из
        скоупа. Плюс лёгкий рандом-джиттер, чтобы пчела не прилетала по
        расписанию до минуты.
        v3.15.1: пчела прилетает в СЛУЧАЙНЫЙ публичный текстовый канал —
        в каком именно канале её ловить, заранее не знает никто.
        """
        try:
            for guild_id in await _approved_guilds():
                try:
                    guild = self.bot.get_guild(int(guild_id))
                    if guild is None:
                        continue
                    interval = await db.g_get_setting(guild_id, "honey_bee_interval_min")
                    interval_min = int(interval) if interval and interval.isdigit() else 60
                    # кулдаун: недавний открытый раунд — не постим новый
                    if await he.he_bee_has_open_recent(guild_id, interval_min):
                        continue
                    if random.random() < 0.15:  # джиттер: пропускаем тик
                        continue
                    excluded = await self._bee_excluded_channel_ids(guild_id)
                    channel = self._random_public_channel(guild, excluded)
                    if channel is None:
                        continue
                    await self._post_bee_round(guild_id, channel)
                except Exception as e:
                    log.warning("bee_loop guild %s failed: %s", guild_id, e, exc_info=True)
        except Exception as e:
            log.error("bee_loop failed: %s", e, exc_info=True)

    @bee_loop.before_loop
    async def _wait_bee(self) -> None:
        await self.bot.wait_until_ready()

    async def _post_bee_round(self, guild_id: int,
                              channel: discord.abc.Messageable) -> None:
        """v3.18.0: постит раунд с тиром (80/15/5) и КНОПКОЙ ловли.

        Тир определяет награду (5/50/150) и вид сообщения (эмодзи/подпись).
        Ловля — кнопкой (custom_id BEE_CATCH_CUSTOM_ID): клики обрабатывает
        on_interaction, поэтому кнопка работает и после рестарта бота.
        """
        tier = he.he_bee_tier_roll()
        cfg = he.he_bee_tier_cfg(tier)
        view = discord.ui.View(timeout=None)
        view.add_item(discord.ui.Button(
            style=discord.ButtonStyle.success, label="Поймать пчелу",
            emoji="🐝", custom_id=BEE_CATCH_CUSTOM_ID))
        try:
            message = await channel.send(
                _bee_tier_line(tier) + "\n"
                f"Первые **{he.HONEY_BEE_WINNERS}** нажавшие кнопку под этим сообщением "
                f"получают по **{cfg['reward']} мёда** 🍯\n"
                f"_(раунд живёт {he.HONEY_BEE_WINDOW_MIN} минут)_"
                + _bee_fact_suffix(),
                view=view)
        except Exception as e:
            log.warning("bee round post failed guild %s: %s", guild_id, e)
            return
        round_id = await he.he_bee_round_create(guild_id, channel.id, message.id, tier)
        await he.he_bee_feed_add(guild_id, "spawned", tier=tier, round_id=round_id)
        log.info("bee round posted: guild=%s channel=%s message=%s tier=%s",
                 guild_id, channel.id, message.id, tier)

    async def manual_bee_launch(self, guild_id: int) -> dict:
        """v3.16.0: ручной запуск пчелы — Матка из админ-вкладки «Мёд».

        Та же механика, что у автоматического раунда: случайный ПУБЛИЧНЫЙ
        текстовый канал (виден всем — справедливость), обычные призы.
        v3.18.2: перед запуском закрываем ПРОТУХШИЕ раунды (старше окна
        HONEY_BEE_WINDOW_MIN) — раньше ЛЮБОЙ open-раунд блокировал запуск
        навечно, если maintenance-луп их не закрыл (бот лежал / луп упал):
        «раунд ещё идёт» при пчеле, запущенной 3 дня назад. Блокирует
        запуск только ЖИВОЙ раунд (моложе окна). Кулдаун
        `honey_bee_interval_min` ручной запуск сознательно обходит
        (в этом и смысл «запустить сейчас»).
        Возвращает {ok, channel_id?, error?, recovered?}.
        """
        guild = self.bot.get_guild(int(guild_id))
        if guild is None:
            return {"ok": False, "error": "guild not found"}
        # v3.18.2: самовозврат протухших раундов (в ленту — timeout, пост — в утиль)
        recovered = 0
        for rnd in await he.he_bee_stale_rounds(guild_id):
            claims = await he.he_bee_close_round(guild_id, rnd["id"])
            await he.he_bee_feed_add(
                guild_id, "timeout", tier=rnd.get("tier") or "common",
                amount=len(claims), round_id=rnd["id"])
            await self._delete_bee_post(self.bot, guild_id, rnd,
                                        content=f"⌛ Пчела улетела — успели "
                                                f"{len(claims)}/"
                                                f"{he.HONEY_BEE_WINNERS}.")
            recovered += 1
        if recovered:
            log.info("manual bee launch recovered %d stale round(s) guild=%s",
                     recovered, guild_id)
        if await he.he_bee_has_open_recent(guild_id, he.HONEY_BEE_WINDOW_MIN):
            return {"ok": False, "error": "bee_already_flying"}
        excluded = await self._bee_excluded_channel_ids(guild_id)
        channel = self._random_public_channel(guild, excluded)
        if channel is None:
            return {"ok": False, "error": "no_public_channel"}
        await self._post_bee_round(guild_id, channel)
        return {"ok": True, "channel_id": channel.id, "recovered": recovered}

    # ---------- v3.18.0: ловля пчелы КНОПКОЙ (была реакция 🐝) ----------

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction) -> None:
        """Клик кнопки «Поймать пчелу» — первые 3 получают мёд по тиру раунда.

        Кнопка у всех раундов один custom_id (BEE_CATCH_CUSTOM_ID), раунд
        ищется по (channel_id, message_id) интеракции — переживает рестарты.
        Заменяет on_raw_reaction_add из v3.15 (реакцию больше не слушаем).
        """
        try:
            if interaction.type is not discord.InteractionType.component:
                return
            data = interaction.data or {}
            if data.get("custom_id") != BEE_CATCH_CUSTOM_ID:
                return
            if interaction.guild_id is None or interaction.user.bot:
                return
            channel = interaction.channel
            message = interaction.message
            if channel is None or message is None:
                return
            guild_id = int(interaction.guild_id)
            rnd = await he.he_bee_open_by_message(guild_id, channel.id, message.id)
            if not rnd:
                await interaction.response.send_message(
                    "Эта пчела уже улетела 🐝💨", ephemeral=True)
                return
            position = await he.he_bee_claim(guild_id, rnd["id"], interaction.user.id)
            if position is None:
                await interaction.response.send_message(
                    "Слоты уже заняты или ты уже поймал эту пчелу 🐝",
                    ephemeral=True)
                return
            tier = rnd.get("tier") or "common"
            reward = he.he_bee_tier_cfg(tier)["reward"]
            granted = await he.he_bee_prize(guild_id, rnd["id"], interaction.user.id, tier)
            if granted:
                await he.he_bee_feed_add(guild_id, "caught", tier=tier,
                                         user_discord_id=interaction.user.id,
                                         amount=reward, round_id=rnd["id"])
                log.info("bee prize: guild=%s user=%s round=%s pos=%s tier=%s",
                         guild_id, interaction.user.id, rnd["id"], position, tier)
            if position >= he.HONEY_BEE_WINNERS:
                # тройка укомплектована — закрываем и УДАЛЯЕМ пост раунда
                claims = await he.he_bee_close_round(guild_id, rnd["id"])
                winners = [c["user_discord_id"] for c in claims]
                # победители уже видели свои ephemeral-подтверждения; пост
                # с кнопкой больше не нужен — удаляем (v3.18.2)
                await self._delete_bee_post(
                    interaction.client, guild_id, rnd,
                    content=message.content +
                    f"\n\n🏆 **Пчела поймана!** Победители: "
                    f"{_fmt_discord_ids(winners)} (+{reward} мёда каждому)")
                try:
                    await interaction.response.defer()
                except Exception:
                    pass
            else:
                await interaction.response.send_message(
                    f"Поймал! Позиция {position}/{he.HONEY_BEE_WINNERS} — "
                    f"**+{reward} мёда** 🍯", ephemeral=True)
        except Exception as e:
            log.error("on_interaction (bee catch) failed: %s", e, exc_info=True)

    # ---------- Maintenance: лотерея, дивиденды, ставки, Steam, пчёлы ----------

    @tasks.loop(minutes=5)
    async def maintenance_loop(self) -> None:
        """Раз в 5 минут по каждой гильдии:
        - закрывает протухшие раунды пчелы (окно 30 мин);
        - рассчитывает открытые ставки по новому победителю колеса;
        - начисляет Steam-бонус юзерам с привязанным профилем (идемпотентно);
        - проводит лотерею (draw_at прошло) и дивиденды (1-е число);
        - v3.15.1: чистит вишлисты — просмотренные фильмы старше 7 дней
          исчезают (фильмы сбора помечаются при появлении колеса).
        """
        try:
            now = datetime.utcnow()
            for guild_id in await _approved_guilds():
                try:
                    await self._close_stale_bee_rounds(guild_id)
                    await self._maybe_settle_bets(guild_id)
                    await self._maybe_steam_bonuses(guild_id)
                    await self._maybe_draw_lottery(guild_id, now)
                    # v3.20.8: напоминание о близком розыгрыше — только юзерам
                    # с билетами (в других случаях — тишина), дедуп по раунду
                    try:
                        import api_notifications
                        await api_notifications.push_lottery_reminder(guild_id, now)
                    except Exception as e:
                        log.warning("lottery reminder guild %s failed: %s", guild_id, e)
                    await self._maybe_pay_dividends(guild_id, now)
                    await self._watchlist_cleanup(guild_id)
                except Exception as e:
                    log.warning("honey maintenance guild %s failed: %s",
                                guild_id, e, exc_info=True)
        except Exception as e:
            log.error("honey maintenance_loop failed: %s", e, exc_info=True)

    @maintenance_loop.before_loop
    async def _wait_maintenance(self) -> None:
        await self.bot.wait_until_ready()

    async def _delete_bee_post(self, client, guild_id: int, rnd: dict,
                               content: str | None = None) -> None:
        """v3.18.2: удалить пост завершённого раунда пчелы из канала.

        Пост с кнопкой живёт только пока жив раунд — после завершения
        (тройка собрана / таймаут / самовозврат) он удаляется: канал не
        копит мёртвые сообщения с нерабочей кнопкой. Удаление — best
        effort: сообщение может быть уже удалено (модератором/фильтром)
        или нет прав — тогда лог-варнинг, раунд от этого не «вскрывается».
        content (если передан) отправляется заменяющим сообщением ДО
        удаления — финальный счёт раунда остаётся в канале.
        """
        try:
            channel = client.get_channel(rnd["channel_id"])
            if channel is None:
                channel = await client.fetch_channel(rnd["channel_id"])
            if content:
                await channel.send(content)
            msg = await channel.fetch_message(rnd["message_id"])
            await msg.delete()
        except Exception as e:
            log.warning("bee post delete failed (round %s): %s", rnd.get("id"), e)

    async def _close_stale_bee_rounds(self, guild_id: int) -> None:
        """Раунды пчелы старше окна — закрыть, удалить пост из канала."""
        for rnd in await he.he_bee_stale_rounds(guild_id):
            claims = await he.he_bee_close_round(guild_id, rnd["id"])
            await he.he_bee_feed_add(
                guild_id, "timeout", tier=rnd.get("tier") or "common",
                amount=len(claims), round_id=rnd["id"])
            await self._delete_bee_post(
                self.bot, guild_id, rnd,
                content=f"⌛ Пчела улетела — успели {len(claims)}/"
                        f"{he.HONEY_BEE_WINNERS}.")

    # ---------- v3.15.1: чистка вишлиста ----------

    async def _watchlist_cleanup(self, guild_id: int) -> None:
        """Просмотренные фильмы старше 7 дней исчезают из вишлиста.

        Фильмы сбора помечаются is_watched при появлении колеса
        (movienight_routes.api_collection_start_spin); через неделю записи
        удаляются совсем — вишлист не копит «мёртвые» позиции.
        """
        try:
            removed = await db.g_watchlist_cleanup(guild_id)
            if removed:
                log.info("watchlist cleanup: guild=%s removed=%d", guild_id, removed)
        except Exception as e:
            log.warning("watchlist cleanup guild %s failed: %s", guild_id, e)

    # ---------- #15: расчёт ставок по победителю колеса ----------

    async def _last_real_winner(self, guild_id: int) -> tuple[int, str] | None:
        """Последний НЕ-тестовый победитель колеса: (id, lot_name).
        v3.15.1: использует db.g_get_last_real_winner (общая функция —
        она же служит окну приёма ставок he_bets_round_open).
        """
        w = await db.g_get_last_real_winner(guild_id)
        return (w["id"], w["lot_name"]) if w else None

    async def _maybe_settle_bets(self, guild_id: int) -> None:
        """Рассчитать открытые ставки, если появился новый победитель колеса.

        Маркер honey_bets_last_winner_id в guild settings — какой победитель
        уже обработан. Прием ставок при недавнем победителе (< 60 мин)
        блокируется в /api/honey/bets/place — ставки на известного
        победителя невозможны, гонок нет.
        """
        open_bets = await he.he_bets_open(guild_id)
        last = await self._last_real_winner(guild_id)
        marker_str = await db.g_get_setting(guild_id, "honey_bets_last_winner_id")
        marker = int(marker_str) if marker_str and marker_str.isdigit() else None

        if last is None:
            return
        if not open_bets["bets"]:
            if marker != last[0]:  # догоняем маркер без расчёта
                await db.g_set_setting(guild_id, "honey_bets_last_winner_id",
                                       str(last[0]))
            return
        if marker == last[0]:
            return  # победителя с момента ставок ещё не было

        result = await he.he_bets_settle(guild_id, last[1])
        await db.g_set_setting(guild_id, "honey_bets_last_winner_id", str(last[0]))
        if result.get("bets"):
            log.info("bets settled: guild=%s winner=%r bets=%d pool=%d "
                     "commission=%d payouts=%d",
                     guild_id, last[1], result["bets"], result["pool"],
                     result["commission"], len(result["payouts"]))
            winners = [p["user_discord_id"] for p in result["payouts"]]
            await self._announce(
                guild_id,
                f"🎡 **Расчёт ставок!** Победил «{last[1]}» — пул "
                f"**{result['pool']} мёда**. Комиссия 10% "
                f"({result['commission']}) → в банк сервера. "
                f"Выигрыши: {_fmt_discord_ids(winners) if winners else 'никто'}")

    # ---------- #8: Steam-бонус (идемпотентный бэкфилл) ----------

    async def _maybe_steam_bonuses(self, guild_id: int) -> None:
        """Разовый бонус 30 мёда всем юзерам с привязанным Steam-профилем.

        Хук не в /api/profile/steam (web.py не трогаем): идемпотентность
        гарантирует dedupe_key `steam_bonus:{uid}` — работающие привязки
        (в т.ч. сделанные до v3.15) получают бонус при первом проходе,
        задвоение исключено.
        """
        async with aiosqlite.connect(settings.database_path) as conn:
            async with conn.execute(
                "SELECT discord_id FROM users "
                "WHERE steam_id64 IS NOT NULL AND steam_id64 != ''") as cur:
                rows = await cur.fetchall()
        for (uid,) in rows:
            if await he.he_steam_bonus(guild_id, int(uid)):
                log.info("steam bonus granted: guild=%s user=%s", guild_id, uid)

    # ---------- #14: лотерея ----------

    async def _announce(self, guild_id: int, content: str) -> None:
        channel = await self._channel(guild_id, "honey_announce_channel_id")
        if channel is None:
            return
        try:
            await channel.send(content)
        except Exception as e:
            log.warning("honey announce failed guild %s: %s", guild_id, e)

    async def _maybe_draw_lottery(self, guild_id: int, now: datetime) -> None:
        result = await he.he_lottery_draw_due(guild_id, now)
        if not result:
            return
        if result.get("rolled"):
            await self._announce(
                guild_id,
                "🎟️ **Лотерея «Улей»** — участников меньше минимума "
                f"({he.LOTTERY_MIN_PARTICIPANTS}), билеты возвращены. "
                "Розыгрыш переносится на следующую неделю.")
            return
        winner, prize = result["winner"], result["prize"]
        await self._announce(
            guild_id,
            f"🎟️ **Лотерея «Улей» — розыгрыш!**\n"
            f"Победитель: <@{winner}> — **+{prize} мёда** 🍯\n"
            f"Билетов в розыгрыше: {result['tickets']}\n"
            f"Прозрачный RNG: `seed={result['seed']}` → roll "
            f"`{result['roll']} % {result['tickets']}` — победитель "
            "пересчитывается по этим данным.")

    # ---------- #18: дивиденды ----------

    async def _maybe_pay_dividends(self, guild_id: int, now: datetime) -> None:
        month_key = f"{now:%Y-%m}"
        if now.day != 1:
            return
        if self._dividends_last_month.get(guild_id) == month_key:
            return
        percent = await db.g_get_setting(guild_id, "honey_dividend_percent")
        percent = int(percent) if percent and percent.isdigit() \
            else he.DIVIDEND_PERCENT_DEFAULT
        result = await he.he_dividends_run(guild_id, percent=percent, now=now)
        self._dividends_last_month[guild_id] = month_key
        if result.get("paid"):
            await self._announce(
                guild_id,
                f"🍯 **Дивиденды от банка!**\n"
                f"Активным участникам ({result['users']}) выплачено по "
                f"**{result['per_user']} мёда** — {result['percent']}% банка сервера.")
        else:
            # банк пуст/мал — тихо (анонс не нужен)
            log.info("dividends skipped guild %s: %s", guild_id, result)
