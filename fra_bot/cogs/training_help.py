"""Discord side of the training help: reply to "how do I start a training?"
in every channel the bot can read, with a pointer to the request channel.
The detector lives in ``services/training_questions.py``, texts and cooldown
in ``services/training_help.py``.

Admins: ``!traininghelp`` (why does it (not) answer?), ``!traininghelp test
<message>`` and ``!traininghelp scan [days]`` (real questions from the chat).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import io
import logging

import discord
from discord.ext import commands

from ..services.training_help import COOLDOWN_SECONDS
from ..services.training_questions import asks_for_training, mentions_training
from .admin import is_fra_admin

log = logging.getLogger(__name__)

SCAN_DEFAULT_DAYS = 30
SCAN_MAX_DAYS = 365
#: Per channel; Discord hands out history 100 messages per request.
SCAN_MAX_MESSAGES = 10_000
SCAN_TIMEOUT_SECONDS = 20 * 60


class TrainingHelpCog(commands.Cog):
    def __init__(self, bot) -> None:
        self.bot = bot
        self.help = bot.training_help
        self._scan_lock = asyncio.Lock()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        settings = self.help.settings
        if not settings.discord_enabled or not settings.request_channel_id:
            return
        if (
            message.guild is None
            or message.webhook_id is not None
            or getattr(message.author, "bot", False)
        ):
            return
        if not asks_for_training(message.content):
            return
        person = f"discord:{message.author.id}"
        if not self.help.claim(person):
            log.info("training help: %s was answered in Discord less than an "
                     "hour ago", message.author.id)
            return
        try:
            await message.reply(
                self.help.discord_text(),
                allowed_mentions=discord.AllowedMentions(
                    everyone=False, users=False, roles=False, replied_user=True
                ),
            )
        except discord.HTTPException as exc:
            # No send permission here, or the question was deleted.
            self.help.release(person)
            log.warning("training help: could not reply in #%s: %s",
                        message.channel, exc)

    # -- diagnosis (admins) --------------------------------------------------

    @commands.group(name="traininghelp", invoke_without_command=True)
    @is_fra_admin()
    async def traininghelp(self, ctx: commands.Context) -> None:
        """Everything that decides whether a training question is answered."""
        await ctx.send(
            "🎓 **Training help status**\n" + "\n".join(await self._status(ctx))
        )

    async def _status(self, ctx) -> list[str]:
        cfg = self.bot.cfg
        settings = self.help.settings
        chat = self.bot.chat_sync

        def switch(on: bool, command: str) -> str:
            return "**on**" if on else f"**OFF** → `!fra set {command} on`"

        bridge_id = int(getattr(cfg.discord.channels, "chat_bridge", 0) or 0)
        lines = [
            "- Discord answers: "
            + switch(settings.discord_enabled, "training_help.discord_enabled"),
            f"- Discord answers point to: <#{int(settings.request_channel_id)}>",
            "- In-game answers: "
            + switch(settings.game_enabled, "training_help.game_enabled"),
            "- Chat bridge (needed in-game): "
            + switch(cfg.automation.chat.enabled, "chat.enabled")
            + ("" if bridge_id and self.bot.get_channel(bridge_id)
               else " ⚠️ bridge channel not set or not found"),
            "- Dry run: "
            + ("**ON, nothing is posted in-game** → `!fra set dry_run off`"
               if cfg.automation.dry_run else "off"),
            f"- Own game account: {await chat.own_account() or '(not learned yet)'}",
            f"- Same person: one answer per {COOLDOWN_SECONDS // 60} minutes "
            "(Discord and in-game counted apart)",
        ]
        left = self.help.cooldown_left(f"discord:{ctx.author.id}")
        if left:
            lines.append(
                f"- ⏳ You got an answer in Discord recently, the next one is "
                f"possible in {left // 60 + 1} min"
            )
        return lines

    @traininghelp.command(name="test")
    @is_fra_admin()
    async def traininghelp_test(self, ctx: commands.Context, *, text: str) -> None:
        """`!traininghelp test Can I get swat training`"""
        await ctx.send(
            "✅ I recognize that as a training question."
            if asks_for_training(text)
            else "❌ I do not recognize that as a training question."
        )

    @traininghelp.command(name="scan")
    @is_fra_admin()
    async def traininghelp_scan(
        self, ctx: commands.Context, days: int = SCAN_DEFAULT_DAYS
    ) -> None:
        """Search past Discord messages and mirrored game chat for messages
        about trainings; the lists go to the admin by DM."""
        if self._scan_lock.locked():
            await ctx.send("⏳ A scan is already running.")
            return
        days = max(1, min(int(days), SCAN_MAX_DAYS))
        async with self._scan_lock:
            await ctx.send(f"⏳ Searching the last {days} days, this can take a while…")
            hit: dict[str, int] = {}
            missed: dict[str, int] = {}
            notes: list[str] = []
            timed_out = False
            try:
                await asyncio.wait_for(
                    self._scan(ctx, days, hit, missed, notes), SCAN_TIMEOUT_SECONDS
                )
            except asyncio.TimeoutError:
                timed_out = True
                notes.append("Stopped after 20 minutes: not everything was read.")
            report = self._report(days, hit, missed, notes)
            try:
                # By DM: the lines can come from staff channels.
                await ctx.author.send(
                    "🎓 Training questions found in the chat.",
                    file=discord.File(
                        io.BytesIO(report.encode("utf-8")), "training-questions.txt"
                    ),
                )
            except discord.HTTPException:
                await ctx.send(
                    "⚠️ I could not DM you the result. Allow direct messages "
                    "from this server and run the scan again."
                )
                return
            await ctx.send(
                f"{'⏱️ Partly done' if timed_out else '✅ Done'}: "
                f"{sum(hit.values())} recognized, {sum(missed.values())} about "
                "trainings but not recognized. The list is in your DMs."
            )

    async def _scan(self, ctx, days: int, hit: dict, missed: dict,
                    notes: list[str]) -> None:
        after = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
        bridge_id = int(
            getattr(self.bot.cfg.discord.channels, "chat_bridge", 0) or 0
        )
        channels = [*ctx.guild.text_channels, *ctx.guild.threads]
        for channel in channels:
            # Only what both the bot and the admin may read.
            if not all(
                rights.view_channel and rights.read_message_history
                for rights in (channel.permissions_for(ctx.guild.me),
                               channel.permissions_for(ctx.author))
            ):
                continue
            count = 0
            try:
                # Newest first, so a very busy channel keeps its recent part.
                async for message in channel.history(
                    limit=SCAN_MAX_MESSAGES, after=after, oldest_first=False
                ):
                    count += 1
                    text = self._member_text(message, channel.id == bridge_id)
                    if not text:
                        continue
                    line = " ".join(text.split())[:300]
                    if asks_for_training(text):
                        hit[line] = hit.get(line, 0) + 1
                    elif mentions_training(text):
                        missed[line] = missed.get(line, 0) + 1
            except discord.HTTPException as exc:
                notes.append(f"#{channel.name}: could not be read ({exc})")
            if count >= SCAN_MAX_MESSAGES:
                notes.append(
                    f"#{channel.name}: only the newest {SCAN_MAX_MESSAGES} "
                    "messages were read"
                )

    @staticmethod
    def _member_text(message, is_bridge: bool) -> str:
        """What a member wrote: their own message, or in the bridge channel
        the game chat line the bot mirrored as an embed."""
        if not getattr(message.author, "bot", False):
            content = str(message.content or "").strip()
            return "" if content[:1] in ("!", "/") else content
        if not is_bridge:
            return ""
        for embed in message.embeds:
            for field in embed.fields:
                if field.name == "Message":
                    return str(field.value or "")
        return ""

    @staticmethod
    def _report(days: int, hit: dict, missed: dict, notes: list[str]) -> str:
        def block(title: str, found: dict) -> list[str]:
            lines = [f"{title} ({sum(found.values())})", ""]
            lines += [
                f"{count}x  {text}" for text, count in
                sorted(found.items(), key=lambda kv: (-kv[1], kv[0]))
            ]
            return [*lines, ""]

        lines = [f"Training questions, last {days} days", ""]
        lines += block("ABOUT TRAININGS BUT NOT RECOGNIZED", missed)
        lines += block("RECOGNIZED", hit)
        if notes:
            lines += ["NOTES", "", *notes]
        return "\n".join(lines)


async def setup(bot) -> None:
    await bot.add_cog(TrainingHelpCog(bot))
