"""Automatic answer to "how do I start a training?".

Members ask this in the game's alliance chat and in Discord. The bot
points them to the right place: the training topic on the alliance board
(in-game) or the request channel (Discord).

:func:`asks_for_training` is the detector. It is deliberately broad for
messages about getting or starting a training, and stays quiet for training
small talk ("my training is done", "how long does SWAT take?") and for
mission calls that merely name a unit ("can someone send SWAT?").

:class:`TrainingHelpService` owns the per-person cooldown and the in-game
reply. The game side is fed by the chat bridge's poll, the Discord side by
``cogs/training_help.py``.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import time

from ..config import Config
from ..mc.errors import MissionChiefError
from ..mc.parsers.chat import ChatMessage
from ..mc.trainings_catalog import COURSE_ALIASES, DISCIPLINES
from .chat_sync import ChatSyncService

log = logging.getLogger(__name__)

#: The same person is answered at most once per this window, per side.
COOLDOWN_SECONDS = 60 * 60
#: Chat questions older than this (bot was offline) are not answered late.
MAX_GAME_AGE_SECONDS = 30 * 60
#: Longer messages are announcements or guides, not a question.
MAX_QUESTION_LENGTH = 400
#: Askers named in one in-game reply (one public post answers them all).
MAX_NAMES = 5


def _clean(text: str) -> str:
    text = str(text or "").lower().replace("\u2019", "'")
    text = re.sub(r"```.*?```|`[^`]*`", " ", text, flags=re.DOTALL)
    text = re.sub(r"^>.*$", " ", text, flags=re.MULTILINE)  # Discord quotes
    text = re.sub(r"<[@#:a][^>]*>|https?://\S+", " ", text)  # mentions, links
    return text


def _words(text: str) -> str:
    text = text.replace("'", "")
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def _course_pattern() -> str:
    names: set[str] = set()
    for courses in DISCIPLINES.values():
        names.update(_words(name.lower()) for name in courses)
    for aliases in COURSE_ALIASES.values():
        names.update(_words(alias.lower()) for alias in aliases)
    names |= {re.sub(r" (training|course|certificate)$", "", n) for n in names}
    names |= {"k9", "haz mat"}
    ordered = sorted((n for n in names if n), key=len, reverse=True)
    return r"\b(?:" + "|".join(map(re.escape, ordered)) + r")\b"


_COURSE = re.compile(_course_pattern())
_TRAINING = re.compile(r"\b(?:trainings?|trainning|traning)\b")
_CLASS = re.compile(r"\b(?:class(?:es)?|courses?)\b")
#: "of course", "first class", somebody's own or real-life class: not a
#: lesson to be started.
_NOT_A_CLASS = re.compile(
    r"\bof course\b|\b(?:first|second|world|my|the|to|in|at) class\b|"
    r"\bclass(?:es)?\b.*\bschool\b"
)

_START = r"(?:start|open|run|host|launch|teach|begin|setup|set up|put on)"
_GET = (
    r"(?:get|request|ask for|apply for|sign up|enroll?|join|do|take|make|"
    r"create|find|schedule|book|order|add|have)"
)
_SOMEONE = (
    r"(?:some ?one|some ?body|any ?one|any ?body|you|u|we|i|they|"
    r"an? admin|admins?|staff|the bot)"
)

_HOW = re.compile(r"\b(?:how|where|who)\b")
_ACTION = re.compile(rf"\b(?:{_START}(?:ed|ing)?|{_GET})\b")
_ASK_SOMEONE = re.compile(
    rf"\b(?:can|could|would|will|may)\s+{_SOMEONE}\b(?:\s+\w+){{0,3}}?\s+"
    rf"(?:{_START}|{_GET})\b"
)
_ASK_START = re.compile(
    rf"\b(?:can|could|would|will|may)\s+{_SOMEONE}\b(?:\s+\w+){{0,3}}?\s+{_START}\b"
)
_HOW_START = re.compile(rf"\bhow\b(?:\s+\w+){{1,4}}?\s+{_START}\b")
_PLEASE_START = re.compile(
    rf"^(?:please|pls|plz)\s+{_START}\b|^{_START}\b.*\b(?:please|pls|plz)$"
)
_WANT = re.compile(
    r"\b(?:i|we)\s+(?:\w+\s+)?(?:need|want|require)\b|"
    r"\b(?:i|we)(?:d| would) (?:like|love)\b|"
    r"\blooking for\b|\b(?:i|we) (?:am|are) (?:in need of|after)\b|"
    r"^(?:need|want|requesting|request)\b"
)
_AVAILABLE = re.compile(
    r"\b(?:is|are) there (?:any|an?)\b|\bany\b.*\b(?:open|available|free)\b|"
    r"\b(?:do|does) (?:we|you|the alliance|anyone|someone) (?:have|offer|do)\b"
)
#: Asking about the procedure itself; only next to a training or class.
_PROCEDURE = re.compile(
    r"\bhow (?:do|does)\b.*\bworks?\b|\b(?:what|whats)\b.*\b(?:procedure|process)\b|"
    r"\b(?:possible|able|allowed) to\b"
)
_NEED_TRAINED = re.compile(r"\b(?:i|we) need\b(?:\s+\w+){0,4}?\s+trained\b")
_HOW_TRAIN = re.compile(
    r"\bhow (?:do|can|could|would|should|to)\b(?:\s+\w+){0,3}?\s+"
    r"(?:train|get\s+(?:\w+\s+){0,3}?trained)\b"
)

#: About duration, cost, progress or somebody's own class: no answer.
_VETO = re.compile(
    r"\bhow (?:long|much|many|often)\b|"
    r"\b(?:what|which) (?:training|class|course)s?\b.*\b(?:need|require)|"
    r"\bwhen (?:does|do|will(?! some| any)|is|are|did)\b|"
    r"\b(?:done|finish(?:ed|es)?|complete[ds]?|completed|cancel(?:led|ed)?|"
    r"delete|remove|remind(?:er)?s?)\b|"
    r"\bjoin (?:my|our|this)\b|\bi (?:have |just |ve )*(?:started|opened)\b|"
    r"\b(?:any ?one|any ?body|who)(?: else)? (?:want|need|interested)|"
    r"\b(?:build|buy|construct|expand|upgrade)\b|"
    r"\b(?:dont|do not|didnt|no longer) (?:need|want)\b"
)
#: With only a course name ("SWAT"), these mean a live mission call.
_MISSION = re.compile(
    r"\b(?:missions?|events?|calls?|incidents?|units?|transports?|scene|"
    r"trucks?|vehicles?|cars?)\b"
)


def _sentence_asks(sentence: str, question: bool) -> bool:
    if not sentence or _VETO.search(sentence):
        return False
    if _HOW_TRAIN.search(sentence) or _NEED_TRAINED.search(sentence):
        return True
    course = bool(_COURSE.search(sentence))
    training = bool(_TRAINING.search(sentence))
    lesson = bool(_CLASS.search(_NOT_A_CLASS.sub(" ", sentence)))
    if training or lesson:
        if (
            _ASK_SOMEONE.search(sentence)
            or _PLEASE_START.search(sentence)
            or _WANT.search(sentence)
            or _AVAILABLE.search(sentence)
            or _PROCEDURE.search(sentence)
            or re.search(rf"\bwill {_SOMEONE} {_START}\b", sentence)
            or (_HOW.search(sentence) and _ACTION.search(sentence))
        ):
            return True
        # "SWAT training?", "training please": short and to the point.
        short = len(sentence.split()) <= 6
        polite = bool(re.search(r"\b(?:please|pls|plz)\b", sentence))
        return short and (training or course) and (
            polite or (question and course)
        )
    if course and not _MISSION.search(sentence):
        return bool(
            _ASK_START.search(sentence)
            or _HOW_START.search(sentence)
            or _PLEASE_START.search(sentence)
        )
    return False


def asks_for_training(text: str) -> bool:
    """True when *text* asks how to get a training started, or asks for one
    to be started. English only, like the alliance."""
    raw = str(text or "").strip()
    if not raw or len(raw) > MAX_QUESTION_LENGTH or raw[0] in "!/":
        return False
    for part in re.findall(r"[^.!?\n]+[.!?\n]*", _clean(raw)):
        if _sentence_asks(_words(part), "?" in part):
            return True
    return False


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

    @property
    def settings(self):
        return self.cfg.automation.training_help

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

    async def answer_game(self, messages: list[ChatMessage]) -> int:
        """Answer the training questions among *messages* (new, not our own)
        with ONE public chat post; returns how many people were answered.
        A failed post is not repeated: it may have landed."""
        if not self.settings.game_enabled:
            return 0
        names: list[str] = []
        for message in messages:
            if len(names) >= MAX_NAMES:
                break
            if self._stale(message.timestamp) or not asks_for_training(
                message.message
            ):
                continue
            if self.claim(f"game:{message.mc_user_id or message.username}"):
                names.append(message.username)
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
