"""Discord side of the training help: reply to "how do I start a training?"
in every channel the bot can read, with a pointer to the request channel.
Detector, texts and cooldown live in ``services/training_help.py``."""

from __future__ import annotations

import logging

import discord
from discord.ext import commands

from ..services.training_help import asks_for_training

log = logging.getLogger(__name__)


class TrainingHelpCog(commands.Cog):
    def __init__(self, bot) -> None:
        self.bot = bot
        self.help = bot.training_help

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
            log.info("training help: could not reply in #%s: %s",
                     message.channel, exc)


async def setup(bot) -> None:
    await bot.add_cog(TrainingHelpCog(bot))
