"""Training auto-start from board requests (thread 5935).

Flow per new post: match training names → check the requester's
contribution rate against the roster → find an academy of the right
discipline with a free classroom → POST the education form → VERIFY the
class actually opened (the old bot's blind status<400 check produced
false confirmations) → reply on the board.

Board classes are always opened free (cost 0) with a 1-hour alliance
signup window, mirroring the alliance's existing policy.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import time

from ..config import Config
from ..core.pacing import CircuitOpenError
from ..db.database import Database
from ..db.repos import RemindersRepo
from ..mc.client import MissionChiefClient
from ..mc.errors import MissionChiefError
from ..mc.parsers.academy import (
    AcademyListing,
    parse_academy_page,
    parse_alliance_buildings_off_loop,
)
from ..mc.buildings_api import parse_api_buildings
from ..mc.parsers.board import BoardPost
from ..mc.trainings_catalog import (
    DISCIPLINES,
    AmbiguousMatch,
    TrainingMatch,
    ambiguous_names,
    course_code,
    generate_course_code,
    match_trainings,
    static_code_words,
    suggest_courses,
)
from . import classroom_model
from .board_requests import BoardRequestService
from .intake import donation_instructions

log = logging.getLogger(__name__)

ALLIANCE_BUILDINGS_PATH = "/verband/gebauede"
API_BUILDINGS_PATH = "/api/buildings"
API_ALLIANCE_BUILDINGS_PATH = "/api/alliance_buildings"
MAX_ACADEMY_LIST_PAGES = 10
# Academy building type-ids on MissionChief (the icon IS the type). This is
# the reliable way to find an academy — it identifies the discipline AND tells
# academies apart from stations, without depending on a scraped list-page
# "start course" button that can render differently per academy.
ACADEMY_TYPE_IDS = {"fire": 4, "police": 7, "ems": 19, "coastal": 24}
#: Building types known NOT to be academies, never probed (see
#: _probe_academy_types). Every other unknown type-id is checked once.
KNOWN_NON_ACADEMY_TYPE_IDS = frozenset({0, 1, 2, 3, 5, 6, 9, 10})
ALLIANCE_SIGNUP_SECONDS = 3600            # normal class: open to the alliance 1h
ALLIANCE_SIGNUP_SECONDS_DEFERRED = 43200  # a class that had to wait: open 12h
BOARD_FEE = 0                   # board classes are free
RETRY_MINUTES = 15              # backoff between busy retries (bounded by MAX_ATTEMPTS)
#: After a search finds EVERY academy of a discipline full, other requests
#: for that discipline skip the search for this long. Without it each waiting
#: request re-read all 30-40 academy pages on every retry, which ate most of
#: the MissionChief request budget. Just under RETRY_MINUTES, so the first
#: request whose retry comes due searches again and refreshes the memo.
FULL_MEMO_SECONDS = (RETRY_MINUTES - 1) * 60
#: A retry planned on the classroom model's "a class ends then" moment is
#: never sooner than this (the poll runs every few minutes anyway, and the
#: game needs a moment to free the room).
MIN_MODEL_RETRY_SECONDS = 2 * 60
#: Slack after the predicted class end before retrying.
MODEL_RETRY_SLACK_SECONDS = 60
#: A request that is only waiting for a classroom the model expects to free
#: up does NOT spend its attempt budget (that is a condition-wait, like an
#: academy waiting for funds), so it stays queued until the room frees
#: instead of giving up after ~3 hours. This bounds that wait: after this
#: long the normal attempt budget applies again. The longest course runs 7
#: days, so every room the model knows about frees up within it.
MAX_CLASSROOM_WAIT = dt.timedelta(days=7)
CLASS_CAPACITY = 10             # people per class (game constant, informational)
MAX_CLASSES_PER_REQUEST = 4     # copies of one course per request/run


def clamp_class_count(value) -> int:
    """A requested copy count, forced into 1..MAX_CLASSES_PER_REQUEST."""
    try:
        return max(1, min(MAX_CLASSES_PER_REQUEST, int(value)))
    except (TypeError, ValueError):
        return 1


def _override_count(value) -> int:
    """An override row's copy count: at least 1, no upper cap."""
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return 1

GUIDE_MARKER = "[FRA] 📋 How to request a TRAINING"

ASK_ADMIN_LINE = "Problems or questions? Ask an admin."


def _three_rules(min_rate: float, *, guide: bool = False) -> list[str]:
    """The three rules that cover nearly every rejected board request — on
    top of the guide and repeated in every failure notice, so a member
    learns them from whichever they read. ``guide`` uses forum bold."""
    code = (lambda s: f"[b]{s}[/b]") if guide else (lambda s: s)
    return [
        f"1. Set your alliance donation to at least {min_rate:g}% FIRST "
        "(menu > Show Alliance > Alliance Funds).",
        "2. Post ONLY the course name or its code, nothing else. "
        f"Examples: {code('HAZ')}   {code('x2 SWAT')}   "
        f"{code('Police Supervisor / Sheriff')}",
        "3. Easiest of all: use /training in our Discord.",
    ]


def _how_to_request(min_rate: float) -> str:
    """The how-to block for failure notices (PM and board fallback)."""
    return "\n".join([
        "How to request a training:",
        *_three_rules(min_rate),
        "The guide posts on the training request board list every course "
        "and its code.",
    ])

#: State key holding the last availability walk: {"counts": {...}, "at": epoch}.
#: Written by the hourly class-availability job; read by the board guide,
#: the Discord training chooser and the class panel. The guide only READS
#: this cache — the walk that fills it must never run inside a poll tick
#: (it held the board-trainings job lock for its whole duration and
#: starved every scheduled poll).
AVAILABILITY_STATE_KEY = "training_availability"
#: Progress of an unfinished availability walk (see _collect_availability).
AVAILABILITY_WALK_STATE_KEY = "training_availability_walk"
#: One tick stops itself after this long, well inside the scheduler's 60-min
#: hard cap, so it pauses cleanly instead of being killed mid-request.
AVAILABILITY_WALK_TICK_BUDGET_S = 45 * 60
#: A paused walk older than this is restarted: its first readings would be
#: too stale to add to the new ones.
AVAILABILITY_WALK_MAX_AGE_S = 6 * 3600
AVAILABILITY_WALK_LOG_EVERY = 25
#: Cache older than this gets an honest "(numbers from …)" note on the
#: guide — one missed hourly walk is fine, silence about a frozen cache
#: is not.
AVAILABILITY_STALE_SECONDS = 2 * 3600

#: State key holding the live-harvested course lists per agency:
#: {"courses": {discipline: {name: days}}, "at": epoch}. The academies'
#: education dropdowns ARE the authoritative course list — the built-in
#: catalog is a snapshot that goes stale as the game adds courses.
TRAINING_COURSES_STATE_KEY = "training_courses"
#: State key holding the board codes auto-assigned to harvested courses the
#: static TRAINING_CODES don't know: {code: [discipline, name]}. Persisted
#: because codes are STABLE — generating them per render could hand a code
#: to a different course once a later addition clashes with it.
AUTO_CODES_STATE_KEY = "training_codes_auto"
#: State key caching which unknown building type-ids turned out to be
#: academies: {type_id: {"academy": bool, "at": epoch}}. A new academy type
#: the game introduces lands under "other" without a code change.
ACADEMY_TYPE_PROBES_STATE_KEY = "training_academy_type_probes"
#: A "not an academy" verdict is re-checked after this long — the probe
#: page may have been unreadable (a rotted session parses as no form).
ACADEMY_TYPE_PROBE_RECHECK_SECONDS = 7 * 24 * 3600

_DAYS_SUFFIX_RE = re.compile(r"\s*\(\s*(\d+)\s*days?\s*\)\s*$", re.IGNORECASE)


def _clean_course_label(label):
    """An education-dropdown label as ``(course name, days-or-None)`` —
    some labels carry a "(N days)" suffix, most are the bare name."""
    match = _DAYS_SUFFIX_RE.search(label or "")
    if match:
        return label[: match.start()].strip(), int(match.group(1))
    return (label or "").strip(), None


def _static_days(discipline, name):
    """Duration from the built-in catalog, tolerant of label variations."""
    from ..mc.trainings_catalog import normalized_equals

    for static_name, days in DISCIPLINES.get(discipline, {}).items():
        if normalized_equals(static_name, name):
            return days
    return 0


async def merged_course_catalog(state):
    """Courses per agency: the built-in catalog PLUS whatever the live
    harvest has seen.

    The harvest used to REPLACE an agency's list, on the reasoning that
    the academies' education dropdowns are what the game really offers.
    They are — but only for the academies that were readable on that walk,
    and only for what their dropdown showed at that moment. One fire
    academy whose dropdown didn't carry HazMat was enough to make the
    board answer a plain "Hazmat" post with "no known course name was
    found in this post".

    So the harvest ADDS courses (which is what it was for: the game keeps
    introducing them) and refreshes durations it actually observed, while
    the built-in catalog is a floor a partial walk can never cut into. A
    course the game has genuinely retired lingers as a name that fails at
    open time with a real reason — far cheaper than refusing a valid
    request on the board.
    """
    merged = {key: dict(DISCIPLINES.get(key, {})) for key in _ALL_AGENCIES}
    raw = await state.get(TRAINING_COURSES_STATE_KEY)
    data = None
    if raw:
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
    courses = data.get("courses") if isinstance(data, dict) else None
    if isinstance(courses, dict):
        for key in _ALL_AGENCIES:
            live = courses.get(key)
            if not isinstance(live, dict):
                continue
            for name, days in live.items():
                name, days = str(name), int(days or 0)
                # A harvested 0 means the dropdown carried no duration; it
                # must not erase one the catalog already knows.
                if days or name not in merged[key]:
                    merged[key][name] = days
    # "other" only exists once an academy of an unknown type was harvested
    # — no empty Other choice in the forms or on the board before that.
    if not merged[OTHER]:
        del merged[OTHER]
    return merged


async def merged_course_codes(state) -> dict[str, tuple[str, str]]:
    """Auto-assigned board codes of harvested courses: code →
    (discipline, name). Pass as ``extra_codes`` to the matcher and the
    guide renderer; the static TRAINING_CODES are always included there."""
    raw = await state.get(AUTO_CODES_STATE_KEY)
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(code): (str(target[0]), str(target[1]))
        for code, target in data.items()
        if isinstance(target, (list, tuple)) and len(target) == 2
    }


async def assign_auto_codes(state) -> dict[str, tuple[str, str]]:
    """Give every course in the merged catalog that has no code yet a
    generated one, and persist it. Idempotent: an assigned code is never
    changed or reused."""
    catalog = await merged_course_catalog(state)
    codes = await merged_course_codes(state)
    taken = static_code_words(catalog) | set(codes)
    added = False
    for key in _ALL_AGENCIES:
        for name in sorted(catalog.get(key, {})):
            if course_code(key, name, codes):
                continue
            code = generate_course_code(key, name, taken)
            codes[code] = (key, name)
            taken.add(code)
            added = True
            log.info("training: auto-assigned board code [%s] to %s %s",
                     code, key, name)
    if added:
        await state.set(AUTO_CODES_STATE_KEY, json.dumps(
            {code: list(target) for code, target in codes.items()}
        ))
    return codes

# Display order + labels for the per-agency guide posts (the reference bot's
# split: one overview post + one post per academy type, so no single post
# grows past what the forum accepts).
_AGENCY_ORDER = ("fire", "police", "ems", "coastal")
#: Catch-all for academies of a building type the bot doesn't know yet
#: (see ACADEMY_TYPE_PROBES_STATE_KEY). Shown only once it has courses.
OTHER = "other"
_ALL_AGENCIES = (*_AGENCY_ORDER, OTHER)
_AGENCY_TITLES = {
    "fire": "🚒 Fire Station",
    "police": "🚓 Police",
    "ems": "🚑 EMS / Rescue",
    "coastal": "🌊 Water Rescue",
    OTHER: "📦 Other",
}
# Prefix used in request text for courses that exist in several academy
# types. These resolve in the request parser (DISCIPLINE_PREFIXES).
_AGENCY_PREFIX = {
    "fire": "Fire Station",
    "police": "Police",
    "ems": "EMS",
    "coastal": "Water Rescue",
    OTHER: "Other",
}


def _agency_keys(present) -> tuple[str, ...]:
    """The four fixed agencies, plus "other" when ``present`` (a catalog
    or a counts dict) has it."""
    return _ALL_AGENCIES if OTHER in present else _AGENCY_ORDER


def _section_marker(key: str) -> str:
    return f"[FRA] 📋 {_AGENCY_PREFIX[key]} training request text"


def _ambiguous_course_names(catalog) -> set[str]:
    """Normalized course names that exist in more than one academy type."""
    return set(ambiguous_names(catalog))


# The reference bot's "how to join" instructions, appended to every success
# notification (board reply and in-game PM).
COURSE_JOIN_INSTRUCTIONS = (
    "How to add people to the course\n"
    "Browser/Desktop: open the academy link, open the active training "
    "course, then add the required personnel.\n"
    "Phone: open the same academy link in your mobile browser, open the "
    "active course, then add personnel from the course page."
)


def _age(request, now: dt.datetime) -> dt.timedelta:
    """How long ago *request* was created (zero when unknown)."""
    try:
        created = dt.datetime.fromisoformat(request["created_at"])
    except (TypeError, ValueError, KeyError, IndexError):
        return dt.timedelta(0)
    if created.tzinfo is None:
        created = created.replace(tzinfo=dt.timezone.utc)
    return now - created


def _friendly_failure(discipline: str, reason: str) -> str:
    """The reference bot's member-facing rewrite of internal failure text."""
    lowered = (reason or "").lower()
    if "no free classroom" in lowered or "classrooms busy" in lowered or (
        "no available" in lowered and "academy" in lowered
    ):
        return (
            f"No free {discipline} classrooms are available right now. "
            "The current classes are likely full. Please try again later."
        )
    return reason


def _classes(n: int) -> str:
    return "1 class" if n == 1 else f"{n} classes"


def _group_opened(entries: list[dict]) -> list[tuple[tuple[str, object], int]]:
    """Copies of one course in one academy, counted, in first-seen order —
    "HazMat x2" used to print two identical "opened 1 class(es)" lines."""
    counts: dict[tuple[str, object], int] = {}
    for entry in entries:
        key = (entry["name"], entry.get("building_id"))
        counts[key] = counts.get(key, 0) + 1
    return list(counts.items())


def _board_reply(
    requester: str | None,
    opened: list[dict],
    could_not: list[str],
    ambiguous_reasons: list[str],
    *,
    pending: list[str],
) -> str:
    """Assemble the board reply in the reference bot's format."""
    who = requester or "member"
    real = [o for o in opened if not o["dry_run"]]
    dry = [o for o in opened if o["dry_run"]]

    # Nothing recognized / nothing possible: the error format.
    if not opened and not pending and (could_not or ambiguous_reasons):
        reasons = [line[2:] if line.startswith("- ") else line for line in could_not]
        reasons.extend(ambiguous_reasons)
        return (
            f"Training request could not be processed for {who}.\n\n"
            "Reason: " + "\n".join(reasons) + f"\n\n{ASK_ADMIN_LINE}"
        )

    parts: list[str] = [f"Training request processed for {who}."]
    if real:
        parts.append("")
        parts.append("Opened:")
        for (name, building_id), n in _group_opened(real):
            parts.append(
                f"- {name}: opened {_classes(n)} in academy {building_id}"
            )
        parts.append("")
        parts.append("Where to find and join the class:")
        for building_id in dict.fromkeys(e["building_id"] for e in real):
            parts.append(
                f"- Academy {building_id}: "
                f"https://www.missionchief.com/buildings/{building_id}"
            )
        parts.append(
            "- Browser/Desktop: open the academy link, open the active "
            "training course, then add the required personnel."
        )
        parts.append(
            "- Phone: open the same academy link in your mobile browser, "
            "open the active course, then add personnel from the course page."
        )
    if dry:
        parts.append("")
        parts.append("Would open (dry-run — nothing was started):")
        for (name, building_id), n in _group_opened(dry):
            extra = f" ×{n}" if n > 1 else ""
            parts.append(f"- {name}{extra}: academy {building_id}")
    if pending:
        parts.append("")
        parts.append("Still working on (no free classroom yet, will retry):")
        for name in pending:
            parts.append(f"- {name}")
    if could_not or ambiguous_reasons:
        parts.append("")
        parts.append("Could not open automatically:")
        parts.extend(could_not)
        for reason in ambiguous_reasons:
            parts.append(f"- {reason}")
    if len(parts) == 1:
        return ""
    return "\n".join(parts)


def _note_reading(walk: dict, building_id: int, discipline: str, free: int) -> None:
    """Remember what one academy showed, for the classroom-model check."""
    walk.setdefault("readings", []).append([
        int(building_id), discipline, int(free),
        dt.datetime.now(dt.timezone.utc).timestamp(),
    ])


def _new_availability_walk(academies: dict[str, list[int]]) -> dict:
    """Fresh walk state: the academy queue plus empty accumulators."""
    keys = _agency_keys(academies)
    return {
        "started_at": dt.datetime.now(dt.timezone.utc).timestamp(),
        "ticks": 1,
        "queue": [(d, int(b)) for d, ids in academies.items() for b in ids],
        "pos": 0,
        "counts": {key: 0 for key in keys},
        # Per-discipline completeness: a discipline is only trustworthy if
        # EVERY one of its academies' detail pages was read. A partial outage
        # (some detail pages 429/parse-fail) would otherwise report a fresh
        # "0" that means "unknown", not "no free classrooms" — which
        # auto-scale must never build on.
        "complete": {key: True for key in keys},
        "harvest": {key: {} for key in keys},
    }


class TrainingsService(BoardRequestService):
    kind = "training"
    guide_marker = GUIDE_MARKER

    def __init__(self, cfg: Config, client: MissionChiefClient, db: Database) -> None:
        super().__init__(cfg, client, db)
        self._auto = cfg.automation.training
        self.reminders = RemindersRepo(db)

    # -- "all classrooms full" memo ----------------------------------------

    def _full_memos(self) -> dict[str, tuple[float, str, dt.datetime | None]]:
        """discipline -> (monotonic expiry, human reason, predicted moment a
        room frees up). In memory only: a restart simply searches again."""
        return self.__dict__.setdefault("_full_memo_map", {})

    def _full_memo(self, discipline: str) -> tuple[str, dt.datetime | None] | None:
        memo = self._full_memos().get(discipline)
        if memo is None:
            return None
        if time.monotonic() >= memo[0]:
            self._full_memos().pop(discipline, None)
            return None
        return memo[1], memo[2]

    def _full_memo_reason(self, discipline: str) -> str | None:
        memo = self._full_memo(discipline)
        return memo[0] if memo else None

    def _remember_full(
        self, discipline: str, academies: int, free_at: dt.datetime | None = None
    ) -> None:
        now = dt.datetime.now(dt.timezone.utc)
        reason = (
            f"all {academies} {discipline} academies had no free classroom "
            f"(checked {now.strftime('%H:%M UTC')})"
        )
        seconds = float(FULL_MEMO_SECONDS)
        if free_at is not None:
            # The model expects a class to end sooner: search again then.
            until = (free_at - now).total_seconds() + MODEL_RETRY_SLACK_SECONDS
            seconds = max(MIN_MODEL_RETRY_SECONDS, min(seconds, until))
            reason += f"; next class predicted to end {free_at.strftime('%H:%M UTC')}"
        self._full_memos()[discipline] = (time.monotonic() + seconds, reason, free_at)
        log.info("training: %s — skipping %s searches for %d min",
                 reason, discipline, round(seconds / 60))

    async def _classroom_forecast(
        self, discipline: str, academies: list
    ) -> tuple[set[int], dt.datetime | None]:
        """The log-based model's view of *academies* right now: the ids it
        expects to have a free classroom, and the earliest moment a room
        frees up when it expects none. Best effort: a model failure returns
        "no opinion" and the search runs in its normal order."""
        try:
            now = dt.datetime.now(dt.timezone.utc)
            ids = {int(a.building_id): discipline for a in academies}
            models = await classroom_model.build_models(
                self.state._db, ids, await merged_course_catalog(self.state),
                since=now - dt.timedelta(days=classroom_model.UNKNOWN_COURSE_DAYS + 1),
            )
        except Exception:  # noqa: BLE001 — the model only steers, never blocks
            log.exception("training: classroom model failed; searching unsorted")
            return set(), None
        free = {bid for bid, m in models.items() if m.free_at(now) > 0}
        # The earliest moment a logged class ends, in ANY academy. Only used
        # when the search then reads every academy full — including the ones
        # the model thought had a room (a class it never saw in the log), so
        # their own running classes count too.
        ends = [
            c.end for m in models.values() for c in m.classes
            if c.start <= now < c.end
        ]
        return free, (min(ends) if ends else None)

    def _forget_full(self, discipline: str) -> None:
        if self._full_memos().pop(discipline, None) is not None:
            log.info("training: a %s classroom is free again — searching on the "
                     "next attempt", discipline)

    @property
    def thread_id(self) -> int:
        return self._auto.thread_id

    @property
    def poll_enabled(self) -> bool:
        return bool(self._auto.enabled)

    def guide_body(self) -> str:
        return _overview_guide(self._auto.min_contribution_rate)

    async def _overview_content(self, now_epoch: float, *, quick: bool = False) -> str:
        """Overview post: the stable how-to text + the academy availability
        + a last-updated line.

        The numbers come from the CACHE only — the walk that fills it runs
        in the hourly ``class-availability`` job, never here. The walk is
        many BULK-paced page fetches that yield to all member work; ran
        inside this poll tick it regularly outlived the watchdog's patience
        while holding the board-trainings job lock (every scheduled tick
        then skipped with "already running"), which is exactly the
        recurring "poll has not run for N min" incident. ``quick`` is kept
        for call compatibility; both paths read the cache."""
        from ..mc.board import guide_updated_line

        counts = None
        cached_at: int | None = None
        cached = await self.cached_availability()
        if cached is not None:
            counts = cached.get("counts")
            cached_at = int(cached.get("at") or 0) or None
        lines = [
            self.guide_body(),
            "",
            "[b]Current academy availability[/b]",
            guide_updated_line(now_epoch),
        ]
        if counts is None:
            lines.append("- being refreshed — the numbers appear here shortly")
        else:
            for key in _agency_keys(counts):
                count = counts.get(key, 0)
                unit = "class" if count == 1 else "classes"
                lines.append(f"- {_AGENCY_TITLES[key]}: {count} {unit}")
            if cached_at and (now_epoch - cached_at) > AVAILABILITY_STALE_SECONDS:
                stamp = dt.datetime.fromtimestamp(
                    cached_at, dt.timezone.utc
                ).strftime("%Y-%m-%d %H:%M UTC")
                lines.append(
                    f"- (numbers from {stamp} — the hourly recount "
                    "refreshes them)"
                )
        return "\n".join(lines)

    # -- multi-post guide (overview + one post per agency) ----------------

    def _section_id_key(self, key: str) -> str:
        return f"board_guide_id:training:{self.thread_id}:{key}"

    def _section_hash_key(self, key: str) -> str:
        return f"board_guide_hash:training:{self.thread_id}:{key}"

    def _section_refreshed_key(self, key: str) -> str:
        return f"board_guide_refreshed:training:{self.thread_id}:{key}"

    def _guide_order_key(self) -> str:
        return f"board_guide_order_checked:training:{self.thread_id}"

    async def _guide_keys(self) -> tuple[str, ...]:
        """Agencies with a guide section: "other" joins once it has courses."""
        return _agency_keys(await merged_course_catalog(self.state))

    async def _guide_markers_in_order(self) -> list[str]:
        """The guide markers in the order they must appear on the board."""
        return [GUIDE_MARKER] + [
            _section_marker(key) for key in await self._guide_keys()
        ]

    async def _maybe_repair_guide_order(self, now_epoch: float) -> None:
        """Ensure the guide posts sit in the canonical order and none is
        missing; rebuild them if not. A deleted post reappears at the BOTTOM
        (out of order), so both faults are handled the same way: delete every
        surviving guide post and clear its bookkeeping, and the create-or-edit
        pass recreates them all top-to-bottom in order. The board walk this
        needs is throttled to at most hourly, so it never burdens the poll."""
        raw = await self.state.get(self._guide_order_key())
        try:
            last = float(raw) if raw else 0.0
        except (TypeError, ValueError):
            last = 0.0
        if (now_epoch - last) < 3600:
            return

        markers = await self._guide_markers_in_order()
        try:
            found = await self.board.find_bot_posts(self.thread_id, markers)
        except MissionChiefError as exc:
            log.warning("training: could not check guide order on %s: %s",
                        self.thread_id, exc)
            return
        await self.state.set(self._guide_order_key(), repr(now_epoch))

        ids = [found.get(marker) for marker in markers]
        present = [pid for pid in ids if pid is not None]
        in_order = None not in ids and all(a < b for a, b in zip(present, present[1:]))
        if in_order:
            return  # all five present and in canonical order — nothing to do

        log.info(
            "training: guide posts out of order or missing on thread %s — "
            "rebuilding in canonical order", self.thread_id,
        )
        for pid in present:
            try:
                await self.board.delete_post(self.thread_id, pid)
            except MissionChiefError as exc:
                log.warning("training: could not delete guide post %s: %s", pid, exc)
        for id_key, hash_key, refreshed_key in (
            (self._guide_id_key(), self._guide_hash_key(), self._guide_refreshed_key()),
            *(
                (self._section_id_key(key), self._section_hash_key(key),
                 self._section_refreshed_key(key))
                for key in _ALL_AGENCIES
            ),
        ):
            await self.state.delete(id_key)
            await self.state.delete(hash_key)
            await self.state.delete(refreshed_key)

    async def _ensure_guide(self, *, quick: bool = False) -> None:
        """Maintain the guide as SEVERAL posts, like the old bot: one
        overview (with live availability, refreshed hourly) plus one post
        per academy type listing the exact request text. Splitting keeps
        every post small enough for the forum. Each post is find-or-edit,
        never duplicated; a failing section doesn't block the others.
        ``quick`` skips the availability walk (forced syncs)."""
        if not self.cfg.automation.reply_to_board:
            return
        import hashlib

        from ..mc.board import ensure_guide_post, guide_now

        now = guide_now()
        # Keep the five posts in the canonical order (overview → Fire → Police
        # → EMS → Coastal) and rebuild them if one was deleted or the order
        # drifted — BEFORE the create-or-edit pass, which then recreates any
        # that were cleared, in order.
        await self._maybe_repair_guide_order(now)
        body = self.guide_body()
        try:
            await ensure_guide_post(
                self.board, self.state, self.thread_id,
                id_key=self._guide_id_key(), hash_key=self._guide_hash_key(),
                refreshed_key=self._guide_refreshed_key(),
                marker=GUIDE_MARKER,
                desired=lambda: self._overview_content(now, quick=quick),
                signature=hashlib.sha1(body.encode("utf-8")).hexdigest()[:12],
                now_epoch=now,
            )
        except MissionChiefError as exc:
            log.warning("training: could not maintain guide overview: %s", exc)
        catalog = await merged_course_catalog(self.state)
        codes = await merged_course_codes(self.state)
        for key in _agency_keys(catalog):
            text = _discipline_guide(key, catalog, codes)
            try:
                await ensure_guide_post(
                    self.board, self.state, self.thread_id,
                    id_key=self._section_id_key(key),
                    hash_key=self._section_hash_key(key),
                    refreshed_key=self._section_refreshed_key(key),
                    marker=_section_marker(key),
                    desired=text,
                    signature=hashlib.sha1(text.encode("utf-8")).hexdigest()[:12],
                    now_epoch=now,
                    # Static content: only rewrite when the catalog changes.
                    min_refresh_seconds=30 * 24 * 3600,
                )
            except MissionChiefError as exc:
                log.warning("training: could not maintain %s guide: %s", key, exc)

    async def force_guide(self, *, repost: bool = False) -> str:
        """Section-aware force sync for ``!fra guides`` — reports each of
        the five posts (overview + four agencies)."""
        label = f"training (thread {self.thread_id})"
        if not self.cfg.automation.reply_to_board:
            return f"➖ {label}: reply_to_board is off"
        sections: list[tuple[str, str, str, str, str]] = [
            ("overview", GUIDE_MARKER, self._guide_id_key(),
             self._guide_hash_key(), self._guide_refreshed_key()),
        ]
        for key in await self._guide_keys():
            sections.append((
                key, _section_marker(key), self._section_id_key(key),
                self._section_hash_key(key), self._section_refreshed_key(key),
            ))
        try:
            for _, marker, id_key, hash_key, refreshed_key in sections:
                if repost:
                    stored = await self.state.get(id_key)
                    target = (
                        int(stored) if stored
                        else await self.board.find_bot_post(self.thread_id, marker)
                    )
                    if target:
                        await self.board.delete_post(self.thread_id, int(target))
                    await self.state.delete(id_key)
                await self.state.delete(hash_key)
                await self.state.delete(refreshed_key)
            # Quick sync: land the five posts fast, without the availability
            # walk. The overview's refresh marker is cleared afterwards so
            # the next poll fills the numbers in within minutes.
            await self._ensure_guide(quick=True)
        except MissionChiefError as exc:
            return f"❌ {label}: {exc}"
        parts = []
        for name, _, id_key, _, _ in sections:
            post_id = await self.state.get(id_key)
            parts.append(f"{name} #{post_id}" if post_id else f"{name} ❌")
        if await self.state.get(self._guide_id_key()):
            await self.state.delete(self._guide_refreshed_key())
        icon = "✅" if all("#" in part for part in parts) else "⚠️"
        url = self.client.url(f"/alliance_threads/{self.thread_id}")
        line = f"{icon} {label}: " + " · ".join(parts) + f" — {url}"
        if icon == "⚠️":
            reason = getattr(self.board, "last_error", None)
            if reason:
                line += f"\n   ↳ last error: {reason}"
        return line

    async def _collect_availability(self) -> dict[str, int] | None:
        """Free classrooms per discipline across all alliance academies.

        Returns ``None`` if the building list can't be read (shown as
        "temporarily unavailable") or when the walk is not finished yet; a
        per-academy page failure just omits that academy's rooms. The walk
        is many paced page fetches, so it runs as BULK traffic — it yields
        to member requests (opening a training has first priority, guide
        upkeep does not). The result is cached in state so the Discord
        training chooser can show the numbers instantly without walking the
        academies per click.

        RESUMABLE: with 100+ academies and bulk getting only a share of the
        pacer, one walk can take longer than a scheduler tick (killed after
        60 min, which used to throw the whole walk away). Progress is saved
        after every academy, a tick stops itself after
        :data:`AVAILABILITY_WALK_TICK_BUDGET_S`, and the next call carries on
        where it stopped. A walk older than
        :data:`AVAILABILITY_WALK_MAX_AGE_S` is discarded and restarted."""
        from ..core.pacing import bulk_traffic

        tick_started = time.monotonic()
        try:
            with bulk_traffic():
                walk = await self._load_availability_walk()
                if walk is None:
                    # Find academies by building TYPE-ID (the icon = the
                    # type), the same reliable signal _find_academies uses;
                    # scrape fallback.
                    academies = await self._academy_ids_by_discipline()
                    if not any(academies.values()):
                        log.info("training availability: no academies detected — skipping")
                        return None
                    walk = _new_availability_walk(academies)
                    await self._save_availability_walk(walk)

                queue = walk["queue"]
                total = len(queue)
                while walk["pos"] < total:
                    if time.monotonic() - tick_started > AVAILABILITY_WALK_TICK_BUDGET_S:
                        log.info(
                            "training availability: walk paused at %d/%d "
                            "academies (tick budget used); resumes next run",
                            walk["pos"], total,
                        )
                        return None
                    discipline, building_id = queue[walk["pos"]]
                    await self._read_one_academy(walk, discipline, building_id)
                    walk["pos"] += 1
                    await self._save_availability_walk(walk)
                    if walk["pos"] % AVAILABILITY_WALK_LOG_EVERY == 0 and walk["pos"] < total:
                        log.info("training availability: walk at %d/%d academies",
                                 walk["pos"], total)
        except CircuitOpenError as exc:
            log.info("training availability: walk paused (%s); resumes next run", exc)
            return None
        except MissionChiefError as exc:
            log.warning("training availability: could not read academy list: %s", exc)
            return None

        counts = walk["counts"]
        await self.state.set(AVAILABILITY_STATE_KEY, json.dumps({
            "counts": counts,
            "complete": walk["complete"],
            "at": int(dt.datetime.now(dt.timezone.utc).timestamp()),
            "walk_started_at": walk["started_at"],
        }))
        await self.state.delete(AVAILABILITY_WALK_STATE_KEY)
        await self._store_course_harvest(walk["harvest"])
        # Shadow check of the log-based classroom model against what the
        # walk really saw (logs only; nothing decides on the model yet).
        await classroom_model.compare_with_walk(
            self.state._db, self.state, await merged_course_catalog(self.state),
            [tuple(r) for r in walk.get("readings", [])],
        )
        minutes = (dt.datetime.now(dt.timezone.utc).timestamp() - walk["started_at"]) / 60
        log.info(
            "training availability: walk complete — %d academies in %.0f min "
            "over %d run(s)", len(walk["queue"]), minutes, walk["ticks"],
        )
        return counts

    async def _read_one_academy(
        self, walk: dict, discipline: str, building_id: int
    ) -> None:
        """Fold one academy's detail page into the walk's counts/harvest."""
        try:
            page = parse_academy_page(
                await self.client.fetch_page(f"/buildings/{building_id}")
            )
        except CircuitOpenError:
            raise  # traffic paused: stop here, resume this academy later
        except MissionChiefError as exc:
            walk["complete"][discipline] = False
            log.debug("training availability: academy %s failed (%s)",
                      building_id, exc)
            return
        if page.action is None and page.all_full:
            # The game hides the form while every classroom is busy and
            # says so: a real 0.
            _note_reading(walk, building_id, discipline, 0)
            return
        if page.action is None:
            # Fetched fine but NO education form was parsed — a layout
            # change or half-rendered page. That is "unreadable", not "0
            # free classrooms": counting it as 0 would feed auto-scale a
            # false shortage. WARNING, not debug: an unrecognised page holds
            # auto-scale back (safely) — the operator must be able to see
            # that happening.
            walk["complete"][discipline] = False
            log.warning(
                "training availability: academy %s has no readable education "
                "form — %s counted as unreadable, not 0", building_id, discipline,
            )
            return
        walk["counts"][discipline] += max(0, page.available_rooms)
        _note_reading(walk, building_id, discipline, max(0, page.available_rooms))
        if page.available_rooms > 0:
            # The availability walk saw a free room: let waiting requests
            # search right away instead of sitting out the memo.
            self._forget_full(discipline)
        # Free ride: the education dropdown on this page IS the authoritative
        # course list — harvest it so the Discord chooser never misses a
        # newly added course.
        harvest = walk["harvest"][discipline]
        for label in page.courses:
            name, days = _clean_course_label(label)
            if not name:
                continue
            if days is None:
                days = _static_days(discipline, name)
            harvest.setdefault(name, days)

    async def _load_availability_walk(self) -> dict | None:
        """The unfinished walk to resume, or None to start a new one (none
        saved, unreadable, or too old to mix with fresh readings). Counts
        each resume as one more run."""
        raw = await self.state.get(AVAILABILITY_WALK_STATE_KEY)
        if not raw:
            return None
        try:
            walk = json.loads(raw)
            started = float(walk["started_at"])
            walk["queue"] = [(str(d), int(b)) for d, b in walk["queue"]]
            int(walk["pos"])
            walk["counts"], walk["complete"], walk["harvest"]
        except (ValueError, TypeError, KeyError):
            await self.state.delete(AVAILABILITY_WALK_STATE_KEY)
            return None
        age = dt.datetime.now(dt.timezone.utc).timestamp() - started
        if age > AVAILABILITY_WALK_MAX_AGE_S:
            log.info("training availability: discarding a walk started %.0f min "
                     "ago at %d/%d academies; starting over",
                     age / 60, walk["pos"], len(walk["queue"]))
            await self.state.delete(AVAILABILITY_WALK_STATE_KEY)
            return None
        walk["ticks"] = int(walk.get("ticks") or 1) + 1
        log.info("training availability: resuming walk at %d/%d academies",
                 walk["pos"], len(walk["queue"]))
        return walk

    async def _save_availability_walk(self, walk: dict) -> None:
        await self.state.set(AVAILABILITY_WALK_STATE_KEY, json.dumps(walk))

    async def _store_course_harvest(
        self, harvest: dict[str, dict[str, int]]
    ) -> None:
        """Merge the walked course lists into state, per discipline — an
        agency whose academies could not be read keeps its previous list
        (an empty harvest is indistinguishable from a read failure)."""
        raw = await self.state.get(TRAINING_COURSES_STATE_KEY)
        stored: dict = {}
        if raw:
            try:
                data = json.loads(raw)
                if isinstance(data, dict) and isinstance(data.get("courses"), dict):
                    stored = data["courses"]
            except ValueError:
                stored = {}
        changed = False
        for key, courses in harvest.items():
            if courses:
                stored[key] = courses
                changed = True
        if not changed:
            return
        await self.state.set(TRAINING_COURSES_STATE_KEY, json.dumps({
            "courses": stored,
            "at": int(dt.datetime.now(dt.timezone.utc).timestamp()),
        }))
        # A course the game just added gets its board code right away, so
        # the guide lists it as [CODE] on the next upkeep.
        await assign_auto_codes(self.state)

    async def cached_availability(self) -> dict | None:
        """The last availability walk as ``{"counts": {...}, "at": epoch}``,
        or None when no walk has completed yet."""
        raw = await self.state.get(AVAILABILITY_STATE_KEY)
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(data, dict) or not isinstance(data.get("counts"), dict):
            return None
        return data

    async def refresh_availability(
        self, *, max_age_seconds: int = 50 * 60
    ) -> dict | None:
        """The hourly refresh behind the class-availability panel.

        Reuses the cache when a recent walk (the guide refresh, or a prior
        pass of this job) already collected the numbers — the two hourly
        consumers must not double the game traffic — and walks the
        academies otherwise. Returns the fresh cache entry, or None when
        the walk failed and nothing usable is cached."""
        cached = await self.cached_availability()
        now = int(dt.datetime.now(dt.timezone.utc).timestamp())
        if cached and now - int(cached.get("at") or 0) < max_age_seconds:
            return cached
        if await self._collect_availability() is None:
            return cached
        # Fresh numbers: let the next board poll rewrite the guide overview
        # now instead of at its hourly slot — that slot is independent of
        # this walk, so the board could show the previous reading (or a
        # "numbers from …" stale line) for up to an hour.
        await self.state.delete(self._guide_refreshed_key())
        return await self.cached_availability()

    async def parse_request(self, post: BoardPost) -> dict | None:
        # Match against the LIVE course catalog (harvested from the academy
        # pages) — the built-in list goes stale as the game adds courses,
        # and a missing name used to fuzz onto the nearest wrong one.
        catalog = await merged_course_catalog(self.state)
        unlimited = self._is_unlimited(post.author_mc_id)
        matches, ambiguous = match_trainings(
            post.content, catalog,
            max_count=None if unlimited else MAX_CLASSES_PER_REQUEST,
            extra_codes=await merged_course_codes(self.state),
        )
        if not matches and not ambiguous:
            return None  # chatter, not a training request
        payload = {
            "trainings": [
                {
                    "discipline": m.discipline, "name": m.name,
                    "duration": m.duration_days, "count": m.count,
                }
                for m in matches
            ],
            "ambiguous": [
                {"name": a.name, "disciplines": list(a.disciplines)} for a in ambiguous
            ],
        }
        if unlimited:
            payload["override"] = True
        return self.request_data(post, payload)

    def _is_unlimited(self, mc_user_id: int | None) -> bool:
        """Is this requester on ``automation.training.unlimited_requesters``?"""
        allowed = getattr(self._auto, "unlimited_requesters", ()) or ()
        return mc_user_id is not None and int(mc_user_id) in allowed

    async def _on_unmatched_post(self, post: BoardPost) -> None:
        """Answer a post in which NO course name was recognized.

        Members used to get complete silence here: a mistyped course (the
        live case was "SWOT") produced no request, no reply and no log —
        the post just vanished. Now the post is removed from the board
        (live mode) and the member gets ONE notice: an in-game PM with the
        reason, the closest names and how to request — or the board notice
        when the PM can't be delivered. The notice (not the removal) is
        switchable via ``automation.training.hint_when_unmatched``."""
        if self._is_unlimited(post.author_mc_id):
            return  # the admin's own notes on the board are not requests
        # Not a request that works: off the board at the next sweep. The
        # member is told why below (PM, or the board notice as fallback).
        await self._remove_post_now(self.thread_id, post.post_id)
        if not self._auto.hint_when_unmatched:
            return
        if not re.search(r"[a-z]", post.content or "", re.IGNORECASE):
            return  # emoji/punctuation only — nothing to be helpful about
        catalog = await merged_course_catalog(self.state)
        suggestions = suggest_courses(post.content, catalog)
        guess = (
            " Did you mean: " + ", ".join(suggestions) + "?" if suggestions else ""
        )
        if await self._notify_failure(
            post.author_name,
            "no known course name was found in your post, so it was "
            f"removed from the board.{guess}",
            original=post.content,
        ):
            return
        lines = [
            f"Training request not recognized for {post.author_name or 'member'}.",
            "",
            "No known course name was found in this post.",
        ]
        if suggestions:
            lines.append("Did you mean: " + ", ".join(suggestions) + "?")
        lines += [
            "",
            _how_to_request(self._auto.min_contribution_rate),
            "",
            ASK_ADMIN_LINE,
        ]
        await self.reply("\n".join(lines))

    async def execute_request(self, request, *, announce: bool) -> None:
        payload = json.loads(request["payload"] or "{}")

        # TRUTHY check on purpose: a terminal attempt used to leave
        # "pending_trainings": [] behind, and the key-presence check then
        # turned every admin Approve-retry into a guaranteed no-op (zero
        # courses -> "skipped: only ambiguous names found").
        if payload.get("pending_trainings"):
            # Retry: only the trainings (and copy counts) still marked busy.
            match_counts = [
                (
                    TrainingMatch(discipline=t["discipline"], name=t["name"],
                                  duration_days=0),
                    clamp_class_count(t.get("count", 1)),
                )
                for t in payload["pending_trainings"]
            ]
            ambiguous: list[AmbiguousMatch] = []
        else:
            # An override row (unlimited requester) keeps its count as-is.
            count_of = (
                _override_count if payload.get("override") else clamp_class_count
            )
            match_counts = [
                (
                    TrainingMatch(
                        discipline=t["discipline"], name=t["name"],
                        duration_days=t.get("duration", 0),
                    ),
                    count_of(t.get("count", 1)),
                )
                for t in payload.get("trainings", [])
            ]
            ambiguous = [
                AmbiguousMatch(name=a["name"], disciplines=tuple(a["disciplines"]))
                for a in payload.get("ambiguous", [])
            ]
            # Contribution gate, FAIL-CLOSED: an unknown rate must never
            # open a free class (a never-set donation shows NO rate on the
            # roster — exactly how a 0% contributor got a class opened).
            # Unknown requesters wait for the next members sync instead.
            # Applies to every BOARD row and to Discord rows with a linked
            # MC account; web-console rows (thread 0, no MC id) are the
            # operator's own, exempt like the other member gates there.
            minimum = self._auto.min_contribution_rate
            gated = (
                not self.is_discord_request(request)
                or request["requester_mc_id"] is not None
            )
            if minimum > 0 and gated:
                known, rate = await self.roster_contribution(
                    request["requester_mc_id"]
                )
                if not known:
                    retry_at = (
                        dt.datetime.now(dt.timezone.utc)
                        + dt.timedelta(minutes=30)
                    ).isoformat()
                    await self.requests.set_status(
                        request["id"], "waiting",
                        "requester is not on the stored roster yet — the "
                        "contribution gate retries after the next members "
                        "sync",
                        bump_attempts=True, next_attempt_at=retry_at,
                        announce=False,
                    )
                    if announce:
                        await self.reply_for(
                            request,
                            f"@{request['requester_name']}: your training "
                            "request is on hold until your alliance "
                            "contribution can be verified (usually within "
                            "the hour).",
                        )
                    return
                if rate < minimum:
                    await self.requests.set_status(
                        request["id"], "skipped",
                        f"contribution rate {rate:g}% is below the required "
                        f"{minimum:g}%",
                    )
                    if not self.is_discord_request(request):
                        await self._remove_post_now(
                            request["thread_id"], request["post_id"]
                        )
                        if await self._notify_failure(
                            request["requester_name"],
                            f"your alliance contribution is {rate:g}%, the "
                            f"minimum is {minimum:g}%. Raise it, then post "
                            "your request again.",
                            original=await self._original_post(request),
                        ):
                            return
                    await self.reply_for(
                        request,
                        f"@{request['requester_name']}: your training request "
                        f"was not processed — your alliance contribution is "
                        f"{rate:g}%, the minimum is {minimum:g}%.\n\n"
                        + donation_instructions(minimum)
                        + f"\n\n{ASK_ADMIN_LINE}"
                    )
                    return

        await self._process(request, payload, match_counts, ambiguous, announce=announce)

    async def _process(
        self,
        request,
        payload: dict,
        match_counts: list[tuple[TrainingMatch, int]],
        ambiguous: list[AmbiguousMatch],
        *,
        announce: bool,
    ) -> None:
        request_id = request["id"]
        requester = request["requester_name"]
        results: list[dict] = []
        opened: list[dict] = []       # {name, building_id, dry_run}
        could_not: list[str] = []     # "- {name}: {friendly reason}" lines
        pending: list[dict] = []      # transient failures worth retrying
        predicted_free_at: list[dt.datetime] = []  # model: when a room frees up
        unpredicted = False  # a busy course the model has no end time for
        opened_any = False

        ambiguous_reasons = [self._ambiguity_help(a) for a in ambiguous]
        override = bool(payload.get("override"))

        # A class that had to WAIT for a free classroom (this request was
        # already retried at least once) is opened for 12h so the members who
        # waited still have time to join; a first-try class opens for the
        # normal 1h.
        deferred = (request["attempts"] or 0) > 0 or bool(payload.get("waited"))
        signup = (
            ALLIANCE_SIGNUP_SECONDS_DEFERRED if deferred else ALLIANCE_SIGNUP_SECONDS
        )

        for match, want in match_counts:
            # Discord requests may ask for several copies of the same class
            # (capped at MAX_CLASSES_PER_REQUEST); board requests are 1.
            remaining = want
            reminder_scheduled = False
            while remaining > 0:
                outcome = await self._open_training(match, duration=signup)
                results.append({
                    "training": match.name,
                    "outcome": outcome["status"],
                    "building_id": outcome.get("building_id"),
                })
                if outcome["status"] == "opened":
                    remaining -= 1
                    opened_any = True
                    opened.append({
                        "name": match.name,
                        "building_id": outcome["building_id"],
                        "dry_run": bool(outcome.get("dry_run")),
                    })
                    if not reminder_scheduled:
                        # The copies share start + duration: one ping covers all.
                        await self._maybe_schedule_reminder(request_id, payload, match)
                        reminder_scheduled = True
                    continue
                if outcome["status"] == "uncertain":
                    # Submitted but unproven — NEVER re-post this copy (a
                    # false negative would double-open it).
                    remaining -= 1
                    opened_any = True
                    could_not.append(
                        f"- {match.name}: submitted to academy "
                        f"{outcome['building_id']} but the opening could not be "
                        "confirmed — please double-check."
                    )
                    continue
                if outcome["status"] == "busy" and override:
                    # The `!fra classes` override: no queue — stop here and
                    # say how many of the wanted copies fit.
                    done = want - remaining
                    could_not.append(
                        f"- {match.name}: opened {done} of {want} — no free "
                        "classroom left for the rest."
                        if done else
                        f"- {match.name}: "
                        f"{_friendly_failure(match.discipline, outcome['reason'])}"
                    )
                elif outcome["status"] == "busy":
                    # Classrooms exhausted mid-way: park the copies still
                    # wanted and retry them at the next pass.
                    pending.append({
                        "discipline": match.discipline, "name": match.name,
                        "count": remaining,
                    })
                    if outcome.get("free_at") is not None:
                        predicted_free_at.append(outcome["free_at"])
                    else:
                        unpredicted = True
                else:  # failed — permanent for this course, drop every copy
                    could_not.append(
                        f"- {match.name}: "
                        f"{_friendly_failure(match.discipline, outcome['reason'])}"
                    )
                break

        next_attempt_at: str | None = None
        bump = False
        if pending:
            status = "waiting"
            detail = "retrying: " + ", ".join(
                f"{p['name']} ×{p['count']}" if p["count"] > 1 else p["name"]
                for p in pending
            )
            # Busy retries must be BOUNDED: bump attempts so MAX_ATTEMPTS can
            # end a hopeless request (e.g. no academy of that discipline
            # exists), and back off so each retry doesn't re-walk the whole
            # academy list every poll. EXCEPT when every busy course is only
            # waiting for a room the classroom model expects to free up:
            # that wait is bounded by MAX_CLASSROOM_WAIT instead, so a member
            # isn't turned away after ~3 hours when the room frees tomorrow.
            now = dt.datetime.now(dt.timezone.utc)
            waiting_for_room = (
                bool(predicted_free_at) and not unpredicted
                and _age(request, now) < MAX_CLASSROOM_WAIT
            )
            bump = not waiting_for_room
            retry = now + dt.timedelta(minutes=RETRY_MINUTES)
            if predicted_free_at:
                # The classroom model expects a class to end sooner: retry
                # right after that instead of waiting out the full backoff.
                soonest = min(predicted_free_at) + dt.timedelta(
                    seconds=MODEL_RETRY_SLACK_SECONDS
                )
                retry = min(retry, max(
                    soonest, now + dt.timedelta(seconds=MIN_MODEL_RETRY_SECONDS)
                ))
                detail += (
                    "; a classroom is expected to free up "
                    f"{min(predicted_free_at).strftime('%a %H:%M UTC')}"
                )
            next_attempt_at = retry.isoformat()
        elif opened_any:
            status = "done"
            detail = "; ".join(f"{r['training']}: {r['outcome']}" for r in results)
        elif match_counts:
            status = "failed"
            detail = "; ".join(f"{r['training']}: {r['outcome']}" for r in results)
        else:
            status = "skipped"
            detail = "only ambiguous names found"

        # Preserve Discord flags (discord_user_id/remind/channel_id) across
        # retries — the payload is rewritten every attempt. pending_trainings
        # is only stored while there IS partial progress: an empty list on a
        # terminal write would shadow the original course list on a later
        # admin re-queue.
        merged = dict(payload)
        merged["results"] = results
        if pending:
            merged["pending_trainings"] = pending
            # Marks a class that had to wait, for the 12h sign-up window —
            # the attempt count no longer shows it on a classroom wait.
            merged["waited"] = True
        else:
            merged.pop("pending_trainings", None)
        await self.requests.set_status(
            request_id,
            status,
            detail,
            payload=json.dumps(merged),
            next_attempt_at=next_attempt_at,
            bump_attempts=bump,
            announce=announce or status in ("done", "failed"),
        )

        # A board request that ended with NOTHING opened and nothing queued
        # is a failure: the member gets it as an in-game PM (reason + how to
        # request), and only when that cannot be delivered as the board
        # notice below. Only-ambiguous names are the member's mistake, so
        # that post leaves the board right away.
        pm_sent = False
        if (
            not self.is_discord_request(request)
            and not opened_any and not pending
            and status in ("failed", "skipped")
        ):
            if status == "skipped":
                await self._remove_post_now(request["thread_id"], request["post_id"])
            reasons = [
                line[2:] if line.startswith("- ") else line for line in could_not
            ] + ambiguous_reasons
            pm_sent = await self._notify_failure(
                requester, "\n".join(reasons) or detail,
                original=await self._original_post(request),
            )

        # Board feedback in the reference bot's format. Interim (busy)
        # states stay quiet after the first notice; terminal states and
        # successes always report.
        if not pm_sent and (announce or opened_any or could_not):
            reply = _board_reply(
                requester, opened, could_not, ambiguous_reasons,
                pending=[
                    f"{p['name']} ×{p['count']}" if p["count"] > 1 else p["name"]
                    for p in pending
                ] if pending and announce else [],
            )
            if reply:
                await self.reply_for(request, reply)

        # A board requester gets the reference bot's success notification as
        # an in-game PM (board posts carry no Discord identity). Only real
        # opens — never dry-run — and only for board-sourced requests.
        real_opened = [o for o in opened if not o["dry_run"]]
        if real_opened and not self.is_discord_request(request) and not self.dry_run:
            await self._notify_ingame(requester, real_opened)

    async def _on_give_up(self, request) -> None:
        """Tell the member when a training request is abandoned after repeated
        'no free classroom' — the classes stayed full for too long."""
        try:
            payload = json.loads(request["payload"] or "{}")
        except (ValueError, TypeError):
            payload = {}
        pending = payload.get("pending_trainings") or []
        names = ", ".join(
            p.get("name", "?") for p in pending if isinstance(p, dict)
        ) or "the requested class(es)"
        who = request["requester_name"] or "member"
        if not self.is_discord_request(request) and await self._notify_failure(
            request["requester_name"],
            f"No free classroom became available for: {names}. The current "
            "classes are likely full - please try again later.",
            original=await self._original_post(request),
            include_how_to=False,
        ):
            return
        await self.reply_for(request, (
            f"Training request could not be completed for {who}.\n\n"
            f"No free classroom became available for: {names}. "
            "The current classes are likely full — please try again later."
        ))

    async def _maybe_schedule_reminder(
        self, request_id: int, payload: dict, match: TrainingMatch
    ) -> None:
        """Discord requesters can opt into a ping once the course should be
        finished (start + the catalog duration in days)."""
        user_id = payload.get("discord_user_id")
        if not payload.get("remind") or not user_id:
            return
        days = match.duration_days or DISCIPLINES.get(match.discipline, {}).get(match.name, 0)
        if not days:
            return  # unknown duration: can't estimate an end time
        due = (
            dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=days)
        ).isoformat()
        await self.reminders.add(
            discord_user_id=int(user_id),
            channel_id=payload.get("channel_id"),
            training=match.name,
            due_at=due,
            request_id=request_id,
        )

    # ------------------------------------------------------------------

    def _ambiguity_help(self, ambiguity: AmbiguousMatch) -> str:
        # The reference bot's ambiguity description, verbatim structure.
        options = ", ".join(
            f"{_AGENCY_PREFIX.get(d, d)} - {ambiguity.name}"
            for d in sorted(ambiguity.disciplines)
        )
        return (
            f"{ambiguity.name} exists in multiple academy types. "
            f"Use one of: {options}."
        )

    async def _original_post(self, request) -> str | None:
        """The board text a request came from (None for Discord rows)."""
        if self.is_discord_request(request) or not request["post_id"]:
            return None
        return await self.board_repo.content(
            int(request["thread_id"]), int(request["post_id"])
        )

    async def _remove_post_now(self, thread_id: int, post_id: int | None) -> None:
        """A WRONG request (nothing recognized, contribution too low, only
        ambiguous names) leaves the board at the next cleanup sweep instead
        of after the 12h grace: the member is told privately why, and the
        board stays a list of requests that work. Live mode only, like
        every board deletion."""
        if self.dry_run or not thread_id or not post_id:
            return
        await self.deletions.schedule(
            int(thread_id), int(post_id),
            due_at=dt.datetime.now(dt.timezone.utc).isoformat(),
            reason="wrong training request",
        )

    async def _notify_failure(
        self,
        requester: str | None,
        reason: str,
        *,
        original: str | None = None,
        include_how_to: bool = True,
    ) -> bool:
        """Tell a BOARD requester in an in-game PM that their request did not
        work, why, and how to request correctly. True when the game
        confirmed delivery; False (no PM in dry-run, opted out, or the send
        failed) tells the caller to fall back to the board reply, so a
        member is never left without an answer."""
        from ..mc.messages import send_ingame_message
        from ..mc.pm_optout import PM_OPTOUT_FOOTER

        if self.dry_run or not requester:
            return False
        if not await self.prefs.ingame_pms_enabled_for_name(requester):
            log.info("training: %s opted out of in-game PMs — board notice", requester)
            return False
        lines = [
            f"Hi {requester},",
            "",
            "Your training request could not be processed.",
        ]
        if original and original.strip():
            text = " ".join(original.split())
            if len(text) > 200:
                text = text[:197] + "..."
            lines += ["", f'Your post: "{text}"']
        lines += ["", f"Reason: {reason}"]
        if include_how_to:
            lines += ["", _how_to_request(self._auto.min_contribution_rate)]
        lines += ["", ASK_ADMIN_LINE, "", PM_OPTOUT_FOOTER]
        try:
            return bool(await send_ingame_message(
                self.client, requester, "Training request not processed",
                "\n".join(lines),
            ))
        except Exception:  # noqa: BLE001 - fall back to the board notice
            log.exception("training: failure PM to %s failed", requester)
            return False

    async def _notify_ingame(self, requester: str | None, opened: list[dict]) -> None:
        """The reference bot's success notification for board requesters:
        an in-game MissionChief PM (board posts carry no Discord identity)."""
        from ..mc.messages import send_ingame_message
        from ..mc.pm_optout import PM_OPTOUT_FOOTER

        if not requester:
            return
        if not await self.prefs.ingame_pms_enabled_for_name(requester):
            log.info("training: %s opted out of in-game PMs — no PM", requester)
            return
        lines: list[str] = []
        for (name, building_id), n in _group_opened(opened):
            lines.append(
                "Your training has been started automatically: "
                f"{name} ({_classes(n)}, free)."
            )
            if building_id:
                lines.append(
                    "Academy: https://www.missionchief.com/buildings/"
                    f"{building_id}"
                )
        lines.append("")
        lines.append(COURSE_JOIN_INSTRUCTIONS)
        lines.append("")
        lines.append(PM_OPTOUT_FOOTER)
        try:
            await send_ingame_message(
                self.client, requester, "Training request", "\n".join(lines)
            )
        except Exception:  # noqa: BLE001 - a PM must never fail the request
            log.exception("training: in-game PM to %s failed", requester)

    async def open_classes_override(
        self, match: TrainingMatch, count: int, *,
        duration: int = ALLIANCE_SIGNUP_SECONDS,
    ) -> dict:
        """Admin override: open ``count`` copies of one course with no
        per-request cap, no queue and no retry — it stops at the first
        copy that cannot be opened (classrooms full, course not offered).

        Returns ``{"opened": [building_id, ...], "uncertain": [...],
        "stopped": status or None, "reason": str or None, "dry_run": bool}``.
        An ``uncertain`` copy was submitted but not confirmed; it still
        counts toward ``count`` (re-posting it risks a double open)."""
        opened: list[int] = []
        uncertain: list[int] = []
        dry_run = False
        for _ in range(max(0, int(count))):
            outcome = await self._open_training(match, duration=duration)
            if outcome["status"] == "opened":
                opened.append(outcome["building_id"])
                dry_run = dry_run or bool(outcome.get("dry_run"))
                continue
            if outcome["status"] == "uncertain":
                uncertain.append(outcome["building_id"])
                continue
            log.info("training override: %s stopped after %d opened (%s)",
                     match.name, len(opened), outcome.get("reason"))
            return {"opened": opened, "uncertain": uncertain,
                    "stopped": outcome["status"],
                    "reason": outcome.get("reason"), "dry_run": dry_run}
        log.info("training override: %s — %d of %d opened", match.name,
                 len(opened), count)
        return {"opened": opened, "uncertain": uncertain, "stopped": None,
                "reason": None, "dry_run": dry_run}

    async def _open_training(
        self, match: TrainingMatch, *, duration: int = ALLIANCE_SIGNUP_SECONDS
    ) -> dict:
        """Try to open one class.

        Returns a dict with ``status`` one of:
          * ``opened``    — class confirmed open (building_id set)
          * ``uncertain`` — POST accepted but couldn't verify (building_id set)
          * ``busy``      — transient (no free classroom / list failed); retry
          * ``failed``    — permanent (course not offered here)
        """
        memo = self._full_memo(match.discipline)
        if memo is not None:
            # Another request just read every academy of this discipline and
            # found them all full: don't spend 30-40 page loads to learn the
            # same thing again.
            return {"status": "busy", "reason": memo[0], "free_at": memo[1]}
        try:
            academies = await self._find_academies(match.discipline)
        except MissionChiefError as exc:
            return {"status": "busy", "reason": f"could not list academies ({exc})"}
        if not academies:
            # Distinct from "classrooms full": detection found NO academy at
            # all. Full academies still show up here (their rooms are checked
            # per building below) — an empty list means the API and the
            # alliance list both came back without one, i.e. detection broke
            # or the alliance really has no academy of this discipline.
            # A ROTTED SESSION is the classic cause: some pages serve the
            # login form at HTTP 200, which parses as an empty list — name
            # it, so the retry detail (and the watchdog) show the real
            # problem instead of an eternal "no academy found".
            reason = (
                f"no {match.discipline} academy could be found "
                "(detection failed, or none is built)"
            )
            try:
                if not await self.client.verify_session():
                    reason = (
                        "MissionChief session/login problem while listing "
                        "academies — will retry after re-login"
                    )
            except Exception:  # noqa: BLE001 — the check is best-effort
                pass
            log.warning("training: %s", reason)
            return {"status": "busy", "reason": reason}

        # Let the log-based classroom model steer the ORDER: academies it
        # expects to have a free room are tried first (in their usual order,
        # preferred academy first), the rest after. Every academy is still
        # read before giving up, so a room the model missed (a class bought
        # off with coins that never reached the log) is still found.
        predicted_free, free_at = await self._classroom_forecast(
            match.discipline, academies
        )
        if predicted_free:
            academies = (
                [a for a in academies if a.building_id in predicted_free]
                + [a for a in academies if a.building_id not in predicted_free]
            )

        last_reason = "no suitable academy"
        busy = False
        full = 0  # academies read fine and without any free classroom
        pages = 0
        for academy in academies:
            path = f"/buildings/{academy.building_id}"
            pages += 1
            try:
                page = parse_academy_page(await self.client.fetch_page(path))
            except MissionChiefError as exc:
                last_reason = f"could not load academy {academy.building_id} ({exc})"
                busy = True
                continue

            if page.action is None and page.all_full:
                # Fully booked: the game hides the form. Busy (retry later),
                # not a broken academy.
                last_reason = f"academy {academy.building_id} has no free classroom"
                busy = True
                full += 1
                continue
            if page.action is None or page.authenticity_token is None:
                last_reason = f"academy {academy.building_id} has no education form"
                continue
            if page.available_rooms < 1:
                full += 1  # counted for the memo, whatever the course checks say
            course_value = page.find_course_value(match.name)
            if course_value is None:
                last_reason = (
                    f"course '{match.name}' not offered by academy {academy.building_id}"
                )
                continue
            if page.costs and BOARD_FEE not in page.costs:
                last_reason = f"academy {academy.building_id} does not allow a free class"
                continue
            if page.available_rooms < 1:
                last_reason = f"academy {academy.building_id} has no free classroom"
                busy = True
                continue

            if self.dry_run:
                log.info(
                    "DRY-RUN: would open '%s' in academy %s (form %s)",
                    match.name, academy.building_id, page.action,
                )
                return {
                    "status": "opened",
                    "building_id": academy.building_id,
                    "dry_run": True,
                }

            rooms_before = page.available_rooms
            try:
                status, _, _ = await self.client.post_form(
                    page.action,
                    {
                        "utf8": "✓",
                        "authenticity_token": page.authenticity_token,
                        "building_rooms_use": "1",
                        "education_select": course_value,
                        "alliance[duration]": str(duration),
                        "alliance[cost]": str(BOARD_FEE),
                        "commit": "Educate",
                    },
                    referer=self.client.url(path),
                )
            except CircuitOpenError as exc:
                # Raised by the pacer BEFORE anything was sent — retrying is
                # safe (unlike the ambiguous submit errors below).
                return {"status": "busy", "reason": str(exc)}
            except MissionChiefError as exc:
                # A submit error may or may not have landed — do NOT try
                # another academy (that risks a double open). Report
                # uncertain so an admin verifies.
                log.warning("Training POST to %s errored: %s", academy.building_id, exc)
                return {
                    "status": "uncertain",
                    "building_id": academy.building_id,
                    "reason": str(exc),
                }
            if status >= 400:
                last_reason = f"MissionChief rejected the request (HTTP {status})"
                continue

            # The POST returned <400, so it likely landed. Verify by
            # re-reading the classroom count; but never POST elsewhere
            # after this point — that would double-open on a false
            # negative. Verification only downgrades to 'uncertain'.
            try:
                after = parse_academy_page(await self.client.fetch_page(path))
                if after.available_rooms >= rooms_before and after.action is not None:
                    return {
                        "status": "uncertain",
                        "building_id": academy.building_id,
                        "reason": "classroom count did not drop",
                    }
            except MissionChiefError:
                return {
                    "status": "uncertain",
                    "building_id": academy.building_id,
                    "reason": "could not verify",
                }
            log.info(
                "training: opened %s in academy %s after %d page(s) (model %s)",
                match.name, academy.building_id, pages,
                "predicted it free" if academy.building_id in predicted_free
                else "did not predict it",
            )
            return {"status": "opened", "building_id": academy.building_id}

        if busy and full == len(academies):
            # EVERY academy was read and none has a free classroom — true for
            # any course of this discipline, so other requests can skip the
            # search until the memo expires (or the model's predicted end).
            self._remember_full(match.discipline, full, free_at)
            last_reason = self._full_memo_reason(match.discipline) or last_reason
        return {
            "status": "busy" if busy else "failed",
            "reason": last_reason,
            "free_at": free_at,
        }

    async def _find_academies(self, discipline: str) -> list[AcademyListing]:
        """Alliance academies for a discipline, preferred building first.

        Academies come by building type-id (the icon = the type) from
        ``/api/buildings`` (our own account) and ``/api/alliance_buildings``
        (every member's). Only when the alliance endpoint does not answer is
        the alliance-buildings scrape (``/verband/gebauede``, the list the
        reference bot always used) unioned in: ``/api/buildings`` alone
        misses other members' academies, and the scrape depends on scraped
        keywords/buttons."""
        candidates, typed_ok = await self._academies_from_api(discipline)
        if not typed_ok:
            seen = {a.building_id for a in candidates}
            try:
                for listing in await self._academies_from_list(discipline):
                    if listing.building_id not in seen:
                        seen.add(listing.building_id)
                        candidates.append(listing)
            except MissionChiefError as exc:
                # The scrape failing must not discard what the API found.
                if not candidates:
                    raise
                log.warning(
                    "training: alliance building list unavailable (%s); "
                    "using the %d API-found %s academies only",
                    exc, len(candidates), discipline,
                )
        preferred_id = self._auto.preferred_academies.get(discipline)
        candidates.sort(key=lambda a: 0 if a.building_id == preferred_id else 1)
        if not candidates and preferred_id:
            # Everything failed us; still try the known building.
            candidates = [
                AcademyListing(
                    building_id=preferred_id,
                    name=f"Preferred {discipline} academy",
                    discipline=discipline,
                    has_start_button=True,
                )
            ]
        return candidates

    async def _academies_from_api(
        self, discipline: str
    ) -> tuple[list[AcademyListing], bool]:
        """API academies for one discipline, plus whether the alliance-wide
        list answered (then the keyword scrape is redundant)."""
        typed, alliance_ok = await self._typed_academy_ids()
        return [
            AcademyListing(
                building_id=building_id,
                name=f"{discipline} academy #{building_id}",
                discipline=discipline,
                has_start_button=True,
            )
            for building_id in typed.get(discipline, [])
        ], alliance_ok

    async def _typed_academy_ids(self) -> tuple[dict[str, list[int]], bool]:
        """``{discipline: [academy ids]}`` by building TYPE-ID from
        ``/api/buildings`` (our own account) and ``/api/alliance_buildings``
        (every member's alliance-shared building), plus whether the alliance
        endpoint returned a usable list.

        When it did, the result is complete and authoritative: the
        ``/verband/gebauede`` keyword scrape filed every prison whose row
        mentions "police" (jail icons, "County Police Jail") as a police
        academy — 600+ alliance prisons, walked page by page each hour, so
        the availability walk never finished inside its 60-minute cap and
        the cache went stale for days."""
        out: dict[str, list[int]] = {key: [] for key in _AGENCY_ORDER}
        seen: set[int] = set()
        alliance_ok = False
        id_to_disc = {tid: disc for disc, tid in ACADEMY_TYPE_IDS.items()}
        unknown: dict[int, list[int]] = {}
        for path in (API_BUILDINGS_PATH, API_ALLIANCE_BUILDINGS_PATH):
            try:
                # No coordinate requirement: we only need id + type here,
                # and a record without lat/lon must not hide an academy.
                buildings = parse_api_buildings(
                    await self.client.fetch_page(path), require_coordinates=False
                )
            except MissionChiefError as exc:
                log.info("training: %s unavailable (%s)", path, exc)
                continue
            except Exception as exc:  # noqa: BLE001 — bad/non-JSON body
                log.warning("training: could not parse %s (%s)", path, exc)
                continue
            if path == API_ALLIANCE_BUILDINGS_PATH and buildings:
                alliance_ok = True
            for b in buildings:
                if b.building_id is None or b.building_id in seen:
                    continue
                disc = id_to_disc.get(b.building_type_id)
                if disc:
                    seen.add(b.building_id)
                    out[disc].append(b.building_id)
                elif (
                    b.building_type_id is not None
                    and b.building_type_id not in KNOWN_NON_ACADEMY_TYPE_IDS
                ):
                    seen.add(b.building_id)
                    unknown.setdefault(b.building_type_id, []).append(b.building_id)
        academy_types = await self._probe_academy_types(unknown)
        for type_id in sorted(academy_types):
            out.setdefault(OTHER, []).extend(unknown[type_id])
        return out, alliance_ok

    async def _probe_academy_types(
        self, unknown: dict[int, list[int]]
    ) -> set[int]:
        """Which of these unknown building type-ids are academies.

        The game occasionally adds a building type; when it is an academy,
        its courses belong in the forms under "other". One building per
        type is opened once and checked for an education form (or the
        "classrooms are all full" notice); the verdict is cached, so steady
        state costs no fetch at all. A "no" is re-checked weekly — the
        probe may have hit an unreadable page."""
        raw = await self.state.get(ACADEMY_TYPE_PROBES_STATE_KEY)
        try:
            probes = json.loads(raw) if raw else {}
        except ValueError:
            probes = {}
        if not isinstance(probes, dict):
            probes = {}
        now = int(dt.datetime.now(dt.timezone.utc).timestamp())
        changed = False
        academies: set[int] = set()
        for type_id, ids in unknown.items():
            verdict = probes.get(str(type_id))
            if isinstance(verdict, dict) and (
                verdict.get("academy")
                or now - int(verdict.get("at") or 0)
                < ACADEMY_TYPE_PROBE_RECHECK_SECONDS
            ):
                if verdict.get("academy"):
                    academies.add(type_id)
                continue
            try:
                page = parse_academy_page(
                    await self.client.fetch_page(f"/buildings/{ids[0]}")
                )
            except MissionChiefError as exc:
                log.debug("training: probe of building type %s failed (%s)",
                          type_id, exc)
                continue
            is_academy = page.action is not None or page.all_full
            probes[str(type_id)] = {"academy": is_academy, "at": now}
            changed = True
            if is_academy:
                academies.add(type_id)
                log.warning(
                    "training: building type %s is an academy the bot does "
                    "not know — its courses are listed under Other", type_id,
                )
        if changed:
            await self.state.set(ACADEMY_TYPE_PROBES_STATE_KEY, json.dumps(probes))
        return academies

    async def _academies_from_list(self, discipline: str) -> list[AcademyListing]:
        listings: list[AcademyListing] = []
        path = ALLIANCE_BUILDINGS_PATH
        for _ in range(MAX_ACADEMY_LIST_PAGES):
            html = await self.client.fetch_page(path)
            page_listings, next_path = await parse_alliance_buildings_off_loop(html)
            listings.extend(page_listings)
            if not next_path:
                break
            path = next_path
        return [
            listing
            for listing in listings
            if listing.discipline == discipline and listing.has_start_button
        ]

    async def _academy_ids_by_discipline(self) -> dict[str, list[int]]:
        """``{discipline: [academy building ids]}`` for the availability walk.

        By TYPE-ID from the buildings APIs (:meth:`_typed_academy_ids`) — the
        alliance endpoint sees every member's academy. Only when that
        endpoint does not answer is the keyword scrape of the alliance list
        merged in (the same fallback as :meth:`_find_academies`); the scrape
        may raise when the APIs found nothing, letting the caller treat it as
        "couldn't read"."""
        out, alliance_ok = await self._typed_academy_ids()
        if alliance_ok:
            return out
        seen = {bid for ids in out.values() for bid in ids}
        # Merge in the alliance-buildings scrape (keyword discipline). When
        # the API already produced academies, a scrape failure only costs us
        # the other members' academies — keep what we have.
        try:
            path = ALLIANCE_BUILDINGS_PATH
            for _ in range(MAX_ACADEMY_LIST_PAGES):
                html = await self.client.fetch_page(path)
                page_listings, nxt = await parse_alliance_buildings_off_loop(html)
                for listing in page_listings:
                    if listing.discipline in out and listing.building_id not in seen:
                        seen.add(listing.building_id)
                        out[listing.discipline].append(listing.building_id)
                if not nxt:
                    break
                path = nxt
        except MissionChiefError:
            if not any(out.values()):
                raise
            log.warning(
                "training availability: alliance building list unavailable; "
                "counting API-found academies only"
            )
        return out


def _overview_guide(min_rate: float) -> str:
    """The STABLE overview post, worded like the old bot's Training Request
    Guide. Starts with :data:`GUIDE_MARKER` so it's never re-parsed as a
    request; the course lists live in the per-agency posts below it."""
    return "\n".join([
        GUIDE_MARKER,
        "[b]Training Request Guide[/b]",
        "",
        "[b]HOW TO REQUEST (3 rules)[/b]",
        *_three_rules(min_rate, guide=True),
        "Wrong posts are removed and you get an in-game message explaining "
        f"why. {ASK_ADMIN_LINE}",
        "",
        "This post is maintained automatically by the Fire & Rescue Academy bot.",
        "",
        "[b]More details[/b]",
        "- Type one or more training names from the agency posts below.",
        "- Even quicker: every course has a short [code] — type it on its "
        "own (HAZ, swat, [Emc]: any capitalisation, brackets optional) and "
        "that exact class opens, no prefixes needed.",
        "- You can request multiple classes in one post, one per line or "
        "separated by commas.",
        "- Want several copies of one course? Add a count: x2 SWAT, 2x SWAT "
        f"or SWAT x2 (maximum {MAX_CLASSES_PER_REQUEST} per request).",
        "- Small typos are supported, but the exact names below work best.",
        "- Some trainings exist in more than one academy type. For those, use "
        "the prefixed text shown in the agency posts.",
        "- Example: use Fire Station - Lifeguard Training or Water Rescue - "
        "Lifeguard Training, not only Lifeguard Training.",
        "- Requests are opened as free alliance classes — one class per copy "
        "you asked for.",
        "- A class stays open to the whole alliance for 1 hour to join.",
        "",
        "[b]Discord requests[/b]",
        "You can also request trainings through the Discord request panel "
        f"or /training: up to {MAX_CLASSES_PER_REQUEST} classes of the same "
        f"course at once (each class holds {CLASS_CAPACITY} people), with an "
        "optional reminder when the course should be finished.",
        "",
        "[b]Guide posts[/b]",
        "The bot keeps one post per agency below with the exact names to use.",
        "",
        "[b]Examples[/b]",
        "HazMat",
        "HAZ",
        "x2 SWAT",
        "SWAT, K-9",
        "2x EMC",
        "Fire Station - Lifeguard Training",
        "LGTC",
    ])


def _discipline_guide(key: str, catalog=None, extra_codes=None) -> str:
    """One agency's request-text post (the old bot's per-agency guide):
    every course with its shorthand code and duration, with the
    disambiguating prefix spelled out for courses that exist in several
    academy types (the code itself never needs one). ``catalog`` is the
    merged live catalog, so a course the game added shows up here too."""
    catalog = catalog or DISCIPLINES
    ambiguous = _ambiguous_course_names(catalog)
    prefix = _AGENCY_PREFIX[key]
    lines = [
        _section_marker(key),
        f"[b]{_AGENCY_TITLES[key]} trainings[/b]",
        "",
        "Use one of these names in this topic to request a class — or "
        "just type the [code] on its own (any capitalisation, brackets "
        "optional):",
    ]
    from ..mc.trainings_catalog import PREFERRED_DISCIPLINE, _normalize

    for name, days in sorted(catalog.get(key, {}).items()):
        unit = "day" if days == 1 else "days"
        code = course_code(key, name, extra_codes)
        tag = f"[{code}] " if code else ""
        normalized = _normalize(name)
        if normalized in ambiguous and PREFERRED_DISCIPLINE.get(normalized) == key:
            # The bare name resolves HERE by preference (it names its own
            # academy) — no prefix needed in this section.
            lines.append(f"- {tag}{name} ({days} {unit})")
        elif normalized in ambiguous:
            lines.append(
                f"- {tag}{prefix} - {name} ({days} {unit}) - opens {name}"
            )
        else:
            lines.append(f"- {tag}{name} ({days} {unit})")
    return "\n".join(lines)
