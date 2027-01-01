"""Dates for alliance-log rows the game showed without a year.

Only rows read long after the fact (the history walk) lack a stored date.
Their year follows from the rows around them, see ``infer_log_event_ats``.
"""

from __future__ import annotations

import asyncio
import datetime as dt

from ..db.database import Database
from ..db.repos import LogsRepo, RunsRepo, StateRepo
from ..mc.parsers.common import infer_log_event_ats
from .logs_sync import STATE_BACKFILL_DONE as LOGS_COMPLETE


def _parse(iso: str) -> dt.datetime:
    parsed = dt.datetime.fromisoformat(iso)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def _date_rows(rows: list[tuple], walked_until: str | None) -> list[str | None]:
    """Rows of the history walk are dated from their neighbours. A row
    stored after the walk ended (the bot was offline for over a week) is
    recent, not a continuation of it, so it is dated on its own."""
    history = [
        row for row in rows if walked_until is None or row[3] <= walked_until
    ]
    dates = infer_log_event_ats(
        [row[1] for row in history], first_seen=_parse(rows[0][3])
    )
    for _, raw, _, stored in rows[len(history):]:
        dates += infer_log_event_ats([raw], first_seen=_parse(stored))
    return dates


async def undated_log_dates(db: Database) -> list[tuple[int, str, str | None]]:
    """``(log id, action key, inferred UTC date or None)`` of every row
    stored without a date, in storage order."""
    rows = await LogsRepo(db).undated_rows()
    if not rows:
        return []
    walk = await RunsRepo(db).last_success("logs_backfill")
    complete = await StateRepo(db).get(LOGS_COMPLETE) == "1"
    walked_until = walk["finished_at"] if complete and walk else None
    # Off the event loop: a long history is a lot of date parsing.
    dates = await asyncio.to_thread(_date_rows, rows, walked_until)
    return [(row[0], row[2], when) for row, when in zip(rows, dates)]
