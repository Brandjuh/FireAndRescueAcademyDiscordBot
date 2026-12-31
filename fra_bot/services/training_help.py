"""Automatic answer to "how do I start a training?".

Members ask this in the game's alliance chat and in Discord. The bot
points them to the right place: the training topic on the alliance board
(in-game) or the request channel (Discord).

The detector lives in ``training_questions.py``.
:class:`TrainingHelpService` owns the per-person cooldown and the in-game
reply. The game side is fed by the chat bridge's poll, the Discord side by
``cogs/training_help.py``.
"""

from __future__ import annotations

import datetime as dt
import logging
import time

from ..config import Config
from ..mc.errors import MissionChiefError
from ..mc.parsers.chat import ChatMessage
from .chat_sync import ChatSyncService
from .training_questions import CourseNames, asks_for_training, mentions_training
from .trainings import merged_course_catalog, merged_course_codes

log = logging.getLogger(__name__)

#: The same person is answered at most once per this window, per side.
COOLDOWN_SECONDS = 60 * 60
#: Chat questions older than this (bot was offline) are not answered late.
MAX_GAME_AGE_SECONDS = 30 * 60
#: Askers named in one in-game reply (one public post answers them all).
MAX_NAMES = 5
#: How often the course names learned from the academies are re-read.
COURSES_REFRESH_SECONDS = 60 * 60


def _fill(template: str, **values: str) -> str:
    # Plain replacement: a stray brace in the admin's text can't break it.
    for key, value in values.items():
        template = template.replace("{" + key + "}", value)
    return template


class TrainingHelpService:
    def __init__(self, cfg: Config, chat: ChatSyncService) -> None:
        self.cfg = cfg
        self.chat = chat
        self._answered: dict[str, float] = {}
        self._courses = CourseNames()
        self._live: frozenset[str] = frozenset()
        self._courses_at: float | None = None

    @property
    def settings(self):
        return self.cfg.automation.training_help

    # -- detector ----------------------------------------------------------

    async def course_names(self) -> CourseNames:
        """The built-in course names plus those the academies walk found, so
        a course the game adds is recognized without a bot update."""
        now = time.monotonic()
        if (
            self._courses_at is None
            or now - self._courses_at >= COURSES_REFRESH_SECONDS
        ):
            self._courses_at = now
            try:
                catalog = await merged_course_catalog(self.chat.state)
                codes = await merged_course_codes(self.chat.state)
            except Exception:  # noqa: BLE001 - the built-in names still work
                log.exception("training help: live course names unavailable")
            else:
                live = frozenset(
                    [n for courses in catalog.values() for n in courses]
                    + list(codes)
                )
                if live != self._live:
                    self._live = live
                    self._courses = CourseNames(live)
        return self._courses

    async def asks(self, text: str, *, mission_call: bool = False) -> bool:
        return asks_for_training(
            text, mission_call=mission_call, courses=await self.course_names()
        )

    async def mentions(self, text: str) -> bool:
        return mentions_training(text, courses=await self.course_names())

    # -- cooldown ----------------------------------------------------------

    def claim(self, person: str) -> bool:
        """Reserve the answer for *person*; False inside the cooldown."""
        now = time.monotonic()
        self._answered = {
            k: at for k, at in self._answered.items()
            if now - at < COOLDOWN_SECONDS
        }
        if person in self._answered:
            return False
        self._answered[person] = now
        return True

    def cooldown_left(self, person: str) -> int:
        """Seconds until *person* can be answered again (0 = now)."""
        at = self._answered.get(person)
        if at is None:
            return 0
        return max(0, int(COOLDOWN_SECONDS - (time.monotonic() - at)))

    def release(self, person: str) -> None:
        self._answered.pop(person, None)

    # -- texts -------------------------------------------------------------

    def discord_text(self) -> str:
        return _fill(
            self.settings.discord_message,
            channel=f"<#{int(self.settings.request_channel_id)}>",
        )

    def game_text(self, names: list[str]) -> str:
        thread_id = int(self.cfg.automation.training.thread_id)
        return _fill(
            self.settings.game_message,
            link=self.chat.client.url(f"/alliance_threads/{thread_id}"),
            # Last: a member's name is never treated as a placeholder.
            name=" ".join(f"@{n}" for n in names),
        )

    # -- in-game -----------------------------------------------------------

    @staticmethod
    def _stale(timestamp: str) -> bool:
        try:
            asked = dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        except ValueError:
            return False
        if asked.tzinfo is None:
            return False
        age = dt.datetime.now(dt.timezone.utc) - asked
        return age.total_seconds() > MAX_GAME_AGE_SECONDS

    async def answer_game(
        self, messages: list[ChatMessage], *, from_mission=frozenset()
    ) -> int:
        """Answer the training questions among *messages* (new, not our own)
        with ONE public chat post; returns how many people were answered.
        A failed post is not repeated: it may have landed. *from_mission*
        holds the chat ids that were shared from a mission."""
        if not self.settings.game_enabled:
            return 0
        names: list[str] = []
        for message in messages:
            if len(names) >= MAX_NAMES:
                break
            if self._stale(message.timestamp) or not await self.asks(
                message.message,
                mission_call=message.chat_id in from_mission,
            ):
                continue
            if self.claim(f"game:{message.mc_user_id or message.username}"):
                names.append(message.username)
            else:
                log.info("training help: %s was answered in-game less than an "
                         "hour ago", message.username)
        if not names:
            return 0
        if self.cfg.automation.dry_run:
            log.info("training help: [dry-run] would answer %s in-game",
                     ", ".join(names))
            return 0
        try:
            await self.chat.post_message(self.game_text(names))
        except (MissionChiefError, ValueError) as exc:
            log.warning("training help: in-game answer failed: %s", exc)
            return 0
        log.info("training help: answered %s in-game", ", ".join(names))
        return len(names)
