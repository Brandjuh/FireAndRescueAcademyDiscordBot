"""One calendar year in numbers (`!fra year`).

The game keeps daily and monthly income lists but no yearly one, so the
year's donations are the sum of its monthly lists. The bot has not existed
for the whole of every year, so each figure that starts later than
1 January says from when it counts. A gap is named, never shown as zero.
"""

from __future__ import annotations

import asyncio
import csv
import datetime as dt
import io
from dataclasses import dataclass, field

from ..db.database import Database
from ..db.repos import (
    AutomationRepo,
    LogsRepo,
    MembersRepo,
    MissionsRepo,
    RunsRepo,
    SanctionsRepo,
    StateRepo,
    TreasuryRepo,
)
from ..mc.parsers.common import infer_log_event_ats
from ..services.logs_sync import STATE_BACKFILL_DONE as LOGS_COMPLETE
from ..services.sanction_rules import effective_status
from ..services.treasury_sync import (
    STATE_BACKFILL_DONE as EXPENSES_COMPLETE,
    month_end,
    taken_at,
)
from .registry import ReportResult

UTC = dt.timezone.utc
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
#: A monthly list captured longer than this before the month closed may
#: miss donations (same margin as the monthly top-10 post).
FINAL_MARGIN = dt.timedelta(minutes=65)
#: Coverage starting this close to 1 January counts as the whole year.
START_MARGIN = dt.timedelta(days=2)
_MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}


@dataclass
class Donor:
    name: str
    mc_user_id: int | None
    months: dict[int, int] = field(default_factory=dict)

    @property
    def total(self) -> int:
        return sum(self.months.values())


@dataclass
class YearData:
    year: int
    running: bool
    donors: list[Donor] = field(default_factory=list)
    missing_months: list[int] = field(default_factory=list)
    partial_months: list[int] = field(default_factory=list)
    income_problem: str | None = None
    actions: dict[str, int] = field(default_factory=dict)
    logs_since: dt.datetime | None = None   # set when the log starts later
    logs_loading: bool = False
    logs_empty: bool = False
    warnings: dict[str, int] = field(default_factory=dict)
    active_members: int = 0
    credits_total: int = 0
    top_earners: list[tuple[str, int]] = field(default_factory=list)
    credits_since: dt.datetime | None = None
    credits_known: bool = False
    spent: dict = field(default_factory=dict)
    expenses_loading: bool = False
    balance_open: int | None = None
    balance_close: int | None = None
    balance_since: dt.datetime | None = None
    requests: dict[str, dict[str, int]] = field(default_factory=dict)
    mission_requests: dict[str, int] = field(default_factory=dict)

    @property
    def donated(self) -> int:
        return sum(d.total for d in self.donors)


def _parse(iso: str) -> dt.datetime:
    value = dt.datetime.fromisoformat(iso)
    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def gather_year(
    db: Database, year: int, *, now: dt.datetime | None = None
) -> YearData:
    now = now or dt.datetime.now(UTC)
    start = dt.datetime(year, 1, 1, tzinfo=UTC)
    close = dt.datetime(year + 1, 1, 1, tzinfo=UTC)
    end = min(now, close)
    start_iso = start.isoformat(timespec="seconds")
    end_iso = end.isoformat(timespec="seconds")
    data = YearData(year=year, running=now < close)

    await _donations(db, data, now)
    await _logs(db, data, start_iso, end_iso, start)

    for row in await SanctionsRepo(db).issued_between(start_iso, end_iso):
        kind = row["sanction_type"]
        if kind.startswith("Warning") and effective_status(row) not in (
            "revoked", "dismissed", "unverified"
        ):
            data.warnings[kind] = data.warnings.get(kind, 0) + 1

    members = MembersRepo(db)
    data.active_members = await members.active_count()
    first = await members.first_snapshot_at()
    if first and first < end_iso:
        data.credits_known = True
        if _parse(first) > start + START_MARGIN:
            data.credits_since = _parse(first)
        deltas = await members.credit_deltas(start_iso, end_iso)
        data.credits_total = sum(r["delta"] for r in deltas)
        data.top_earners = [(r["name"], r["delta"]) for r in deltas[:3]]

    treasury = TreasuryRepo(db)
    state = StateRepo(db)
    data.spent = await treasury.expense_summary(start_iso, end_iso, top=3)
    data.expenses_loading = await state.get(EXPENSES_COMPLETE) != "1"
    closing = await treasury.balance_at(end_iso, not_before_iso=start_iso)
    opening = await treasury.balance_at(
        start_iso, not_before_iso=(start - START_MARGIN).isoformat(timespec="seconds")
    )
    if closing is not None:
        data.balance_close = closing["total_funds"]
        if opening is None:
            opening = await treasury.first_balance_between(start_iso, end_iso)
            if opening and _parse(opening["scraped_at"]) > start + START_MARGIN:
                data.balance_since = _parse(opening["scraped_at"])
        if opening is not None:
            data.balance_open = opening["total_funds"]

    for row in await AutomationRepo(db).activity_counts(start_iso, end_iso):
        data.requests.setdefault(row["kind"], {})[row["status"]] = row["n"]
    data.mission_requests = await MissionsRepo(db).status_counts(start_iso, end_iso)
    return data


async def _donations(db: Database, data: YearData, now: dt.datetime) -> None:
    treasury = TreasuryRepo(db)
    donors: dict[object, Donor] = {}
    for month in range(1, 13):
        key = f"{data.year}-{month:02d}"
        closes = month_end(key)
        if dt.datetime(data.year, month, 1, tzinfo=UTC) > now:
            break
        rows = await treasury.latest_snapshot("monthly", key)
        if not rows:
            data.missing_months.append(month)
            continue
        if closes <= now and taken_at(rows[0]) < closes - FINAL_MARGIN:
            data.partial_months.append(month)
        for row in rows:
            ident = row["mc_user_id"] or row["username"].casefold()
            donor = donors.setdefault(
                ident, Donor(row["username"], row["mc_user_id"])
            )
            donor.name = row["username"]  # the newest name wins
            donor.months[month] = donor.months.get(month, 0) + row["amount"]
    data.donors = sorted(
        donors.values(), key=lambda d: (-d.total, d.name.casefold())
    )


def _date_rows(
    undated: list[tuple[str, str, str]], walked_until: str | None
) -> list[str | None]:
    """Rows of the history walk are dated from their neighbours. A row
    stored after the walk ended (the bot was offline for over a week) is
    recent, not a continuation of it, so it is dated on its own."""
    history = [
        row for row in undated if walked_until is None or row[2] <= walked_until
    ]
    dates = infer_log_event_ats(
        [row[0] for row in history], first_seen=_parse(undated[0][2])
    )
    for raw, _, stored in undated[len(history):]:
        dates += infer_log_event_ats([raw], first_seen=_parse(stored))
    return dates


async def _logs(
    db: Database, data: YearData, start_iso: str, end_iso: str, start: dt.datetime
) -> None:
    logs = LogsRepo(db)
    counts = dict(await logs.action_counts(start_iso, end_iso))
    oldest = await logs.oldest_event_at()
    undated = await logs.undated_rows()
    if undated:
        walk = await RunsRepo(db).last_success("logs_backfill")
        complete = await StateRepo(db).get(LOGS_COMPLETE) == "1"
        walked_until = walk["finished_at"] if complete and walk else None
        # Off the event loop: a long history is a lot of date parsing.
        dates = await asyncio.to_thread(_date_rows, undated, walked_until)
        for (_, action, _), when in zip(undated, dates):
            if when is None:
                continue
            if oldest is None or when < oldest:
                oldest = when
            if start_iso <= when < end_iso:
                counts[action] = counts.get(action, 0) + 1
    data.actions = counts
    data.logs_empty = oldest is None or oldest >= end_iso
    if not data.logs_empty and _parse(oldest) > start + START_MARGIN:
        data.logs_since = _parse(oldest)
    data.logs_loading = await StateRepo(db).get(LOGS_COMPLETE) != "1"


# -- output ----------------------------------------------------------------

def _day(when: dt.datetime) -> str:
    return f"{when.day} {MONTHS[when.month - 1]} {when.year}"


def _months(numbers: list[int]) -> str:
    return ", ".join(MONTHS[n - 1] for n in numbers)


def year_report(data: YearData) -> ReportResult:
    result = ReportResult(
        title=f"📅 {data.year} in numbers"
        + (" (so far)" if data.running else ""),
        colour=0xF0521F,
    )

    lines = []
    if data.donors:
        lines.append(
            f"**{data.donated:,}** credits by {len(data.donors):,} member(s)"
        )
        lines += [
            f"{_MEDALS.get(i, f'`#{i:>2}`')} {d.name[:40]}: {d.total:,}"
            for i, d in enumerate(data.donors[:10], 1)
        ]
    if data.missing_months:
        lines.append(f"⚠️ Not in this total: {_months(data.missing_months)}")
    if data.partial_months:
        lines.append(f"⚠️ Possibly incomplete: {_months(data.partial_months)}")
    if data.income_problem and (data.missing_months or data.partial_months):
        lines.append(f"Reason: {data.income_problem[:150]}")
    result.add("💰 Donations", "\n".join(lines) or "No data.")

    got = data.actions.get
    if data.logs_empty:
        result.add("👥 Members", "No alliance log stored for this year.")
    else:
        since = []
        if data.logs_since:
            since.append(f"⚠️ Counted from {_day(data.logs_since)}")
        if data.logs_loading:
            since.append("⚠️ Older log history is still being loaded")
        lines = [
            f"Joined: {got('added_to_alliance', 0):,}",
            f"Left: {got('left_alliance', 0):,}",
            f"Kicked: {got('kicked_from_alliance', 0):,}",
            f"Banned: {got('not_allowed_to_apply', 0):,}",
            f"Chat bans: {got('chat_ban_set', 0):,}",
            f"Applications denied: {got('application_denied', 0):,}",
        ]
        if data.running:
            lines.insert(0, f"Active now: **{data.active_members:,}**")
        result.add("👥 Members", "\n".join(lines + since))
        result.add("🎯 Game activity", "\n".join([
            f"Courses started: {got('created_course', 0):,}",
            f"Courses completed: {got('course_completed', 0):,}",
            f"Large missions started: {got('large_mission_started', 0):,}",
            f"Events started: {got('alliance_event_started', 0):,}",
            f"Buildings constructed: {got('building_constructed', 0):,}",
            f"Expansions finished: {got('expansion_finished', 0):,}",
        ] + since))

    if data.warnings:
        lines = [f"**{sum(data.warnings.values()):,}** in the sanctions register"]
        lines += [
            f"• {kind}: {n:,}"
            for kind, n in sorted(data.warnings.items(), key=lambda kv: -kv[1])
        ]
        result.add("⚠️ Warnings", "\n".join(lines))
    else:
        result.add("⚠️ Warnings", "None in the sanctions register.")

    if data.credits_known:
        lines = [f"**{data.credits_total:,}** credits"]
        lines += [
            f"{_MEDALS[i]} {name[:40]}: {amount:,}"
            for i, (name, amount) in enumerate(data.top_earners, 1)
        ]
        if data.credits_since:
            lines.append(f"⚠️ Measured from {_day(data.credits_since)}")
        result.add("📈 Credits earned", "\n".join(lines))
    else:
        result.add("📈 Credits earned", "Not measured in this year.")

    lines = []
    if data.expenses_loading:
        lines.append("⚠️ Expense history is still being loaded")
    lines.append(
        f"Spent: {data.spent['total']:,} credits "
        f"({data.spent['count']:,} expenses)"
    )
    lines += [f"• {name[:40]}: {n:,}" for name, n in data.spent["top"]]
    if data.spent["undated_count"]:
        lines.append(
            f"⚠️ Not counted: {data.spent['undated_total']:,} credits "
            "without a readable date"
        )
    if data.balance_close is not None:
        line = f"Funds: {data.balance_close:,}"
        if data.balance_open is not None:
            line += f" ({data.balance_close - data.balance_open:+,}"
            line += (
                f" since {_day(data.balance_since)})"
                if data.balance_since else " this year)"
            )
        lines.append(line)
    result.add("🏦 Treasury", "\n".join(lines))

    lines = [
        f"{kind.capitalize()}: "
        + ", ".join(f"{s} {n:,}" for s, n in sorted(statuses.items()))
        for kind, statuses in sorted(data.requests.items())
    ]
    if data.mission_requests:
        lines.append("Missions: " + ", ".join(
            f"{s} {n:,}" for s, n in sorted(data.mission_requests.items())
        ))
    if lines:
        result.add("🤖 Requests handled by the bot", "\n".join(lines))
    return result


def donations_csv(data: YearData) -> str:
    """Every donor with the amount per month. Months without any
    stored list get no column, so they never read as a zero."""
    out = io.StringIO()
    writer = csv.writer(out)
    months = sorted({m for d in data.donors for m in d.months})
    writer.writerow(["Rank", "Name", "MissionChief ID", "Total",
                     *(MONTHS[m - 1] for m in months)])
    for rank, donor in enumerate(data.donors, 1):
        # A name starting like a formula must stay text in a spreadsheet.
        name = donor.name
        if name[:1] in "=+-@\t":
            name = "'" + name
        writer.writerow([rank, name, donor.mc_user_id or "", donor.total,
                         *(donor.months.get(m, 0) for m in months)])
    return out.getvalue()
