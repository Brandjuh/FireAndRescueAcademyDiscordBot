"""How long someone had been a member when they left the alliance.

Two sources for the moment of joining, the most recent one wins:

* the alliance log ("added to the alliance"), exact to the minute;
* the "Member since" column of the game's member list, usually a date only.

A join that lies before an EARLIER departure belongs to a previous stay, so
it is not used. When nothing reliable remains the answer is None and callers
say nothing about the duration. ``members.first_seen_at`` is no source: for
everyone who was in before the bot started it is the bot's first scan.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
from dataclasses import dataclass

from ..db.database import Database
from ..mc.parsers.common import MC_TIMEZONE
from .log_dates import undated_log_dates

log = logging.getLogger(__name__)

UTC = dt.timezone.utc

DAY = "day"        # left within a day
WEEK = "week"      # left within a week
NORMAL = "normal"
LONG = "long"      # six months or longer
LONG_MONTHS = 6

_SLASH_RE = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})\b")
_DATE_FORMATS = (
    "%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y", "%Y-%m-%d",
)


def _plural(n: int, unit: str) -> str:
    return f"{n} {unit}" if n == 1 else f"{n} {unit}s"


@dataclass(frozen=True)
class Membership:
    joined_at: dt.datetime   # aware; noon game time when only a date is known
    left_at: dt.datetime     # aware
    exact: bool = True       # False: joined_at is a date, not a moment

    @property
    def _span(self) -> tuple[int, int]:
        """Whole calendar months, plus the days left over."""
        # UTC for exact moments: a clock change must not cost a day.
        zone = UTC if self.exact else MC_TIMEZONE
        start = self.joined_at.astimezone(zone).replace(tzinfo=None)
        end = self.left_at.astimezone(zone).replace(tzinfo=None)
        if not self.exact:
            start = start.replace(hour=0, minute=0, second=0, microsecond=0)
            end = end.replace(hour=0, minute=0, second=0, microsecond=0)
        months = (end.year - start.year) * 12 + end.month - start.month
        if _add_months(start, months) > end:
            months -= 1
        return months, (end - _add_months(start, months)).days

    @property
    def days(self) -> int:
        if self.exact:
            return (self.left_at - self.joined_at).days
        return (self.left_at.astimezone(MC_TIMEZONE).date()
                - self.joined_at.astimezone(MC_TIMEZONE).date()).days

    @property
    def bucket(self) -> str:
        if self.days < 1:
            return DAY
        if self.days < 7:
            return WEEK
        return LONG if self._span[0] >= LONG_MONTHS else NORMAL

    @property
    def text(self) -> str:
        """Plain English: "3 hours", "5 days", "1 year and 4 months"."""
        if self.days < 1:
            if not self.exact:
                return "less than a day"
            hours = int((self.left_at - self.joined_at).total_seconds() // 3600)
            return _plural(hours, "hour") if hours else "less than an hour"
        months, days = self._span
        if months < 1:
            return _plural(self.days, "day")
        if months < 12:
            parts = [_plural(months, "month"), _plural(days, "day") if days else ""]
        else:
            years, rest = divmod(months, 12)
            parts = [_plural(years, "year"), _plural(rest, "month") if rest else ""]
        return " and ".join(part for part in parts if part)


def _add_months(start: dt.datetime, months: int) -> dt.datetime:
    year, month = divmod(start.year * 12 + start.month - 1 + months, 12)
    # 31 January plus a month is the last day of February.
    last = (dt.date(year + (month == 11), (month + 1) % 12 + 1, 1)
            - dt.timedelta(days=1)).day
    return start.replace(year=year, month=month + 1, day=min(start.day, last))


def _parse_iso(value) -> dt.datetime | None:
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def slash_order(raws) -> str | None:
    """"mdy" or "dmy": what the whole member list proves about dates such as
    07/05/2024 (any part above 12 must be the day). None when undecided."""
    firsts, seconds = [0], [0]
    for raw in raws:
        match = _SLASH_RE.match((raw or "").strip())
        if match:
            firsts.append(int(match[1]))
            seconds.append(int(match[2]))
    if (max(firsts) > 12) == (max(seconds) > 12):
        return None
    return "dmy" if max(firsts) > 12 else "mdy"


def parse_member_since(
    raw: str | None, order: str | None = None
) -> tuple[dt.datetime, bool] | None:
    """(moment joined, exact) from the "Member since" cell, or None when the
    text is not a date with a year that can be read in only one way."""
    raw = " ".join((raw or "").split())
    for fmt in _DATE_FORMATS:
        for suffix, exact in ((" %H:%M", True), ("", False)):
            try:
                parsed = dt.datetime.strptime(raw, fmt + suffix)
            except ValueError:
                continue
            if not exact:
                parsed = parsed.replace(hour=12)
            return parsed.replace(tzinfo=MC_TIMEZONE), exact
    match = _SLASH_RE.match(raw)
    if not match:
        return None
    first, second, year = (int(part) for part in match.groups())
    if order is None and first != second:
        return None
    month, day = (second, first) if order == "dmy" else (first, second)
    try:
        return dt.datetime(year, month, day, 12, tzinfo=MC_TIMEZONE), False
    except ValueError:
        return None


class MembershipService:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def at_departure(
        self, *, log_id: int, mc_user_id: int | None, name: str | None,
        left_at: dt.datetime,
    ) -> Membership | None:
        """The stay that ended with alliance-log row *log_id*. Never raises:
        a missing duration must not hold up a log post or a PM."""
        try:
            return await self._resolve(log_id, mc_user_id, name, left_at)
        except Exception:  # noqa: BLE001
            log.warning("membership duration lookup failed", exc_info=True)
            return None

    async def _resolve(self, log_id, mc_user_id, name, left_at):
        if mc_user_id is None:
            mc_user_id = await self._id_by_name(name)
            if mc_user_id is None:
                return None
        joins, departures = await self._log_moments(int(mc_user_id), log_id)
        candidates = [(moment, True) for moment in joins]
        since = await self._member_since(int(mc_user_id))
        if since is not None:
            candidates.append(since)

        def day(moment: dt.datetime) -> dt.date:
            return moment.astimezone(MC_TIMEZONE).date()

        best = None
        for moment, exact in candidates:
            if exact:
                usable = moment <= left_at and not any(
                    moment <= gone < left_at for gone in departures)
            else:
                usable = day(moment) <= day(left_at) and not any(
                    day(moment) <= day(gone) and gone < left_at
                    for gone in departures)
            # On the same day the exact moment beats the bare date.
            if usable and (best is None or (day(moment), exact, moment)
                           > (day(best[0]), best[1], best[0])):
                best = (moment, exact)
        return Membership(best[0], left_at, best[1]) if best else None

    async def _id_by_name(self, name: str | None) -> int | None:
        """Names are not unique: only one that fits a single known player."""
        if not name:
            return None
        async with self._db.conn.execute(
            "SELECT mc_user_id AS id FROM members WHERE name = ? COLLATE NOCASE "
            "UNION SELECT affected_mc_id FROM alliance_logs "
            "WHERE action_key = 'added_to_alliance' "
            "AND affected_name = ? COLLATE NOCASE AND affected_mc_id IS NOT NULL",
            (name, name),
        ) as cur:
            rows = await cur.fetchall()
        return int(rows[0]["id"]) if len(rows) == 1 else None

    async def _log_moments(
        self, mc_user_id: int, skip_id: int
    ) -> tuple[list[dt.datetime], list[dt.datetime]]:
        async with self._db.conn.execute(
            "SELECT id, action_key, event_at FROM alliance_logs WHERE id != ? AND ("
            "(action_key IN ('added_to_alliance', 'kicked_from_alliance') "
            " AND affected_mc_id = ?) "
            "OR (action_key = 'left_alliance' AND executed_mc_id = ?))",
            (skip_id, mc_user_id, mc_user_id),
        ) as cur:
            rows = await cur.fetchall()
        inferred = {}
        if any(row["event_at"] is None for row in rows):
            inferred = {i: when for i, _, when in await undated_log_dates(self._db)}
        joins, departures = [], []
        for row in rows:
            moment = _parse_iso(row["event_at"] or inferred.get(row["id"]))
            if moment is not None:
                (joins if row["action_key"] == "added_to_alliance"
                 else departures).append(moment)
        return joins, departures

    async def _member_since(self, mc_user_id: int):
        async with self._db.conn.execute(
            "SELECT raw_member_since FROM members WHERE mc_user_id = ?",
            (mc_user_id,),
        ) as cur:
            row = await cur.fetchone()
        raw = row["raw_member_since"] if row else None
        if not raw:
            return None
        order = None
        if _SLASH_RE.match(raw.strip()):
            async with self._db.conn.execute(
                "SELECT raw_member_since FROM members "
                "WHERE raw_member_since IS NOT NULL"
            ) as cur:
                order = slash_order(r[0] for r in await cur.fetchall())
        return parse_member_since(raw, order)
