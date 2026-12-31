"""Everything an admin has to act on ends up in ONE Discord channel.

``discord.channels.admin_actions`` is that channel. Three ways in:

* ``bot.notify_action(...)`` / decision cards posted to
  :func:`action_channel` — the code knows an admin is needed;
* :class:`ActionLine` — a service returning report lines marks the ones
  that need a human; ``bot.notify_report`` sends those to the action
  channel and the rest to the admin log;
* :class:`ErrorAlertHandler` — every ERROR log record. The rule for the
  whole code base: ``log.error`` / ``log.exception`` means "somebody has
  to look at this", ``log.warning`` means "handled, or retried by itself".
  Pass ``extra=NO_ALERT`` when the same event is already reported.

Repeats are held back per key (see ``bot.notify_action``), so a broken job
does not fill the channel.
"""

from __future__ import annotations

import collections
import logging
import re
import traceback

import aiohttp
import discord

from .pacing import CircuitOpenError

#: ``log.error(..., extra=NO_ALERT)``: log only, already reported elsewhere.
NO_ALERT = {"admin_alert": False}

#: The same problem is repeated at most once per this many hours.
REPEAT_HOURS = 24.0

#: Room for the heading inside Discord's 2000-character message limit.
CHUNK_CHARS = 1800

#: Problems that pass by themselves: MissionChief traffic is paused, or
#: Discord / a site was briefly unreachable. Nothing for an admin to do.
_TRANSIENT = (
    CircuitOpenError, discord.DiscordServerError, aiohttp.ClientConnectionError,
)

#: discord.py reports crashes in OUR loops, commands and buttons under its
#: own logger names. Its other errors (reconnects) are not for an admin.
_DISCORD_LOGGERS = (
    "discord.ext.tasks", "discord.app_commands.tree", "discord.ui.",
)

#: The admin who runs an admin command already sees its error as the reply.
_ANSWERED_LOGGERS = ("fra_bot.cogs.admin",)

_MAX_PENDING = 50


class ActionLine(str):
    """A report line that needs an admin. Behaves as a plain string; *key*
    identifies the problem when the text itself varies (ages, counts)."""

    key: str | None

    def __new__(cls, text: str, key: str | None = None) -> "ActionLine":
        line = super().__new__(cls, text)
        line.key = key
        return line


def action_channel(bot, *fallbacks: str):
    """The admin-action channel; when it can't be reached the first
    reachable fallback, and the admin log last — never nowhere."""
    for name in ("admin_actions", *fallbacks, "admin_log"):
        channel = bot.channel_for(name)
        if channel is not None:
            return channel
    return None


def chunks(lines: list[str], limit: int = CHUNK_CHARS) -> list[str]:
    """Join lines into messages without dropping any of them."""
    out: list[str] = []
    for line in lines:
        line = line[:limit]
        if out and len(out[-1]) + 1 + len(line) <= limit:
            out[-1] += "\n" + line
        else:
            out.append(line)
    return out


def _redact(text: str) -> str:
    """URLs in error texts can carry an API key in their query string."""
    return re.sub(r"(https?://[^\s?]+)\?\S+", r"\1?…", text)


class ErrorAlertHandler(logging.Handler):
    """Collects ERROR records; the bot drains them into the channel."""

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        # A deque: records can come from worker threads.
        self.pending: collections.deque[tuple[str, str]] = collections.deque(
            maxlen=_MAX_PENDING
        )

    @staticmethod
    def _wanted(record: logging.LogRecord) -> bool:
        if getattr(record, "admin_alert", True) is False:
            return False
        if record.name.startswith(_ANSWERED_LOGGERS):
            return False
        if not record.name.startswith(("fra_bot", *_DISCORD_LOGGERS)):
            return False
        exc = record.exc_info[1] if record.exc_info else None
        # An app command wraps the real error.
        exc = getattr(exc, "original", exc)
        return not isinstance(exc, _TRANSIENT)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if not self._wanted(record):
                return
            text = record.getMessage()
            exc = record.exc_info[1] if record.exc_info else None
            if exc is not None:
                # One key per place in the code, so the same crash for ten
                # members is one alert.
                frames = traceback.extract_tb(exc.__traceback__)
                ours = [f for f in frames if "fra_bot" in f.filename]
                where = (ours or frames or [None])[-1]
                key = f"{record.name}:{record.msg}:{type(exc).__name__}"
                if where is not None:
                    key += f":{where.filename}:{where.name}"
                text += f" — {type(exc).__name__}: {exc}"
            else:
                key = f"{record.name}:" + re.sub(r"\d+", "#", text)
            key = getattr(record, "alert_key", None) or key
            self.pending.append((f"error:{key}", _redact(text)[:600]))
        except Exception:  # noqa: BLE001 — logging must never raise
            self.handleError(record)

    def drain(self) -> list[tuple[str, str]]:
        """Everything collected since the last call, one entry per key."""
        found: dict[str, str] = {}
        while self.pending:
            key, text = self.pending.popleft()
            found.setdefault(key, text)
        return list(found.items())
