"""Alliance chat ↔ Discord bridge (reference bot: chatmanager).

Game → Discord: poll ``/alliance_chats`` and mirror new messages into the
bridge channel as embeds. The FIRST pass only baselines (marks current
history seen) so enabling the bridge never floods the channel with
history. Messages we ourselves relayed into the game are recognised via
the echo memory and skipped — no double posting.

Discord → game: every human message in the bridge channel is relayed into
the alliance chat as ``[DiscordName] text``, spaced at least 30 s apart
(the reference bot's anti-spam), honouring the global dry_run switch
(🚫 reaction instead of a game post) and flagging failures with ⚠️.
"""

from __future__ import annotations

import logging

import discord
from discord.ext import commands, tasks

from ..mc.errors import MissionChiefError
from ..mc.parsers.chat import (
    ChatMessage,
    discord_timestamp,
    mission_link_markdown,
    truncate_embed_value,
)
from .admin import is_fra_admin

log = logging.getLogger(__name__)

#: The reference bot polled every 30 s; never faster.
MIN_POLL_SECONDS = 30


class ChatBridgeCog(commands.Cog):
    def __init__(self, bot) -> None:
        self.bot = bot
        self.chat = bot.chat_sync
        interval = max(
            MIN_POLL_SECONDS, int(bot.cfg.automation.chat.interval_seconds)
        )
        self.sync_loop.change_interval(seconds=interval)
        self.sync_loop.start()

    def cog_unload(self) -> None:
        self.sync_loop.cancel()

    # -- config helpers ----------------------------------------------------

    def _channel(self):
        channel_id = int(
            getattr(self.bot.cfg.discord.channels, "chat_bridge", 0) or 0
        )
        return self.bot.get_channel(channel_id) if channel_id else None

    @property
    def _enabled(self) -> bool:
        return bool(self.bot.cfg.automation.chat.enabled)

    # -- game → Discord ------------------------------------------------------

    @tasks.loop(seconds=MIN_POLL_SECONDS)
    async def sync_loop(self) -> None:
        if not self._enabled or self._channel() is None:
            return
        try:
            await self._sync_once()
        except MissionChiefError as exc:
            # Includes a tripped circuit breaker: skip quietly, next tick
            # retries — chat is a live feed, not a queue to drain.
            log.info("chat bridge: sync pass skipped (%s)", exc)
        except Exception:
            log.exception("chat bridge: sync pass failed")

    @sync_loop.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    async def _sync_once(self) -> dict:
        messages = await self.chat.fetch_history()
        if not messages:
            return {"seen": 0, "posted": 0, "skipped_echoes": 0}
        last_seen = await self.chat.last_seen()
        newest = max(m.chat_id for m in messages)
        if last_seen <= 0:
            # Baseline: mark history seen, never replay it into Discord.
            await self.chat.set_last_seen(newest)
            return {"seen": len(messages), "posted": 0, "skipped_echoes": 0}

        channel = self._channel()
        fresh = [m for m in messages if m.chat_id > last_seen]
        posted = skipped = 0
        questions: list[ChatMessage] = []
        missions = None  # chat id -> shared mission; fetched once, lazily
        for message in fresh:
            if await self.chat.is_own_account(message.username):
                # Our own game account only ever says what we relayed from
                # Discord — mirroring it back is always a duplicate, even
                # when the echo memory has expired.
                skipped += 1
                # The owner may also play on this account: a question typed
                # in the game itself (not relayed, not a bot post) still
                # deserves the training answer.
                if not await self.chat.consume_echo(
                    message.message
                ) and not message.message.lstrip().startswith("["):
                    questions.append(message)
            elif await self.chat.consume_echo(message.message):
                skipped += 1
                # The author of a message WE relayed is our own account:
                # remember it, so own posts are skipped forever after —
                # not just within the echo memory's TTL.
                await self.chat.learn_own_account(message.username)
            else:
                if channel is None:
                    break  # keep the watermark so nothing is lost
                if missions is None:
                    missions = await self._chat_missions()
                mission = missions.get(message.chat_id)
                link = (
                    mission_link_markdown(
                        mission, self.chat.mission_url(mission.mission_id)
                    )
                    if mission is not None else None
                )
                await channel.send(
                    embed=self._embed(message, mission_link=link),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                posted += 1
                questions.append(message)
            last_seen = max(last_seen, message.chat_id)
            await self.chat.set_last_seen(last_seen)
        # After mirroring: the answer may wait for the game-chat spacing.
        helper = getattr(self.bot, "training_help", None)
        if helper is not None and questions:
            await helper.answer_game(questions, from_mission=set(missions or {}))
        return {"seen": len(fresh), "posted": posted, "skipped_echoes": skipped}

    async def _chat_missions(self) -> dict:
        """Mission links for this pass's messages. Only fetched when there is
        something to post (the main page is ~3 MB); a failure posts the
        messages without links rather than holding them back."""
        try:
            return await self.chat.fetch_chat_missions()
        except MissionChiefError as exc:
            log.info("chat bridge: mission links unavailable (%s)", exc)
            return {}

    @staticmethod
    def _embed(
        message: ChatMessage, *, mission_link: str | None = None
    ) -> discord.Embed:
        embed = discord.Embed(
            title="MissionChief Alliance Chat",
            colour=discord.Colour.blue(),
        )
        embed.add_field(name="Name", value=message.username, inline=True)
        embed.add_field(
            name="Time", value=discord_timestamp(message.timestamp), inline=False
        )
        embed.add_field(
            name="Message", value=truncate_embed_value(message.message), inline=False
        )
        if mission_link:
            embed.add_field(
                name="Mission", value=truncate_embed_value(mission_link),
                inline=False,
            )
        embed.set_footer(text=f"MissionChief chat ID: {message.chat_id}")
        return embed

    # -- Discord → game ------------------------------------------------------

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if getattr(message.author, "bot", False):
            return
        channel = self._channel()
        if channel is None or message.channel.id != channel.id:
            return
        if not self._enabled:
            return
        parts = [str(message.content or "").strip()]
        parts += [a.url for a in getattr(message, "attachments", [])]
        body = " ".join(p for p in parts if p).strip()
        if not body:
            return
        if self.bot.cfg.automation.dry_run:
            await self._react(message, "🚫")
            log.info("chat bridge: dry-run, NOT relaying %r", body[:80])
            return
        username = getattr(message.author, "display_name", None) or str(message.author)
        try:
            await self.chat.send_from_discord(str(username), body)
        except (MissionChiefError, ValueError) as exc:
            log.warning("chat bridge: relay to game failed: %s", exc)
            await self._react(message, "⚠️")

    @staticmethod
    async def _react(message: discord.Message, emoji: str) -> None:
        try:
            await message.add_reaction(emoji)
        except discord.HTTPException:
            pass

    # -- diagnosis (admins) ---------------------------------------------------

    @commands.group(name="chatbridge", invoke_without_command=True)
    @is_fra_admin()
    async def chatbridge(self, ctx: commands.Context) -> None:
        """Bridge status + a LIVE fetch test, so 'no messages showing'
        pinpoints itself: config, fetch, parse or just the baseline."""
        channel = self._channel()
        channel_id = int(
            getattr(self.bot.cfg.discord.channels, "chat_bridge", 0) or 0
        )
        last_seen = await self.chat.last_seen()
        lines = [
            f"- Enabled: **{'on' if self._enabled else 'OFF'}**"
            + ("" if self._enabled else " → `!fra set chat.enabled on`"),
            f"- Channel: {'<#%d>' % channel_id if channel_id else '**not set**'}"
            + (" (⚠️ id set but channel NOT found — wrong id or no access)"
               if channel_id and channel is None else "")
            + ("" if channel_id else " → `!fra set chat_bridge #kanaal`"),
            f"- Poll interval: {int(self.sync_loop.seconds or 0)}s "
            f"(loop {'running' if self.sync_loop.is_running() else '**NOT RUNNING**'})",
            f"- Last seen chat id: `{last_seen}`"
            + (" — baseline pending: the NEXT pass marks history seen, then "
               "only NEW game messages appear" if last_seen <= 0 else ""),
            f"- Own game account: "
            f"{await self.chat.own_account() or '*(not learned yet — learns on the first relayed message)*'}",
        ]
        try:
            messages = await self.chat.fetch_history()
            newest = max((m.chat_id for m in messages), default=0)
            lines.append(
                f"- Live fetch: **{len(messages)} messages parsed**, "
                f"newest id `{newest}`"
            )
            if messages and last_seen > 0:
                fresh = sum(1 for m in messages if m.chat_id > last_seen)
                lines.append(
                    f"- Unposted (newer than watermark): **{fresh}** — "
                    "these post on the next pass"
                )
            if not messages:
                lines.append(
                    "  ⚠️ ZERO messages parsed — either the alliance chat is "
                    "empty, or the page layout changed (check the logs)."
                )
        except MissionChiefError as exc:
            lines.append(f"- Live fetch FAILED: {exc}")
        await ctx.send("🌉 **Chat bridge status**\n" + "\n".join(lines)[:1800])

    @chatbridge.command(name="sync")
    @is_fra_admin()
    async def chatbridge_sync(self, ctx: commands.Context) -> None:
        """Run one game→Discord pass right now and report what happened."""
        if self._channel() is None:
            await ctx.send("⚠️ No bridge channel — `!fra set chat_bridge #kanaal` first.")
            return
        try:
            result = await self._sync_once()
        except MissionChiefError as exc:
            await ctx.send(f"❌ Sync failed: {exc}")
            return
        await ctx.send(
            f"✅ Sync pass: {result['seen']} new seen, {result['posted']} "
            f"posted, {result['skipped_echoes']} own echoes skipped."
        )

    @chatbridge.command(name="reset")
    @is_fra_admin()
    async def chatbridge_reset(self, ctx: commands.Context) -> None:
        """Reset the watermark: the next pass re-baselines (marks current
        history seen; nothing is replayed)."""
        await self.chat.reset_watermark()
        await ctx.send(
            "↩️ Watermark reset — the next pass baselines on the current "
            "history; only messages AFTER that appear in Discord."
        )


async def setup(bot) -> None:
    await bot.add_cog(ChatBridgeCog(bot))
