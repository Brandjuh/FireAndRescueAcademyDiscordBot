"""Repositories: all SQL lives here, grouped per domain.

Every repository takes the shared :class:`~fra_bot.db.database.Database`.
Timestamps in and out are UTC ISO-8601 strings.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any

import aiosqlite

from ..mc.parsers.common import infer_expense_event_ats
from .database import Database, utcnow_iso

log = logging.getLogger(__name__)

#: An income batch below this fraction of the stored one has COLLAPSED
#: rather than merely wobbled — the signature of a half-rendered page.
SNAPSHOT_COLLAPSE_RATIO = 0.5
#: How long a stored income batch is trusted over a much smaller new one.
#: Past this the new reading wins: a wrong stored value must be able to
#: heal within the same game day instead of sticking for good.
SNAPSHOT_TRUST_MINUTES = 120


def _snapshot_age_minutes(taken_at: str) -> float | None:
    """Minutes since a snapshot's taken_at, or None when unparseable."""
    try:
        taken = dt.datetime.fromisoformat(str(taken_at))
    except (TypeError, ValueError):
        return None
    if taken.tzinfo is None:
        taken = taken.replace(tzinfo=dt.timezone.utc)
    delta = dt.datetime.now(dt.timezone.utc) - taken
    return max(0.0, delta.total_seconds() / 60)


class StateRepo:
    """Small key/value store for sync cursors and backfill progress."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def get(self, key: str, default: str | None = None) -> str | None:
        async with self._db.conn.execute(
            "SELECT value FROM scraper_state WHERE key = ?", (key,)
        ) as cur:
            row = await cur.fetchone()
        return row["value"] if row else default

    async def set(self, key: str, value: str) -> None:
        await self._db.execute(
            "INSERT INTO scraper_state (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    async def delete(self, key: str) -> None:
        await self._db.execute("DELETE FROM scraper_state WHERE key = ?", (key,))

    async def with_prefix(self, prefix: str) -> list[tuple[str, str]]:
        async with self._db.conn.execute(
            "SELECT key, value FROM scraper_state "
            "WHERE substr(key, 1, ?) = ? ORDER BY key",
            (len(prefix), prefix),
        ) as cur:
            return [(r["key"], r["value"]) for r in await cur.fetchall()]


class RunsRepo:
    """Audit log of scrape runs, also used to find the latest snapshot."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def start(self, scraper: str) -> int:
        return await self._db.execute_returning_id(
            "INSERT INTO scrape_runs (scraper, started_at) VALUES (?, ?)",
            (scraper, utcnow_iso()),
        )

    async def finish(
        self,
        run_id: int,
        *,
        status: str,
        pages: int = 0,
        rows_parsed: int = 0,
        rows_new: int = 0,
        message: str | None = None,
    ) -> None:
        await self._db.execute(
            "UPDATE scrape_runs SET finished_at = ?, status = ?, pages = ?, "
            "rows_parsed = ?, rows_new = ?, message = ? WHERE id = ?",
            (utcnow_iso(), status, pages, rows_parsed, rows_new, message, run_id),
        )

    async def last_success(self, scraper: str) -> aiosqlite.Row | None:
        async with self._db.conn.execute(
            "SELECT * FROM scrape_runs WHERE scraper = ? AND status = 'success' "
            "ORDER BY id DESC LIMIT 1",
            (scraper,),
        ) as cur:
            return await cur.fetchone()

    async def recent(self, limit: int = 10) -> list[aiosqlite.Row]:
        async with self._db.conn.execute(
            "SELECT * FROM scrape_runs ORDER BY id DESC LIMIT ?", (limit,)
        ) as cur:
            return list(await cur.fetchall())

    async def close_orphans(self) -> int:
        """Mark runs still 'running' as failed — they were interrupted by
        a crash, restart, or an unhandled circuit-breaker pause. Call once
        at startup so stale rows don't linger in `!fra status`."""
        cur = await self._db.execute(
            "UPDATE scrape_runs SET status = 'failed', finished_at = ?, "
            "message = COALESCE(message, 'interrupted') "
            "WHERE status = 'running'",
            (utcnow_iso(),),
        )
        return cur


class MembersRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def active_members(self) -> dict[int, aiosqlite.Row]:
        async with self._db.conn.execute(
            "SELECT * FROM members WHERE is_active = 1"
        ) as cur:
            return {row["mc_user_id"]: row for row in await cur.fetchall()}

    async def get(self, mc_user_id: int) -> aiosqlite.Row | None:
        async with self._db.conn.execute(
            "SELECT * FROM members WHERE mc_user_id = ?", (mc_user_id,)
        ) as cur:
            return await cur.fetchone()

    async def former_members(self) -> dict[int, aiosqlite.Row]:
        """Everyone the roster has seen leave. Positive proof that a name
        belonged to a real member who is gone — an absence from
        :meth:`active_members` alone could just as well be a stranger."""
        async with self._db.conn.execute(
            "SELECT * FROM members WHERE is_active = 0"
        ) as cur:
            return {row["mc_user_id"]: row for row in await cur.fetchall()}

    async def active_count(self) -> int:
        async with self._db.conn.execute(
            "SELECT COUNT(*) AS n FROM members WHERE is_active = 1"
        ) as cur:
            row = await cur.fetchone()
        return row["n"]

    async def low_contributor_count(self, minimum: float) -> int:
        """Active members whose donation sits below ``minimum`` percent.
        An empty rate column IS 0% (never-set donation), same rule as the
        request gates."""
        async with self._db.conn.execute(
            "SELECT COUNT(*) AS n FROM members WHERE is_active = 1 "
            "AND COALESCE(contribution_rate, 0) < ?",
            (minimum,),
        ) as cur:
            row = await cur.fetchone()
        return row["n"]

    async def apply_roster(
        self, run_id: int, roster: list[dict[str, Any]], *, detect_changes: bool
    ) -> list[dict[str, Any]]:
        """Apply a full roster scrape in ONE transaction.

        Returns the member events generated (also written to member_events).
        ``detect_changes`` is False on the very first sync so 47 pages of
        members don't get announced as "joined".
        """
        now = utcnow_iso()
        events: list[dict[str, Any]] = []
        previous = await self.active_members()
        seen_ids: set[int] = set()

        async with self._db.transaction() as conn:
            for entry in roster:
                mc_id = entry["mc_user_id"]
                seen_ids.add(mc_id)
                old = previous.get(mc_id)
                if old is None and detect_changes:
                    events.append(
                        {
                            "mc_user_id": mc_id,
                            "name": entry["name"],
                            "event_type": "joined",
                            "old_value": None,
                            "new_value": entry.get("role"),
                        }
                    )
                elif old is not None and detect_changes:
                    if entry["name"] != old["name"]:
                        events.append(
                            {
                                "mc_user_id": mc_id,
                                "name": entry["name"],
                                "event_type": "name_changed",
                                "old_value": old["name"],
                                "new_value": entry["name"],
                            }
                        )
                    if (entry.get("role") or "") != (old["role"] or ""):
                        events.append(
                            {
                                "mc_user_id": mc_id,
                                "name": entry["name"],
                                "event_type": "role_changed",
                                "old_value": old["role"],
                                "new_value": entry.get("role"),
                            }
                        )
                    old_rate = old["contribution_rate"]
                    new_rate = entry.get("contribution_rate")
                    if (
                        old_rate is not None
                        and new_rate is not None
                        and abs(old_rate - new_rate) >= 0.01
                    ):
                        events.append(
                            {
                                "mc_user_id": mc_id,
                                "name": entry["name"],
                                "event_type": "contribution_changed",
                                "old_value": f"{old_rate:g}%",
                                "new_value": f"{new_rate:g}%",
                            }
                        )

                await conn.execute(
                    """
                    INSERT INTO members (mc_user_id, name, role, earned_credits,
                        contribution_rate, raw_member_since, is_active,
                        first_seen_at, last_seen_at, left_at)
                    VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, NULL)
                    ON CONFLICT(mc_user_id) DO UPDATE SET
                        name = excluded.name,
                        role = excluded.role,
                        earned_credits = excluded.earned_credits,
                        contribution_rate = excluded.contribution_rate,
                        raw_member_since = COALESCE(excluded.raw_member_since,
                                                    members.raw_member_since),
                        is_active = 1,
                        last_seen_at = excluded.last_seen_at,
                        left_at = NULL
                    """,
                    (
                        mc_id,
                        entry["name"],
                        entry.get("role"),
                        entry.get("earned_credits"),
                        entry.get("contribution_rate"),
                        entry.get("raw_member_since"),
                        now,
                        now,
                    ),
                )
                await conn.execute(
                    """
                    INSERT OR REPLACE INTO member_snapshots
                        (run_id, mc_user_id, name, role, earned_credits,
                         contribution_rate, taken_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        mc_id,
                        entry["name"],
                        entry.get("role"),
                        entry.get("earned_credits"),
                        entry.get("contribution_rate"),
                        now,
                    ),
                )

            if detect_changes:
                for mc_id, old in previous.items():
                    if mc_id in seen_ids:
                        continue
                    await conn.execute(
                        "UPDATE members SET is_active = 0, left_at = ? WHERE mc_user_id = ?",
                        (now, mc_id),
                    )
                    events.append(
                        {
                            "mc_user_id": mc_id,
                            "name": old["name"],
                            "event_type": "left",
                            "old_value": old["role"],
                            "new_value": None,
                        }
                    )

            for event in events:
                await conn.execute(
                    """
                    INSERT INTO member_events
                        (mc_user_id, name, event_type, old_value, new_value, occurred_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event["mc_user_id"],
                        event["name"],
                        event["event_type"],
                        event["old_value"],
                        event["new_value"],
                        now,
                    ),
                )
        return events

    async def contribution_changes_after(self, event_id: int) -> list[aiosqlite.Row]:
        """Donation-rate changes seen by the roster sync, oldest first."""
        async with self._db.conn.execute(
            "SELECT * FROM member_events WHERE id > ? "
            "AND event_type = 'contribution_changed' ORDER BY id ASC",
            (event_id,),
        ) as cur:
            return list(await cur.fetchall())

    async def pending_events(self, limit: int = 25) -> list[aiosqlite.Row]:
        async with self._db.conn.execute(
            "SELECT * FROM member_events WHERE posted_at IS NULL ORDER BY id ASC LIMIT ?",
            (limit,),
        ) as cur:
            return list(await cur.fetchall())

    async def mark_event_posted(self, event_id: int) -> None:
        await self._db.execute(
            "UPDATE member_events SET posted_at = ? WHERE id = ?",
            (utcnow_iso(), event_id),
        )

    async def pending_welcomes(self, limit: int = 10) -> list[aiosqlite.Row]:
        """Joined events not yet welcomed in the game chat, whose member is
        still active (someone who joined and left again is skipped). Oldest
        first. Separate from posted_at — the Discord feed and the game-chat
        welcome are independent."""
        async with self._db.conn.execute(
            """
            SELECT e.* FROM member_events e
            JOIN members m ON m.mc_user_id = e.mc_user_id
            WHERE e.event_type = 'joined'
              AND e.welcomed_at IS NULL
              AND m.is_active = 1
            ORDER BY e.id ASC LIMIT ?
            """,
            (limit,),
        ) as cur:
            return list(await cur.fetchall())

    async def mark_welcomed(self, event_id: int) -> None:
        await self._db.execute(
            "UPDATE member_events SET welcomed_at = ? WHERE id = ?",
            (utcnow_iso(), event_id),
        )

    async def event_counts(
        self, start_iso: str | None, end_iso: str
    ) -> dict[str, int]:
        """Member events by type within a period (occurred_at)."""
        # Half-open end: a row exactly on a period boundary belongs to the
        # NEXT period only (yesterday.end == today.start — inclusive both
        # ways double-counted it).
        query = "SELECT event_type, COUNT(*) AS n FROM member_events WHERE occurred_at < ?"
        params: list[Any] = [end_iso]
        if start_iso:
            query += " AND occurred_at >= ?"
            params.append(start_iso)
        query += " GROUP BY event_type"
        async with self._db.conn.execute(query, params) as cur:
            return {row["event_type"]: row["n"] for row in await cur.fetchall()}

    async def first_snapshot_at(self) -> str | None:
        async with self._db.conn.execute(
            "SELECT MIN(taken_at) AS t FROM member_snapshots"
        ) as cur:
            return (await cur.fetchone())["t"]

    async def credit_deltas(self, since_iso: str, until_iso: str) -> list[dict]:
        """Earned-credit gains per member between two instants.

        The gain is ``value_at(end) - value_at(start)`` where ``value_at``
        is the newest snapshot at or before that instant. Baselining on the
        first snapshot INSIDE the window (the old MAX-MIN) silently dropped
        everything earned between the window start and the first sweep
        after it — a whole hour of every game day — and needed two
        in-window snapshots before "today" showed anything at all. A
        member without any pre-window snapshot (fresh joiner) baselines on
        their first snapshot inside the window, like before."""

        async def _latest_at(cutoff: str) -> dict[int, tuple[int, str]]:
            async with self._db.conn.execute(
                """
                SELECT mc_user_id, earned_credits, name, MAX(taken_at)
                FROM member_snapshots
                WHERE taken_at <= ? AND earned_credits IS NOT NULL
                GROUP BY mc_user_id
                """,
                (cutoff,),
            ) as cur:
                return {
                    row["mc_user_id"]: (row["earned_credits"], row["name"])
                    for row in await cur.fetchall()
                }

        at_end = await _latest_at(until_iso)
        at_start = await _latest_at(since_iso)
        # Fresh members: first snapshot inside the window as the baseline.
        async with self._db.conn.execute(
            """
            SELECT mc_user_id, earned_credits, MIN(taken_at)
            FROM member_snapshots
            WHERE taken_at > ? AND taken_at <= ?
              AND earned_credits IS NOT NULL
            GROUP BY mc_user_id
            """,
            (since_iso, until_iso),
        ) as cur:
            first_inside = {
                row["mc_user_id"]: row["earned_credits"]
                for row in await cur.fetchall()
            }
        out = []
        for mc_user_id, (end_value, name) in at_end.items():
            start_row = at_start.get(mc_user_id)
            baseline = (
                start_row[0] if start_row is not None
                else first_inside.get(mc_user_id)
            )
            if baseline is None:
                continue
            delta = end_value - baseline
            if delta > 0:
                out.append(
                    {"mc_user_id": mc_user_id, "name": name, "delta": delta}
                )
        out.sort(key=lambda r: r["delta"], reverse=True)
        return out


class MemberPrefsRepo:
    """Per-member notification preferences (``member_prefs``). No row means
    the defaults: in-game PMs on."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def ingame_pms_enabled(self, mc_user_id: int | None) -> bool:
        if mc_user_id is None:
            return True
        async with self._db.conn.execute(
            "SELECT ingame_pms FROM member_prefs WHERE mc_user_id = ?",
            (int(mc_user_id),),
        ) as cur:
            row = await cur.fetchone()
        return row is None or bool(row["ingame_pms"])

    async def ingame_pms_enabled_for_name(self, name: str | None) -> bool:
        """The preference behind a MissionChief username (board requests
        carry only the name). Unknown names keep the default; when a name
        matches several roster rows, one opt-out is enough."""
        if not name:
            return True
        async with self._db.conn.execute(
            "SELECT MIN(p.ingame_pms) AS pms FROM members m "
            "JOIN member_prefs p ON p.mc_user_id = m.mc_user_id "
            "WHERE m.name = ? COLLATE NOCASE",
            (name,),
        ) as cur:
            row = await cur.fetchone()
        return row is None or row["pms"] is None or bool(row["pms"])

    async def set_ingame_pms(self, mc_user_id: int, enabled: bool) -> None:
        await self._set(mc_user_id, "ingame_pms", enabled)

    async def rank_announce_enabled(self, mc_user_id: int | None) -> bool:
        if mc_user_id is None:
            return True
        async with self._db.conn.execute(
            "SELECT rank_announce FROM member_prefs WHERE mc_user_id = ?",
            (int(mc_user_id),),
        ) as cur:
            row = await cur.fetchone()
        return row is None or bool(row["rank_announce"])

    async def set_rank_announce(self, mc_user_id: int, enabled: bool) -> None:
        await self._set(mc_user_id, "rank_announce", enabled)

    async def _set(self, mc_user_id: int, column: str, enabled: bool) -> None:
        if column not in ("ingame_pms", "rank_announce"):
            raise ValueError(f"unknown preference column {column!r}")
        await self._db.execute(
            f"INSERT INTO member_prefs (mc_user_id, {column}, updated_at) "
            "VALUES (?, ?, ?) ON CONFLICT(mc_user_id) DO UPDATE SET "
            f"{column} = excluded.{column}, updated_at = excluded.updated_at",
            (int(mc_user_id), 1 if enabled else 0, utcnow_iso()),
        )


class ApplicationsRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def upsert_seen(self, applications: list[dict[str, Any]]) -> list[int]:
        """Record currently-listed applications; returns ids of NEW ones.

        Applications that vanished from the page are marked resolved.
        """
        now = utcnow_iso()
        new_ids: list[int] = []
        async with self._db.transaction() as conn:
            listed_ids = [app["application_id"] for app in applications]
            for app in applications:
                cur = await conn.execute(
                    "SELECT application_id FROM applications WHERE application_id = ?",
                    (app["application_id"],),
                )
                exists = await cur.fetchone() is not None
                if exists:
                    await conn.execute(
                        "UPDATE applications SET last_seen_at = ?, resolved_at = NULL "
                        "WHERE application_id = ?",
                        (now, app["application_id"]),
                    )
                else:
                    await conn.execute(
                        """
                        INSERT INTO applications
                            (application_id, applicant_name, mc_user_id,
                             first_seen_at, last_seen_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            app["application_id"],
                            app["applicant_name"],
                            app.get("mc_user_id"),
                            now,
                            now,
                        ),
                    )
                    new_ids.append(app["application_id"])

            if listed_ids:
                placeholders = ",".join("?" for _ in listed_ids)
                await conn.execute(
                    f"UPDATE applications SET resolved_at = ? "
                    f"WHERE resolved_at IS NULL AND application_id NOT IN ({placeholders})",
                    (now, *listed_ids),
                )
            else:
                await conn.execute(
                    "UPDATE applications SET resolved_at = ? WHERE resolved_at IS NULL",
                    (now,),
                )
        return new_ids

    async def pending_announcements(self) -> list[aiosqlite.Row]:
        async with self._db.conn.execute(
            "SELECT * FROM applications WHERE posted_at IS NULL ORDER BY first_seen_at ASC"
        ) as cur:
            return list(await cur.fetchall())

    async def get(self, application_id: int) -> aiosqlite.Row | None:
        async with self._db.conn.execute(
            "SELECT * FROM applications WHERE application_id = ?",
            (application_id,),
        ) as cur:
            return await cur.fetchone()

    async def mark_posted(self, application_id: int) -> None:
        await self._db.execute(
            "UPDATE applications SET posted_at = ? WHERE application_id = ?",
            (utcnow_iso(), application_id),
        )

    async def mark_resolved(self, application_id: int) -> None:
        """Close an application we just accepted/denied ourselves, so
        ``open_count`` is honest immediately (the next sync would catch it
        anyway once the row vanishes from the page)."""
        await self._db.execute(
            "UPDATE applications SET resolved_at = ? "
            "WHERE application_id = ? AND resolved_at IS NULL",
            (utcnow_iso(), application_id),
        )

    async def open_count(self) -> int:
        async with self._db.conn.execute(
            "SELECT COUNT(*) AS n FROM applications WHERE resolved_at IS NULL"
        ) as cur:
            row = await cur.fetchone()
        return row["n"]


class LogsRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def insert_batch(
        self, rows: list[dict[str, Any]], *, mark_posted: bool = False
    ) -> int:
        """Insert parsed log rows; duplicates are skipped.

        ``rows`` must be in CHRONOLOGICAL order (oldest first) so that
        ascending id matches event order. Identical rows within a batch
        are disambiguated by occurrence_index; across batches the
        UNIQUE(signature, occurrence_index) constraint deduplicates
        re-scraped rows while keeping genuinely repeated events.

        ``mark_posted`` stamps the rows as already announced — used by the
        history backfill so old entries never flood the Discord feed.
        """
        now = utcnow_iso()
        posted_at = now if mark_posted else None
        inserted = 0
        conn = self._db.conn

        # Existing occurrence counts for signatures in this batch.
        signatures = list({row["signature"] for row in rows})
        counts: dict[str, int] = {}
        for chunk_start in range(0, len(signatures), 500):
            chunk = signatures[chunk_start : chunk_start + 500]
            placeholders = ",".join("?" for _ in chunk)
            async with conn.execute(
                f"SELECT signature, MAX(occurrence_index) AS n FROM alliance_logs "
                f"WHERE signature IN ({placeholders}) GROUP BY signature",
                chunk,
            ) as cur:
                for row in await cur.fetchall():
                    counts[row["signature"]] = row["n"]

        batch_seen: dict[str, int] = {}
        async with self._db.transaction() as conn:
            for row in rows:
                sig = row["signature"]
                batch_seen[sig] = batch_seen.get(sig, 0) + 1
                occurrence = batch_seen[sig]
                if occurrence <= counts.get(sig, 0):
                    continue  # already stored from a previous scrape
                cur = await conn.execute(
                    """
                    INSERT OR IGNORE INTO alliance_logs
                        (signature, occurrence_index, raw_timestamp, event_at,
                         action_key, description, executed_name, executed_mc_id,
                         affected_name, affected_type, affected_mc_id,
                         contribution_amount, scraped_at, posted_at, routed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sig,
                        occurrence,
                        row["raw_timestamp"],
                        row.get("event_at"),
                        row["action_key"],
                        row["description"],
                        row.get("executed_name"),
                        row.get("executed_mc_id"),
                        row.get("affected_name"),
                        row.get("affected_type"),
                        row.get("affected_mc_id"),
                        row.get("contribution_amount"),
                        now,
                        posted_at,
                        # History backfill suppresses BOTH feeds — a mark_posted
                        # row must also be marked routed, else configuring a
                        # route would replay thousands of old logs into it.
                        posted_at,
                    ),
                )
                inserted += cur.rowcount if cur.rowcount > 0 else 0
        return inserted

    async def known_signatures(self, signatures: list[str]) -> set[str]:
        result: set[str] = set()
        for chunk_start in range(0, len(signatures), 500):
            chunk = signatures[chunk_start : chunk_start + 500]
            placeholders = ",".join("?" for _ in chunk)
            async with self._db.conn.execute(
                f"SELECT DISTINCT signature FROM alliance_logs "
                f"WHERE signature IN ({placeholders})",
                chunk,
            ) as cur:
                result.update(row["signature"] for row in await cur.fetchall())
        return result

    async def pending_posts(self, limit: int = 30) -> list[aiosqlite.Row]:
        async with self._db.conn.execute(
            """
            SELECT * FROM alliance_logs WHERE posted_at IS NULL
            ORDER BY COALESCE(event_at, scraped_at) ASC, id ASC LIMIT ?
            """,
            (limit,),
        ) as cur:
            return list(await cur.fetchall())

    async def mark_posted(self, log_id: int) -> None:
        await self._db.execute(
            "UPDATE alliance_logs SET posted_at = ? WHERE id = ?",
            (utcnow_iso(), log_id),
        )

    async def mark_all_posted(self) -> int:
        """Used on first sync so history isn't spammed into Discord. Stamps
        BOTH feeds: an unposted row is also marked routed, else a route
        configured later would replay all of first-sync history into it."""
        now = utcnow_iso()
        return await self._db.execute(
            "UPDATE alliance_logs SET posted_at = ?, "
            "routed_at = COALESCE(routed_at, ?) WHERE posted_at IS NULL",
            (now, now),
        )

    async def pending_routes(self, limit: int = 30) -> list[aiosqlite.Row]:
        """Rows to mirror to routed channels: already announced to the main
        feed (posted_at set) but not yet routed. Gating on posted_at keeps a
        route copy from ever preceding the canonical post."""
        async with self._db.conn.execute(
            """
            SELECT * FROM alliance_logs
            WHERE routed_at IS NULL AND posted_at IS NOT NULL
            ORDER BY COALESCE(event_at, scraped_at) ASC, id ASC LIMIT ?
            """,
            (limit,),
        ) as cur:
            return list(await cur.fetchall())

    async def mark_routed(self, log_id: int) -> None:
        await self._db.execute(
            "UPDATE alliance_logs SET routed_at = ? WHERE id = ?",
            (utcnow_iso(), log_id),
        )

    async def count(self) -> int:
        async with self._db.conn.execute(
            "SELECT COUNT(*) AS n FROM alliance_logs"
        ) as cur:
            row = await cur.fetchone()
        return row["n"]

    async def applications_received(self) -> dict[str, int]:
        """Application outcomes recorded in the alliance log: accepted
        (``added_to_alliance``) and denied (``application_denied``).

        This is the reliable "how many applications came in" figure — the
        applications *table* only sees requests still open during a poll,
        and most are handled between polls. Coverage reaches as far back as
        the stored log history goes.
        """
        async with self._db.conn.execute(
            "SELECT action_key, COUNT(*) AS n FROM alliance_logs "
            "WHERE action_key IN ('added_to_alliance', 'application_denied') "
            "GROUP BY action_key"
        ) as cur:
            return {row["action_key"]: row["n"] for row in await cur.fetchall()}

    async def action_counts(
        self, start_iso: str | None, end_iso: str
    ) -> dict[str, int]:
        """Log rows by action_key within a period.

        Bounded periods filter on ``event_at`` ONLY (half-open end): rows
        whose game timestamp couldn't be parsed (history older than the
        8-day inference window) have event_at NULL, and the old
        COALESCE-to-scraped_at fallback counted the entire log-history
        backfill as activity on the day it was scraped. Unbounded queries
        (start=None) keep the COALESCE so all-time totals see every row."""
        if start_iso:
            query = (
                "SELECT action_key, COUNT(*) AS n FROM alliance_logs "
                "WHERE event_at >= ? AND event_at < ?"
            )
            params: list[Any] = [start_iso, end_iso]
        else:
            query = (
                "SELECT action_key, COUNT(*) AS n FROM alliance_logs "
                "WHERE COALESCE(event_at, scraped_at) < ?"
            )
            params = [end_iso]
        query += " GROUP BY action_key ORDER BY n DESC"
        async with self._db.conn.execute(query, params) as cur:
            return {row["action_key"]: row["n"] for row in await cur.fetchall()}

    async def undated_rows(self) -> list[tuple[int, str, str, str]]:
        """(id, raw_timestamp, action_key, scraped_at) of rows without a
        date, in storage order: history whose year was not shown."""
        async with self._db.conn.execute(
            "SELECT id, raw_timestamp, action_key, scraped_at FROM alliance_logs "
            "WHERE event_at IS NULL ORDER BY id ASC"
        ) as cur:
            return [tuple(row) for row in await cur.fetchall()]

    async def oldest_event_at(self) -> str | None:
        async with self._db.conn.execute(
            "SELECT MIN(event_at) AS t FROM alliance_logs"
        ) as cur:
            return (await cur.fetchone())["t"]

    async def executor_counts(
        self, start_iso: str | None, end_iso: str, actions: tuple[str, ...],
        *, limit: int = 5,
    ) -> list[tuple[str, int]]:
        """Who performed the given log actions in the period, busiest
        first — the overview's 'most active admin' line."""
        placeholders = ", ".join("?" for _ in actions)
        query = (
            f"SELECT executed_name, COUNT(*) AS n FROM alliance_logs "
            f"WHERE action_key IN ({placeholders}) "
            f"AND executed_name IS NOT NULL"
        )
        params: list[Any] = list(actions)
        if start_iso:
            query += " AND event_at >= ? AND event_at < ?"
            params += [start_iso, end_iso]
        else:
            query += " AND COALESCE(event_at, scraped_at) < ?"
            params.append(end_iso)
        query += " GROUP BY executed_name ORDER BY n DESC LIMIT ?"
        params.append(limit)
        async with self._db.conn.execute(query, params) as cur:
            return [(row["executed_name"], row["n"]) for row in await cur.fetchall()]


class TreasuryRepo:
    def __init__(self, db: Database) -> None:
        self._db = db
        #: Details of the most recent refused income batch, so the caller
        #: can report the actual numbers instead of just "smaller than
        #: stored" — which said nothing anyone could act on.
        self.last_snapshot_refusal: dict[str, Any] | None = None

    # -- balance -------------------------------------------------------

    async def record_balance(self, total_funds: int) -> None:
        await self._db.execute(
            "INSERT INTO treasury_balance (total_funds, scraped_at) VALUES (?, ?)",
            (total_funds, utcnow_iso()),
        )

    async def latest_balance(self) -> aiosqlite.Row | None:
        async with self._db.conn.execute(
            "SELECT * FROM treasury_balance ORDER BY id DESC LIMIT 1"
        ) as cur:
            return await cur.fetchone()

    async def balance_at(
        self, cutoff_iso: str, *, not_before_iso: str | None = None
    ) -> aiosqlite.Row | None:
        """The newest balance recorded at or before ``cutoff_iso`` — the
        overview reports' 'balance at period start' and forecast anchor.

        ``not_before_iso`` rejects a reading older than that, so a gap in
        the ledger reads as "unknown" instead of a weeks-old balance."""
        async with self._db.conn.execute(
            "SELECT * FROM treasury_balance WHERE scraped_at <= ? "
            "AND scraped_at >= ? ORDER BY scraped_at DESC LIMIT 1",
            (cutoff_iso, not_before_iso or ""),
        ) as cur:
            return await cur.fetchone()

    async def first_balance_between(
        self, start_iso: str, end_iso: str
    ) -> aiosqlite.Row | None:
        async with self._db.conn.execute(
            "SELECT * FROM treasury_balance WHERE scraped_at >= ? "
            "AND scraped_at < ? ORDER BY scraped_at ASC LIMIT 1",
            (start_iso, end_iso),
        ) as cur:
            return await cur.fetchone()

    # -- income snapshots ----------------------------------------------

    async def snapshot_total(self, period: str, period_key: str) -> int | None:
        """Credits in the newest stored batch for this key, or None when
        no batch exists yet."""
        rows = await self.latest_snapshot(period, period_key)
        if not rows:
            return None
        return sum(row["amount"] for row in rows)

    async def store_income_snapshot(
        self, period: str, period_key: str, entries: list[dict[str, Any]]
    ) -> bool:
        """Store a snapshot batch; readers use the newest batch per key.

        taken_at carries microsecond precision so two batches can never
        merge, even when stored within the same second.

        A batch that COLLAPSES against the one already stored for this key
        is refused (returns False): a partially rendered page, a truncated
        table, or a table parsed just after the reset while we still held
        the old key. Accepting one rewrote a finished day's standings
        downward, and because ``latest_snapshot`` reads MAX(taken_at) the
        good batch stayed in the table but became unreachable.

        Two deliberate limits on that guard, because it is a guess about a
        page this code cannot see:

        * only a COLLAPSE counts (below
          :data:`SNAPSHOT_COLLAPSE_RATIO` of the stored total). An
          ordinary wobble is accepted — if the game's daily list turns out
          to be a rolling window rather than a cumulative one, a strict
          "must never shrink" rule would reject the truth all day;
        * the guard EXPIRES after :data:`SNAPSHOT_TRUST_MINUTES`. A wrong
          stored value must not become permanent: if the game keeps
          reporting a smaller number, the game is right and we are wrong,
          so the period self-corrects instead of staying poisoned.
        """
        incoming = sum(int(e["amount"]) for e in entries)
        previous = await self.latest_snapshot(period, period_key)
        stored = sum(row["amount"] for row in previous) if previous else None
        if stored is not None and stored > 0 and incoming < stored * SNAPSHOT_COLLAPSE_RATIO:
            age_minutes = _snapshot_age_minutes(previous[0]["taken_at"])
            if age_minutes is not None and age_minutes <= SNAPSHOT_TRUST_MINUTES:
                log.warning(
                    "treasury: refusing %s snapshot for %s — %d credits in "
                    "%d row(s) collapses against the %d in %d row(s) stored "
                    "%d min ago (partial page?)",
                    period, period_key, incoming, len(entries), stored,
                    len(previous), int(age_minutes),
                )
                self.last_snapshot_refusal = {
                    "period": period, "period_key": period_key,
                    "incoming": incoming, "incoming_rows": len(entries),
                    "stored": stored, "stored_rows": len(previous),
                    "stored_age_minutes": int(age_minutes),
                }
                return False
            log.warning(
                "treasury: accepting a much smaller %s snapshot for %s "
                "(%d vs %d stored %s min ago) — the stored value is stale, "
                "so the game is the better witness",
                period, period_key, incoming, stored,
                "?" if age_minutes is None else int(age_minutes),
            )
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        async with self._db.transaction() as conn:
            for rank, entry in enumerate(entries, start=1):
                await conn.execute(
                    """
                    INSERT INTO income_snapshots
                        (period, period_key, taken_at, rank, username, mc_user_id, amount)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        period,
                        period_key,
                        now,
                        rank,
                        entry["username"],
                        entry.get("mc_user_id"),
                        entry["amount"],
                    ),
                )
        return True

    async def latest_snapshot(
        self, period: str, period_key: str
    ) -> list[aiosqlite.Row]:
        """Rows of the most recent snapshot taken for this period_key."""
        async with self._db.conn.execute(
            "SELECT MAX(taken_at) AS t FROM income_snapshots "
            "WHERE period = ? AND period_key = ?",
            (period, period_key),
        ) as cur:
            row = await cur.fetchone()
        if not row or row["t"] is None:
            return []
        async with self._db.conn.execute(
            "SELECT * FROM income_snapshots "
            "WHERE period = ? AND period_key = ? AND taken_at = ? ORDER BY rank ASC",
            (period, period_key, row["t"]),
        ) as cur:
            return list(await cur.fetchall())

    # -- expenses --------------------------------------------------------

    async def insert_expenses_chronological(self, rows: list[dict[str, Any]]) -> int:
        """Append expense rows; caller guarantees chronological order."""
        if not rows:
            return 0
        now = utcnow_iso()
        async with self._db.transaction() as conn:
            await conn.executemany(
                """
                INSERT INTO expenses
                    (signature, raw_date, event_at, username, amount, description, scraped_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        row["signature"],
                        row["raw_date"],
                        row.get("event_at"),
                        row["username"],
                        row["amount"],
                        row.get("description"),
                        now,
                    )
                    for row in rows
                ],
            )
        return len(rows)

    async def newest_signatures(self, limit: int = 60) -> list[str]:
        """Signatures of the newest stored expenses, in CHRONOLOGICAL order."""
        async with self._db.conn.execute(
            "SELECT signature FROM expenses ORDER BY id DESC LIMIT ?", (limit,)
        ) as cur:
            rows = await cur.fetchall()
        return [row["signature"] for row in reversed(rows)]

    async def expense_count(self) -> int:
        async with self._db.conn.execute("SELECT COUNT(*) AS n FROM expenses") as cur:
            row = await cur.fetchone()
        return row["n"]

    async def expense_summary(
        self, start_iso: str | None, end_iso: str, *, top: int = 5
    ) -> dict[str, Any]:
        """Total spend, row count and top spenders within a period.

        Bounded periods filter strictly on ``event_at`` (half-open end);
        the all-time query (start=None) COALESCEs to ``scraped_at`` so
        rows whose ledger date could not be inferred still count — the
        all-time total must match the stored ledger.

        ``undated_count`` / ``undated_total`` cover the rows a bounded
        period leaves out for lack of a date, attributed by when they were
        scraped, so reports can say the total is incomplete."""
        if start_iso:
            where = "event_at >= ? AND event_at < ?"
            params: list[Any] = [start_iso, end_iso]
        else:
            where = "COALESCE(event_at, scraped_at) < ?"
            params = [end_iso]
        async with self._db.conn.execute(
            f"SELECT COUNT(*) AS n, COALESCE(SUM(amount), 0) AS total "
            f"FROM expenses WHERE {where}",
            params,
        ) as cur:
            row = await cur.fetchone()
        async with self._db.conn.execute(
            f"SELECT username, SUM(amount) AS spent FROM expenses WHERE {where} "
            f"GROUP BY username ORDER BY spent DESC LIMIT ?",
            (*params, top),
        ) as cur:
            spenders = [(r["username"], r["spent"]) for r in await cur.fetchall()]
        undated_count = undated_total = 0
        if start_iso:
            async with self._db.conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(amount), 0) AS total "
                "FROM expenses WHERE event_at IS NULL "
                "AND scraped_at >= ? AND scraped_at < ?",
                (start_iso, end_iso),
            ) as cur:
                undated = await cur.fetchone()
            undated_count, undated_total = undated["n"], undated["total"]
        return {
            "count": row["n"], "total": row["total"], "top": spenders,
            "undated_count": undated_count, "undated_total": undated_total,
        }

    # -- expenses backfill staging ---------------------------------------
    # Rows are appended in DISPLAY order (newest first) while walking
    # pages 1..last; finalize() copies them into expenses reversed.

    async def staging_append(self, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        async with self._db.transaction() as conn:
            await conn.executemany(
                """
                INSERT INTO expenses_backfill_staging
                    (signature, raw_date, event_at, username, amount, description)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        row["signature"],
                        row["raw_date"],
                        row.get("event_at"),
                        row["username"],
                        row["amount"],
                        row.get("description"),
                    )
                    for row in rows
                ],
            )
        return len(rows)

    async def staging_tail_signatures(self, limit: int = 60) -> list[str]:
        """Signatures of the most recently appended staging rows, in
        insertion order (matching display order of the walked pages)."""
        async with self._db.conn.execute(
            "SELECT signature FROM expenses_backfill_staging ORDER BY id DESC LIMIT ?",
            (limit,),
        ) as cur:
            rows = await cur.fetchall()
        return [row["signature"] for row in reversed(rows)]

    async def staging_count(self) -> int:
        async with self._db.conn.execute(
            "SELECT COUNT(*) AS n FROM expenses_backfill_staging"
        ) as cur:
            row = await cur.fetchone()
        return row["n"]

    async def staging_finalize(
        self, done_key: str, next_page_key: str, *, current_year: int
    ) -> int:
        """Copy staging into expenses (chronological), clear staging, and
        flip the backfill-done state — all in ONE transaction, so the
        ledger and the 'done' flag can never disagree after a crash.

        The ledger's dates are yearless, so as we finalize we infer each
        row's year from its position in the newest→oldest sequence
        (``infer_expense_event_ats``) — making historical expenses datable
        and therefore reportable by period.
        """
        now = utcnow_iso()
        async with self._db.transaction() as conn:
            # id ASC = insertion order = display order (newest first).
            async with conn.execute(
                "SELECT signature, raw_date, username, amount, description "
                "FROM expenses_backfill_staging ORDER BY id ASC"
            ) as cur:
                staged = list(await cur.fetchall())

            event_ats = infer_expense_event_ats(
                [row["raw_date"] for row in staged], current_year=current_year
            )
            # Insert oldest-first so ascending expense ids match event order.
            ordered = list(zip(staged, event_ats))
            ordered.reverse()
            await conn.executemany(
                """
                INSERT INTO expenses
                    (signature, raw_date, event_at, username, amount, description, scraped_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        row["signature"], row["raw_date"], event_at,
                        row["username"], row["amount"], row["description"], now,
                    )
                    for row, event_at in ordered
                ],
            )
            copied = len(ordered)
            await conn.execute("DELETE FROM expenses_backfill_staging")
            await conn.execute(
                "INSERT INTO scraper_state (key, value) VALUES (?, '1') "
                "ON CONFLICT(key) DO UPDATE SET value = '1'",
                (done_key,),
            )
            await conn.execute("DELETE FROM scraper_state WHERE key = ?", (next_page_key,))
        return copied


class BoardRepo:
    """Seen board posts per thread; the source of poll dedup state."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def last_seen_post_id(self, thread_id: int) -> int | None:
        async with self._db.conn.execute(
            "SELECT MAX(post_id) AS m FROM board_posts WHERE thread_id = ?",
            (thread_id,),
        ) as cur:
            row = await cur.fetchone()
        return row["m"]

    async def first_seen_at(self, thread_id: int, post_id: int) -> str | None:
        """When the poll first recorded this post (ISO), or None."""
        async with self._db.conn.execute(
            "SELECT first_seen_at FROM board_posts "
            "WHERE thread_id = ? AND post_id = ?",
            (int(thread_id), int(post_id)),
        ) as cur:
            row = await cur.fetchone()
        return row["first_seen_at"] if row else None

    async def content(self, thread_id: int, post_id: int) -> str | None:
        """The recorded text of one board post, or None."""
        async with self._db.conn.execute(
            "SELECT content FROM board_posts "
            "WHERE thread_id = ? AND post_id = ?",
            (int(thread_id), int(post_id)),
        ) as cur:
            row = await cur.fetchone()
        return row["content"] if row else None


class AutomationRepo:
    """Member requests extracted from board posts + their outcomes."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def create(
        self,
        *,
        kind: str,
        thread_id: int,
        post_id: int,
        requester_name: str | None,
        requester_mc_id: int | None,
        payload: str | None = None,
        status: str = "pending",
        status_detail: str | None = None,
    ) -> int:
        """Insert a request. A non-default ``status`` (e.g. ``skipped`` for a
        request rejected at intake) is written atomically WITH the insert —
        create-then-set_status would leave a claimable 'pending' row for a
        moment, which a concurrent poll could execute."""
        now = utcnow_iso()
        return await self._db.execute_returning_id(
            """
            INSERT INTO automation_requests
                (kind, thread_id, post_id, requester_name, requester_mc_id,
                 payload, status, status_detail, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (kind, thread_id, post_id, requester_name, requester_mc_id,
             payload, status, status_detail, now, now),
        )

    async def record_post_and_request(
        self,
        thread_id: int,
        post: dict[str, Any],
        kind: str,
        request: dict[str, Any] | None,
    ) -> tuple[bool, int | None]:
        """Atomically mark a board post seen AND, if it is a request,
        create its automation_request in status 'pending'.

        This is the fix for the stranding bug: the post's seen-state and
        the request's existence commit together, so a crash can never
        leave a post marked seen with its request lost. Returns
        (post_was_new, request_id_or_None).
        """
        now = utcnow_iso()
        async with self._db.transaction() as conn:
            cur = await conn.execute(
                """
                INSERT OR IGNORE INTO board_posts
                    (thread_id, post_id, author_name, author_mc_id,
                     raw_timestamp, content, first_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    thread_id,
                    post["post_id"],
                    post.get("author_name"),
                    post.get("author_mc_id"),
                    post.get("raw_timestamp"),
                    post["content"],
                    now,
                ),
            )
            if cur.rowcount == 0:
                return (False, None)  # already recorded on a prior poll
            if request is None:
                return (True, None)
            rcur = await conn.execute(
                """
                INSERT INTO automation_requests
                    (kind, thread_id, post_id, requester_name, requester_mc_id,
                     payload, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    kind,
                    thread_id,
                    post["post_id"],
                    request.get("requester_name"),
                    request.get("requester_mc_id"),
                    request.get("payload"),
                    now,
                    now,
                ),
            )
            return (True, rcur.lastrowid)

    async def recent_request_count(
        self,
        kind: str,
        *,
        since_iso: str,
        requester_mc_id: int | None = None,
        discord_user_id: int | None = None,
        requester_name: str | None = None,
        before_id: int | None = None,
    ) -> int:
        """How many ``kind`` requests one person filed since ``since_iso`` —
        the basis for per-member rate limits.

        The person is matched on ANY of the given identifiers (MC id,
        Discord id in the payload, name case-insensitively), so switching
        the intake channel (Discord panel vs. board post) cannot dodge the
        count. Rows that were refused/rejected don't count: an intake
        rejection (payload flag) or an executor refusal (``skipped`` with a
        ``refused:`` detail) never consumed a build, so it must not burn
        quota. ``before_id`` bounds the count to rows created before a
        specific row — an executor re-check stays deterministic no matter
        when a retry runs."""
        identity: list[str] = []
        params: list = [kind, since_iso]
        if requester_mc_id is not None:
            identity.append("requester_mc_id = ?")
            params.append(requester_mc_id)
        if discord_user_id:
            identity.append("json_extract(payload, '$.discord_user_id') = ?")
            params.append(discord_user_id)
        if requester_name:
            identity.append("requester_name = ? COLLATE NOCASE")
            params.append(requester_name)
        if not identity:
            return 0
        sql = (
            "SELECT COUNT(*) AS n FROM automation_requests "
            "WHERE kind = ? AND created_at >= ? "
            "AND COALESCE(json_extract(payload, '$.intake_rejected'), 0) = 0 "
            "AND NOT (status = 'skipped' AND status_detail LIKE 'refused:%') "
            f"AND ({' OR '.join(identity)})"
        )
        if before_id is not None:
            sql += " AND id < ?"
            params.append(before_id)
        async with self._db.conn.execute(sql, params) as cur:
            row = await cur.fetchone()
        return int(row["n"] if row else 0)

    async def claimable(self, kind: str) -> list[aiosqlite.Row]:
        """Requests ready to execute: fresh 'pending' ones plus 'waiting'
        ones whose retry time is due."""
        async with self._db.conn.execute(
            """
            SELECT * FROM automation_requests
            WHERE kind = ? AND (
                status = 'pending'
                OR (status = 'waiting'
                    AND (next_attempt_at IS NULL OR next_attempt_at <= ?))
            )
            ORDER BY id ASC
            """,
            (kind, utcnow_iso()),
        ) as cur:
            return list(await cur.fetchall())

    async def queue_ahead(self, kind: str, request_id: int) -> int:
        """How many still-open ``kind`` requests sit AHEAD of ``request_id``
        in the queue. The executor walks claimable rows in id order, so an
        older pending/waiting/processing row is served first. A row whose
        build was already submitted (``pending_confirm``: only waiting for
        API proof) no longer competes for funds and isn't counted."""
        async with self._db.conn.execute(
            """
            SELECT COUNT(*) FROM automation_requests
            WHERE kind = ? AND id < ?
              AND status IN ('pending', 'waiting', 'processing')
              AND json_extract(COALESCE(payload, '{}'),
                               '$.pending_confirm') IS NULL
            """,
            (kind, request_id),
        ) as cur:
            row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def fifo_blockers(self, kind: str, request_id: int) -> int:
        """How many OLDER ``kind`` requests must be served before
        ``request_id`` may spend alliance funds — the first-in-first-out
        rule. Only rows that passed their member gates (a resolved
        ``building_type`` in the payload) and are still waiting to be
        BUILT count: a row whose build was submitted (``pending_confirm``)
        or already landed (``built_at``) no longer competes for funds, and
        a not-yet-gated row is processed before this one in the same
        id-ordered pass anyway. An older row parked by an error backoff
        DOES block: a newer request must never overtake it."""
        async with self._db.conn.execute(
            """
            SELECT COUNT(*) FROM automation_requests
            WHERE kind = ? AND id < ?
              AND status IN ('pending', 'waiting', 'processing')
              AND json_extract(COALESCE(payload, '{}'),
                               '$.building_type') IS NOT NULL
              AND json_extract(COALESCE(payload, '{}'),
                               '$.pending_confirm') IS NULL
              AND json_extract(COALESCE(payload, '{}'),
                               '$.built_at') IS NULL
            """,
            (kind, request_id),
        ) as cur:
            row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def open_queue(self, kind: str) -> list[aiosqlite.Row]:
        """Every still-open ``kind`` request in serving (id) order — what
        the public queue post lists."""
        async with self._db.conn.execute(
            """
            SELECT * FROM automation_requests
            WHERE kind = ? AND status IN ('pending', 'waiting', 'processing')
            ORDER BY id ASC
            """,
            (kind,),
        ) as cur:
            return list(await cur.fetchall())

    async def stuck_actionable(
        self, kind: str, *, older_minutes: int
    ) -> list[aiosqlite.Row]:
        """Claimable rows that have sat untouched for ``older_minutes`` —
        the watchdog's definition of "stuck": due but nothing moved them."""
        import datetime as _dt

        cutoff = (
            _dt.datetime.now(_dt.timezone.utc)
            - _dt.timedelta(minutes=older_minutes)
        ).isoformat()
        async with self._db.conn.execute(
            """
            SELECT * FROM automation_requests
            WHERE kind = ? AND (
                status = 'pending'
                OR (status = 'waiting'
                    AND (next_attempt_at IS NULL OR next_attempt_at <= ?))
            ) AND updated_at <= ?
            ORDER BY id ASC
            """,
            (kind, utcnow_iso(), cutoff),
        ) as cur:
            return list(await cur.fetchall())

    async def claim(self, request_id: int) -> bool:
        """Move a request pending/waiting -> processing atomically.

        Returns True only if this caller won the claim, so two concurrent
        polls can never execute the same (non-idempotent) action twice.
        """
        n = await self._db.execute(
            "UPDATE automation_requests SET status = 'processing', updated_at = ? "
            "WHERE id = ? AND status IN ('pending', 'waiting')",
            (utcnow_iso(), request_id),
        )
        return n == 1

    async def requeue(self, request_id: int, *, payload: str | None = None) -> bool:
        """Admin-approved retry: back to 'pending' with a clean attempt
        budget. Only terminal requests can be re-queued (an open one is
        already being worked on)."""
        sets = (
            "status = 'pending', status_detail = 're-queued by admin', "
            "attempts = 0, next_attempt_at = NULL, updated_at = ?"
        )
        params: list = [utcnow_iso()]
        if payload is not None:
            sets += ", payload = ?"
            params.append(payload)
        params.append(request_id)
        n = await self._db.execute(
            f"UPDATE automation_requests SET {sets} "
            "WHERE id = ? AND status IN ('failed', 'skipped')",
            tuple(params),
        )
        return n == 1

    async def sweep_processing(self, *, requeue: bool = False) -> int:
        """A request left 'processing' was interrupted mid-action by a
        crash/restart. Re-running could repeat a non-idempotent
        MissionChief action, so flag it for manual review instead of
        silently losing it or blindly retrying. Call once at startup.

        ``requeue`` (dry-run) instead re-arms it to 'pending': in dry-run no
        real action can have half-run, so it's safe (and less alarming) to
        just re-process it cleanly."""
        if requeue:
            return await self._db.execute(
                "UPDATE automation_requests SET status = 'pending', "
                "status_detail = NULL, updated_at = ? WHERE status = 'processing'",
                (utcnow_iso(),),
            )
        return await self._db.execute(
            "UPDATE automation_requests SET status = 'failed', "
            "status_detail = 'interrupted mid-action — please verify on MissionChief', "
            "posted_at = NULL, updated_at = ? WHERE status = 'processing'",
            (utcnow_iso(),),
        )

    async def sweep_stale_processing(self, cutoff_iso: str, *, requeue: bool = False) -> int:
        """Release requests stuck in 'processing' since before ``cutoff_iso``.

        The startup sweep only runs at boot; this is the periodic safety net
        for a request that got stranded while the bot kept running (an
        interrupted action that never reached a terminal state). Only rows
        whose ``updated_at`` predates the cutoff are touched, so a genuinely
        in-flight action (claimed just now) is never disturbed. ``requeue``
        (dry-run) re-arms it to 'pending' rather than failing it."""
        if requeue:
            return await self._db.execute(
                "UPDATE automation_requests SET status = 'pending', "
                "status_detail = NULL, updated_at = ? "
                "WHERE status = 'processing' AND updated_at < ?",
                (utcnow_iso(), cutoff_iso),
            )
        return await self._db.execute(
            "UPDATE automation_requests SET status = 'failed', "
            "status_detail = 'interrupted mid-action (stale) — please verify on MissionChief', "
            "posted_at = NULL, updated_at = ? "
            "WHERE status = 'processing' AND updated_at < ?",
            (utcnow_iso(), cutoff_iso),
        )

    async def set_status(
        self,
        request_id: int,
        status: str,
        detail: str | None = None,
        *,
        payload: str | None = None,
        next_attempt_at: str | None = None,
        bump_attempts: bool = False,
        announce: bool = True,
    ) -> None:
        """Update a request. ``announce=True`` re-arms the Discord
        notification; pass False for retries that don't change state."""
        sets = ["status = ?", "status_detail = ?", "updated_at = ?"]
        params: list[Any] = [status, detail, utcnow_iso()]
        if announce:
            sets.append("posted_at = NULL")
        if payload is not None:
            sets.append("payload = ?")
            params.append(payload)
        sets.append("next_attempt_at = ?")
        params.append(next_attempt_at)
        if bump_attempts:
            sets.append("attempts = attempts + 1")
        params.append(request_id)
        await self._db.execute(
            f"UPDATE automation_requests SET {', '.join(sets)} WHERE id = ?",
            tuple(params),
        )

    async def get(self, request_id: int) -> aiosqlite.Row | None:
        async with self._db.conn.execute(
            "SELECT * FROM automation_requests WHERE id = ?", (request_id,)
        ) as cur:
            return await cur.fetchone()

    async def recent(self, limit: int = 15) -> list[aiosqlite.Row]:
        async with self._db.conn.execute(
            "SELECT * FROM automation_requests ORDER BY id DESC LIMIT ?", (limit,)
        ) as cur:
            return list(await cur.fetchall())

    async def open_requests(self, limit: int = 200) -> list[aiosqlite.Row]:
        """Queued requests nobody has started yet. 'processing' is left out
        on purpose: that row is mid-flight in the executor and cancelling it
        would race a real MissionChief action."""
        async with self._db.conn.execute(
            "SELECT * FROM automation_requests "
            "WHERE status IN ('pending', 'waiting') ORDER BY id ASC LIMIT ?",
            (limit,),
        ) as cur:
            return list(await cur.fetchall())

    async def cancel(self, request_id: int, detail: str = "cancelled") -> bool:
        """Drop a not-yet-started request. Returns True if it was open.
        'cancelled' is outside :meth:`pending_announcements`' status set, so
        this never produces an outcome embed or a requester DM."""
        n = await self._db.execute(
            "UPDATE automation_requests SET status = 'cancelled', "
            "status_detail = ?, updated_at = ? "
            "WHERE id = ? AND status IN ('pending', 'waiting')",
            (detail, utcnow_iso(), request_id),
        )
        return n == 1

    async def pending_announcements(self, limit: int = 20) -> list[aiosqlite.Row]:
        """Terminal-state requests not yet announced in Discord."""
        async with self._db.conn.execute(
            """
            SELECT * FROM automation_requests
            WHERE posted_at IS NULL AND status IN ('done', 'failed', 'skipped', 'waiting')
            ORDER BY id ASC LIMIT ?
            """,
            (limit,),
        ) as cur:
            return list(await cur.fetchall())

    async def mark_posted(self, request_id: int) -> None:
        await self._db.execute(
            "UPDATE automation_requests SET posted_at = ? WHERE id = ?",
            (utcnow_iso(), request_id),
        )

    async def open_count(self, kind: str | None = None) -> int:
        sql = (
            "SELECT COUNT(*) AS n FROM automation_requests "
            "WHERE status IN ('pending', 'waiting', 'processing')"
        )
        params: tuple = ()
        if kind is not None:
            sql += " AND kind = ?"
            params = (kind,)
        async with self._db.conn.execute(sql, params) as cur:
            row = await cur.fetchone()
        return row["n"]

    async def activity_counts(
        self, start_iso: str | None, end_iso: str
    ) -> list[aiosqlite.Row]:
        """Request counts grouped by (kind, status) within a period
        (half-open end, so period boundaries never double count)."""
        query = (
            "SELECT kind, status, COUNT(*) AS n FROM automation_requests "
            "WHERE created_at < ?"
        )
        params: list[Any] = [end_iso]
        if start_iso:
            query += " AND created_at >= ?"
            params.append(start_iso)
        query += " GROUP BY kind, status ORDER BY kind, status"
        async with self._db.conn.execute(query, params) as cur:
            return list(await cur.fetchall())


class MissionsRepo:
    """Custom "Own mission" queue: member-parameterised large scale
    alliance missions, started one at a time at the next free slot.

    Mirrors :class:`AutomationRepo`'s claim/sweep semantics so a crash can
    never double-start a (non-idempotent) mission.
    """

    # Canonical request columns (the unified model). Legacy footprint
    # columns (mission_type_id/poi_type/size/shape/amount/coins) still exist
    # for old rows but are no longer written — the model is now
    # kind/mission_source/preset_type_id/caption/custom_values/saved_name.
    _COLUMNS = (
        "source", "kind", "mission_source", "preset_type_id", "caption",
        "custom_values", "saved_name", "recurring", "rotation_id",
        "event_type_id", "event_random", "area", "shape", "call_volume",
        "location_text", "latitude", "longitude", "address",
        "requester_name", "requester_mc_id", "discord_user_id", "channel_id",
        "board_thread_id", "board_post_id",
        # Written at insert time only for terminal-at-intake rows (a request
        # rejected by the intake gate) — a create-then-set_status pair would
        # briefly leave a claimable 'pending' row for the scheduler.
        "status", "status_detail",
    )

    def __init__(self, db: Database) -> None:
        self._db = db

    async def create(self, **fields: Any) -> int:
        cols = [c for c in self._COLUMNS if c in fields]
        now = utcnow_iso()
        placeholders = ", ".join(["?"] * (len(cols) + 2))
        params = [fields[c] for c in cols] + [now, now]
        return await self._db.execute_returning_id(
            f"INSERT INTO scheduled_missions ({', '.join(cols)}, created_at, updated_at) "
            f"VALUES ({placeholders})",
            tuple(params),
        )

    async def create_from_board(
        self, thread_id: int, post_id: int, spec_fields: dict[str, Any],
        *, requester_name: str | None, requester_mc_id: int | None,
    ) -> int | None:
        """Insert a board-sourced mission, deduped on (thread, post).

        ``spec_fields`` carries the unified model keys (kind, mission_source,
        preset_type_id, caption, custom_values, saved_name, recurring,
        location_text). Returns the new id, or None if this post already
        enqueued a mission (idempotent re-scan)."""
        now = utcnow_iso()
        async with self._db.transaction() as conn:
            cur = await conn.execute(
                """
                INSERT OR IGNORE INTO scheduled_missions
                    (source, kind, mission_source, preset_type_id, caption,
                     custom_values, saved_name, recurring,
                     event_type_id, event_random, area, shape, call_volume,
                     location_text, requester_name, requester_mc_id,
                     board_thread_id, board_post_id, created_at, updated_at)
                VALUES ('board', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    spec_fields.get("kind", "large"),
                    spec_fields.get("mission_source", "preset"),
                    spec_fields.get("preset_type_id"),
                    spec_fields.get("caption"),
                    spec_fields.get("custom_values"),
                    spec_fields.get("saved_name"),
                    1 if spec_fields.get("recurring") else 0,
                    spec_fields.get("event_type_id"),
                    1 if spec_fields.get("event_random") else 0,
                    spec_fields.get("area"),
                    # `shape` is the legacy NOT NULL column (from 0003); never
                    # insert NULL or INSERT OR IGNORE would silently drop the row.
                    spec_fields.get("shape") or "rectangle",
                    spec_fields.get("call_volume"),
                    spec_fields.get("location_text"),
                    requester_name,
                    requester_mc_id,
                    thread_id,
                    post_id,
                    now,
                    now,
                ),
            )
            return cur.lastrowid if cur.rowcount else None

    async def claimable(self) -> list[aiosqlite.Row]:
        """Missions ready to run: 'pending' plus due 'waiting' ones."""
        async with self._db.conn.execute(
            """
            SELECT * FROM scheduled_missions
            WHERE status = 'pending'
               OR (status = 'waiting'
                   AND (next_attempt_at IS NULL OR next_attempt_at <= ?))
            ORDER BY id ASC
            """,
            (utcnow_iso(),),
        ) as cur:
            return list(await cur.fetchall())

    async def claim(self, mission_id: int) -> bool:
        """Move pending/waiting -> processing atomically (single-winner)."""
        n = await self._db.execute(
            "UPDATE scheduled_missions SET status = 'processing', updated_at = ? "
            "WHERE id = ? AND status IN ('pending', 'waiting')",
            (utcnow_iso(), mission_id),
        )
        return n == 1

    async def sweep_processing(self, *, requeue: bool = False) -> int:
        """Flag missions interrupted mid-start for manual review (startup).
        ``requeue`` (dry-run) re-arms them to 'pending' instead — nothing real
        can have half-run in dry-run, so they just re-process cleanly."""
        if requeue:
            return await self._db.execute(
                "UPDATE scheduled_missions SET status = 'pending', "
                "status_detail = NULL, updated_at = ? WHERE status = 'processing'",
                (utcnow_iso(),),
            )
        return await self._db.execute(
            "UPDATE scheduled_missions SET status = 'failed', "
            "status_detail = 'interrupted mid-start — please verify on MissionChief', "
            "posted_at = NULL, updated_at = ? WHERE status = 'processing'",
            (utcnow_iso(),),
        )

    async def sweep_stale_processing(self, cutoff_iso: str, *, requeue: bool = False) -> int:
        """Release missions stuck in 'processing' since before ``cutoff_iso``
        (periodic safety net; only rows older than the cutoff, so a just-
        claimed start is never disturbed). ``requeue`` (dry-run) re-arms to
        'pending' instead of failing."""
        if requeue:
            return await self._db.execute(
                "UPDATE scheduled_missions SET status = 'pending', "
                "status_detail = NULL, updated_at = ? "
                "WHERE status = 'processing' AND updated_at < ?",
                (utcnow_iso(), cutoff_iso),
            )
        return await self._db.execute(
            "UPDATE scheduled_missions SET status = 'failed', "
            "status_detail = 'interrupted mid-start (stale) — please verify on MissionChief', "
            "posted_at = NULL, updated_at = ? "
            "WHERE status = 'processing' AND updated_at < ?",
            (utcnow_iso(), cutoff_iso),
        )

    async def set_status(
        self,
        mission_id: int,
        status: str,
        detail: str | None = None,
        *,
        latitude: float | None = None,
        longitude: float | None = None,
        address: str | None = None,
        next_attempt_at: str | None = None,
        bump_attempts: bool = False,
        reset_attempts: bool = False,
        announce: bool = True,
    ) -> None:
        sets = ["status = ?", "status_detail = ?", "updated_at = ?"]
        params: list[Any] = [status, detail, utcnow_iso()]
        if announce:
            sets.append("posted_at = NULL")
        if latitude is not None:
            sets.append("latitude = ?")
            params.append(latitude)
        if longitude is not None:
            sets.append("longitude = ?")
            params.append(longitude)
        if address is not None:
            sets.append("address = ?")
            params.append(address)
        sets.append("next_attempt_at = ?")
        params.append(next_attempt_at)
        if bump_attempts:
            sets.append("attempts = attempts + 1")
        elif reset_attempts:
            sets.append("attempts = 0")
        params.append(mission_id)
        await self._db.execute(
            f"UPDATE scheduled_missions SET {', '.join(sets)} WHERE id = ?",
            tuple(params),
        )

    async def link_rotation(self, mission_id: int, rotation_id: int) -> None:
        """Record that this (recurring) request was promoted to a rotation
        entry, so it can never be promoted twice."""
        await self._db.execute(
            "UPDATE scheduled_missions SET rotation_id = ?, updated_at = ? WHERE id = ?",
            (rotation_id, utcnow_iso(), mission_id),
        )

    async def cancel(
        self, mission_id: int, detail: str = "cancelled by admin"
    ) -> bool:
        """Cancel a not-yet-started mission. Returns True if it was open."""
        n = await self._db.execute(
            "UPDATE scheduled_missions SET status = 'cancelled', "
            "status_detail = ?, posted_at = NULL, updated_at = ? "
            "WHERE id = ? AND status IN ('pending', 'waiting')",
            (detail, utcnow_iso(), mission_id),
        )
        return n == 1

    async def delete(self, mission_id: int) -> bool:
        """Hard-delete a mission row (any status). Returns True if removed."""
        n = await self._db.execute(
            "DELETE FROM scheduled_missions WHERE id = ?", (mission_id,)
        )
        return n == 1

    async def delete_terminal(self) -> int:
        """Remove all finished missions (done/failed/skipped/cancelled) — a
        tidy-up that leaves open (pending/waiting/processing) ones alone."""
        return await self._db.execute(
            "DELETE FROM scheduled_missions "
            "WHERE status IN ('done', 'failed', 'skipped', 'cancelled')"
        )

    async def get(self, mission_id: int) -> aiosqlite.Row | None:
        async with self._db.conn.execute(
            "SELECT * FROM scheduled_missions WHERE id = ?", (mission_id,)
        ) as cur:
            return await cur.fetchone()

    async def recent(self, limit: int = 15) -> list[aiosqlite.Row]:
        async with self._db.conn.execute(
            "SELECT * FROM scheduled_missions ORDER BY id DESC LIMIT ?", (limit,)
        ) as cur:
            return list(await cur.fetchall())

    async def previous_saved_names(self, limit: int = 24) -> list[str]:
        """Distinct saved-mission names previously requested, newest first —
        the Discord chooser's fallback when the game's dropdown hasn't been
        cached yet. Failed/cancelled ones are excluded so a bad name isn't
        offered forever; dry-run outcomes ('skipped') remain valid options.
        (Customs are deliberately absent: custom Own missions are requested
        on the in-game board only — Discord's UI can't carry the values.)"""
        async with self._db.conn.execute(
            """
            SELECT saved_name
            FROM scheduled_missions
            WHERE kind = 'large' AND mission_source = 'saved'
              AND saved_name IS NOT NULL
              AND status NOT IN ('failed', 'cancelled')
            GROUP BY saved_name
            ORDER BY MAX(id) DESC LIMIT ?
            """,
            (limit,),
        ) as cur:
            return [row["saved_name"] for row in await cur.fetchall()]

    async def next_pending(self) -> aiosqlite.Row | None:
        """The member request at the head of the line — the next thing the
        scheduler would start (before falling back to the rotation). Used to
        answer "what's next and where" for the eventpinger."""
        async with self._db.conn.execute(
            "SELECT * FROM scheduled_missions "
            "WHERE status IN ('pending', 'waiting') ORDER BY id ASC LIMIT 1"
        ) as cur:
            return await cur.fetchone()

    async def reverify_waiting(self, cap_iso: str) -> int:
        """Pull every waiting row's next retry within the cap, so parked
        requests are re-verified against the live form at least that often
        — including rows parked far out by older code or a skewed clock."""
        return await self._db.execute(
            "UPDATE scheduled_missions SET next_attempt_at = ?, updated_at = ? "
            "WHERE status = 'waiting' AND next_attempt_at > ?",
            (cap_iso, utcnow_iso(), cap_iso),
        )

    async def open_recurring_unpromoted(self, *, limit: int = 25) -> list[aiosqlite.Row]:
        """Open recurring requests not yet in the rotation — promoted at
        intake so the schedule reflects them immediately, instead of only
        after their first start."""
        async with self._db.conn.execute(
            "SELECT * FROM scheduled_missions "
            "WHERE recurring = 1 AND rotation_id IS NULL "
            "AND status IN ('pending', 'waiting', 'processing') "
            "ORDER BY id ASC LIMIT ?",
            (limit,),
        ) as cur:
            return list(await cur.fetchall())

    async def open_all(self, *, limit: int = 200) -> list[aiosqlite.Row]:
        """Every queued request of every kind, oldest first. 'processing' is
        excluded: that row is inside the start engine right now."""
        async with self._db.conn.execute(
            "SELECT * FROM scheduled_missions "
            "WHERE status IN ('pending', 'waiting') ORDER BY id ASC LIMIT ?",
            (limit,),
        ) as cur:
            return list(await cur.fetchall())

    async def open_for_kind(self, kind: str, *, limit: int = 15) -> list[aiosqlite.Row]:
        """Open (queued) requests of one kind, oldest first — the board's
        'what is on the schedule' post."""
        async with self._db.conn.execute(
            "SELECT * FROM scheduled_missions "
            "WHERE kind = ? AND status IN ('pending', 'waiting', 'processing') "
            "ORDER BY id ASC LIMIT ?",
            (kind, limit),
        ) as cur:
            return list(await cur.fetchall())

    async def open_count(self) -> int:
        async with self._db.conn.execute(
            "SELECT COUNT(*) AS n FROM scheduled_missions "
            "WHERE status IN ('pending', 'waiting', 'processing')"
        ) as cur:
            row = await cur.fetchone()
        return row["n"]

    async def status_counts(
        self, start_iso: str | None, end_iso: str
    ) -> dict[str, int]:
        """Mission counts by status within a period (created_at,
        half-open end)."""
        query = "SELECT status, COUNT(*) AS n FROM scheduled_missions WHERE created_at < ?"
        params: list[Any] = [end_iso]
        if start_iso:
            query += " AND created_at >= ?"
            params.append(start_iso)
        query += " GROUP BY status ORDER BY n DESC"
        async with self._db.conn.execute(query, params) as cur:
            return {row["status"]: row["n"] for row in await cur.fetchall()}

    async def pending_announcements(self, limit: int = 20) -> list[aiosqlite.Row]:
        async with self._db.conn.execute(
            """
            SELECT * FROM scheduled_missions
            WHERE posted_at IS NULL
              AND status IN ('done', 'failed', 'skipped', 'waiting', 'cancelled')
            ORDER BY id ASC LIMIT ?
            """,
            (limit,),
        ) as cur:
            return list(await cur.fetchall())

    async def mark_posted(self, mission_id: int) -> None:
        await self._db.execute(
            "UPDATE scheduled_missions SET posted_at = ? WHERE id = ?",
            (utcnow_iso(), mission_id),
        )


class RotationRepo:
    """The admin rotation list: locations the bot auto-starts and keeps
    cycling forever, one per free mission slot, filling gaps when no member
    request is pending.

    "Next up" is the active entry started least recently (never-started
    first), so the cycle is fair round-robin without a stored pointer.
    """

    _COLUMNS = (
        "location_text", "kind", "mission_source", "preset_type_id",
        "caption", "custom_values", "saved_name",
        "event_type_id", "event_random", "area", "shape", "call_volume",
        "latitude", "longitude", "address", "active", "created_by",
    )

    def __init__(self, db: Database) -> None:
        self._db = db

    async def add(self, **fields: Any) -> int:
        cols = [c for c in self._COLUMNS if c in fields]
        now = utcnow_iso()
        placeholders = ", ".join(["?"] * (len(cols) + 2))
        params = [fields[c] for c in cols] + [now, now]
        return await self._db.execute_returning_id(
            f"INSERT INTO mission_rotation ({', '.join(cols)}, created_at, updated_at) "
            f"VALUES ({placeholders})",
            tuple(params),
        )

    async def get(self, rotation_id: int) -> aiosqlite.Row | None:
        async with self._db.conn.execute(
            "SELECT * FROM mission_rotation WHERE id = ?", (rotation_id,)
        ) as cur:
            return await cur.fetchone()

    async def list_all(self, *, active_only: bool = False) -> list[aiosqlite.Row]:
        query = "SELECT * FROM mission_rotation"
        if active_only:
            query += " WHERE active = 1"
        query += " ORDER BY id ASC"
        async with self._db.conn.execute(query) as cur:
            return list(await cur.fetchall())

    async def copy_kind(
        self, *, from_kind: str, to_kind: str, created_by: str | None = None
    ) -> tuple[list[int], list[str]]:
        """Copy every ACTIVE ``from_kind`` entry's LOCATION to a new
        ``to_kind`` preset entry (no preset type — the scheduler picks a
        random one per start). Returns ``(new ids, skipped locations)``.

        A location that already has a ``to_kind`` entry (same coordinates,
        or the same normalized location text) is skipped, so the command is
        idempotent — re-running it never duplicates."""
        def _loc_keys(row_or_none, text, lat, lng) -> set:
            keys = set()
            if text:
                keys.add(" ".join(str(text).casefold().split()))
            if lat is not None and lng is not None:
                keys.add((round(float(lat), 4), round(float(lng), 4)))
            return keys

        existing: set = set()
        for row in await self.list_all():
            if row["kind"] != to_kind:
                continue
            existing |= _loc_keys(
                row, row["location_text"] or row["address"],
                row["latitude"], row["longitude"],
            )

        added: list[int] = []
        skipped: list[str] = []
        for row in await self.list_all(active_only=True):
            if row["kind"] != from_kind:
                continue
            where = row["location_text"] or row["address"] or "?"
            keys = _loc_keys(
                row, row["location_text"] or row["address"],
                row["latitude"], row["longitude"],
            )
            if keys & existing:
                skipped.append(where)
                continue
            new_id = await self.add(
                location_text=row["location_text"],
                kind=to_kind,
                mission_source="preset",
                preset_type_id=None,
                latitude=row["latitude"],
                longitude=row["longitude"],
                address=row["address"],
                active=1,
                created_by=created_by or f"copy from {from_kind}",
            )
            added.append(new_id)
            existing |= keys
        return added, skipped

    async def next_entry(self, kind: str | None = None) -> aiosqlite.Row | None:
        """The active entry due to run next: least-recently started first,
        never-started (NULL last_started_at) ahead of all, ties by id.
        With ``kind``, the next entry of that kind only — the large and
        event cooldowns are separate, so a blocked kind must not hide the
        other kind's runnable head.

        Entries whose ORIGINATING queue request is still open are skipped:
        recurring requests are promoted at intake, so until that first
        queued start happens the rotation must not also start the same
        location — one request would otherwise run twice."""
        kind_filter = "AND r.kind = ? " if kind is not None else ""
        params: tuple = (kind,) if kind is not None else ()
        async with self._db.conn.execute(
            "SELECT * FROM mission_rotation r WHERE r.active = 1 "
            f"{kind_filter}"
            "AND NOT EXISTS (SELECT 1 FROM scheduled_missions m "
            "  WHERE m.rotation_id = r.id "
            "  AND m.status IN ('pending', 'waiting', 'processing')) "
            "ORDER BY (r.last_started_at IS NOT NULL), r.last_started_at, r.id "
            "LIMIT 1",
            params,
        ) as cur:
            return await cur.fetchone()

    async def active_count(self) -> int:
        async with self._db.conn.execute(
            "SELECT COUNT(*) AS n FROM mission_rotation WHERE active = 1"
        ) as cur:
            row = await cur.fetchone()
        return row["n"]

    async def mark_started(
        self,
        rotation_id: int,
        *,
        latitude: float | None = None,
        longitude: float | None = None,
        address: str | None = None,
    ) -> None:
        """Advance the cycle for this entry, caching its resolved location."""
        sets = [
            "last_started_at = ?", "start_count = start_count + 1", "updated_at = ?"
        ]
        params: list[Any] = [utcnow_iso(), utcnow_iso()]
        if latitude is not None:
            sets.append("latitude = ?")
            params.append(latitude)
        if longitude is not None:
            sets.append("longitude = ?")
            params.append(longitude)
        if address is not None:
            sets.append("address = ?")
            params.append(address)
        params.append(rotation_id)
        await self._db.execute(
            f"UPDATE mission_rotation SET {', '.join(sets)} WHERE id = ?",
            tuple(params),
        )

    async def cache_location(
        self, rotation_id: int, latitude: float, longitude: float, address: str | None
    ) -> None:
        await self._db.execute(
            "UPDATE mission_rotation SET latitude = ?, longitude = ?, address = ?, "
            "updated_at = ? WHERE id = ?",
            (latitude, longitude, address, utcnow_iso(), rotation_id),
        )

    async def set_active(self, rotation_id: int, active: bool) -> bool:
        n = await self._db.execute(
            "UPDATE mission_rotation SET active = ?, updated_at = ? WHERE id = ?",
            (1 if active else 0, utcnow_iso(), rotation_id),
        )
        return n == 1

    async def deactivate_with_note(self, rotation_id: int, note: str) -> None:
        """Pause an entry that can't run (e.g. its location won't geocode),
        recording why so an admin sees it in the list."""
        await self._db.execute(
            "UPDATE mission_rotation SET active = 0, address = ?, updated_at = ? "
            "WHERE id = ?",
            (note[:200], utcnow_iso(), rotation_id),
        )

    async def remove(self, rotation_id: int) -> bool:
        n = await self._db.execute(
            "DELETE FROM mission_rotation WHERE id = ?", (rotation_id,)
        )
        return n == 1


class EventPingsRepo:
    """Outbox of real alliance mission/event starts awaiting a role ping.

    The scheduler adds a row per confirmed start; the EventPinger cog
    delivers it to Discord and marks it posted. Same pattern as the
    mission outcome publisher: Discord stays out of the scheduler and a
    restart between start and ping loses nothing.
    """

    def __init__(self, db: Database) -> None:
        self._db = db

    async def add(
        self,
        *,
        kind: str,
        name: str | None,
        address: str | None,
        latitude: float | None,
        longitude: float | None,
    ) -> int:
        return await self._db.execute_returning_id(
            "INSERT INTO event_pings (kind, name, address, latitude, longitude, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (kind, name, address, latitude, longitude, utcnow_iso()),
        )

    async def unposted(self, limit: int = 10) -> list[aiosqlite.Row]:
        async with self._db.conn.execute(
            "SELECT * FROM event_pings WHERE posted_at IS NULL "
            "ORDER BY id ASC LIMIT ?",
            (limit,),
        ) as cur:
            return list(await cur.fetchall())

    async def mark_posted(self, ping_id: int) -> None:
        await self._db.execute(
            "UPDATE event_pings SET posted_at = ? WHERE id = ?",
            (utcnow_iso(), ping_id),
        )


class BoardDeletionRepo:
    """Board request posts scheduled for later deletion (the 12h tidy-up).

    A post is scheduled once it's been handled; the sweep deletes it after
    ``due_at``. On failure the sweep bumps ``attempts`` and pushes ``due_at``
    out; after ``MAX_ATTEMPTS`` the row is dropped so it can't retry forever.
    """

    MAX_ATTEMPTS = 6

    def __init__(self, db: Database) -> None:
        self._db = db

    async def schedule(
        self, thread_id: int, post_id: int, *, due_at: str, reason: str | None = None
    ) -> None:
        """Queue a post for deletion at ``due_at``. Idempotent per (thread,
        post): a repeat keeps the earlier due time."""
        await self._db.execute(
            """
            INSERT INTO board_pending_deletions
                (thread_id, post_id, reason, due_at, attempts, created_at)
            VALUES (?, ?, ?, ?, 0, ?)
            ON CONFLICT(thread_id, post_id) DO UPDATE SET
                due_at = MIN(due_at, excluded.due_at),
                reason = COALESCE(reason, excluded.reason)
            """,
            (int(thread_id), int(post_id), reason, due_at, utcnow_iso()),
        )

    async def due(self, *, limit: int = 50) -> list[aiosqlite.Row]:
        """Rows whose deletion time has arrived, soonest first."""
        async with self._db.conn.execute(
            "SELECT * FROM board_pending_deletions WHERE due_at <= ? "
            "ORDER BY due_at ASC LIMIT ?",
            (utcnow_iso(), limit),
        ) as cur:
            return await cur.fetchall()

    async def remove(self, row_id: int) -> None:
        await self._db.execute(
            "DELETE FROM board_pending_deletions WHERE id = ?", (row_id,)
        )

    async def bump(self, row_id: int, *, backoff_seconds: int, error: str | None) -> None:
        """Record a failed attempt and push the next try out by ``backoff_seconds``."""
        next_due = (
            dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=backoff_seconds)
        ).isoformat()
        await self._db.execute(
            "UPDATE board_pending_deletions SET attempts = attempts + 1, "
            "last_error = ?, due_at = ? WHERE id = ?",
            ((error or "")[:200] or None, next_due, row_id),
        )

    async def pending_count(self) -> int:
        async with self._db.conn.execute(
            "SELECT COUNT(*) AS n FROM board_pending_deletions"
        ) as cur:
            row = await cur.fetchone()
        return row["n"] if row else 0


class RemindersRepo:
    """Training-finished reminders for Discord-sourced requests."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def add(
        self,
        *,
        discord_user_id: int,
        channel_id: int | None,
        training: str,
        due_at: str,
        request_id: int | None = None,
    ) -> int:
        return await self._db.execute_returning_id(
            "INSERT INTO training_reminders "
            "(discord_user_id, channel_id, training, due_at, request_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (discord_user_id, channel_id, training, due_at, request_id, utcnow_iso()),
        )

    async def due(self, *, limit: int = 25) -> list[aiosqlite.Row]:
        async with self._db.conn.execute(
            "SELECT * FROM training_reminders "
            "WHERE posted_at IS NULL AND due_at <= ? ORDER BY due_at ASC LIMIT ?",
            (utcnow_iso(), limit),
        ) as cur:
            return await cur.fetchall()

    async def mark_posted(self, reminder_id: int) -> None:
        await self._db.execute(
            "UPDATE training_reminders SET posted_at = ? WHERE id = ?",
            (utcnow_iso(), reminder_id),
        )


class LinksRepo:
    """Discord <-> MissionChief identity links + the verification queue."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def approved_count_between(
        self, start_iso: str | None, end_iso: str
    ) -> int:
        """Verifications that reached 'approved' in the period (the
        overview reports' verification line)."""
        query = "SELECT COUNT(*) AS n FROM member_links WHERE status = 'approved'"
        params: list[Any] = []
        if start_iso:
            query += " AND updated_at >= ? AND updated_at < ?"
            params += [start_iso, end_iso]
        else:
            query += " AND updated_at < ?"
            params.append(end_iso)
        async with self._db.conn.execute(query, params) as cur:
            row = await cur.fetchone()
        return row["n"]

    async def get_by_discord(self, discord_id: int) -> aiosqlite.Row | None:
        async with self._db.conn.execute(
            "SELECT * FROM member_links WHERE discord_id = ?", (discord_id,)
        ) as cur:
            return await cur.fetchone()

    async def get_by_mc(self, mc_user_id: int) -> aiosqlite.Row | None:
        async with self._db.conn.execute(
            "SELECT * FROM member_links WHERE mc_user_id = ?", (mc_user_id,)
        ) as cur:
            return await cur.fetchone()

    async def all_approved(self) -> list[aiosqlite.Row]:
        async with self._db.conn.execute(
            "SELECT * FROM member_links WHERE status = 'approved'"
        ) as cur:
            return await cur.fetchall()

    async def upsert(
        self, discord_id: int, mc_user_id: int, *, status: str, reviewer_id: int = 0
    ) -> None:
        """One link per Discord account; an MC account can only be claimed
        once — claiming it steals it from a stale link (people re-verify
        after renames), which the UNIQUE index would otherwise block."""
        now = utcnow_iso()
        async with self._db.transaction() as conn:
            await conn.execute(
                "DELETE FROM member_links WHERE mc_user_id = ? AND discord_id != ?",
                (mc_user_id, discord_id),
            )
            await conn.execute(
                "INSERT INTO member_links "
                "(discord_id, mc_user_id, status, reviewer_id, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(discord_id) DO UPDATE SET mc_user_id = excluded.mc_user_id, "
                "status = excluded.status, reviewer_id = excluded.reviewer_id, "
                "updated_at = excluded.updated_at, rejoin_pending_at = NULL",
                (discord_id, mc_user_id, status, reviewer_id, now, now),
            )

    async def delete(self, discord_id: int) -> bool:
        n = await self._db.execute(
            "DELETE FROM member_links WHERE discord_id = ?", (discord_id,)
        )
        return n > 0

    async def mark_rejoin_pending(self, discord_id: int) -> None:
        """Hold a link after a server rejoin under a mismatching nickname.
        Keeps the first timestamp; re-verifying (``upsert``) clears it."""
        await self._db.execute(
            "UPDATE member_links SET rejoin_pending_at = ? "
            "WHERE discord_id = ? AND rejoin_pending_at IS NULL",
            (utcnow_iso(), discord_id),
        )

    async def clear_rejoin_pending(self, discord_id: int) -> None:
        await self._db.execute(
            "UPDATE member_links SET rejoin_pending_at = NULL WHERE discord_id = ?",
            (discord_id,),
        )

    # -- verification queue ------------------------------------------------

    async def queue_add(
        self, discord_id: int, *, mc_user_id: int | None,
        display_name: str | None, guild_id: int | None,
    ) -> None:
        await self._db.execute(
            "INSERT INTO verify_queue "
            "(discord_id, mc_user_id, display_name, guild_id, attempts, enqueued_at) "
            "VALUES (?, ?, ?, ?, 0, ?) "
            "ON CONFLICT(discord_id) DO NOTHING",
            (discord_id, mc_user_id, display_name, guild_id, utcnow_iso()),
        )

    async def queue_get(self, discord_id: int) -> aiosqlite.Row | None:
        async with self._db.conn.execute(
            "SELECT * FROM verify_queue WHERE discord_id = ?", (discord_id,)
        ) as cur:
            return await cur.fetchone()

    async def queue_all(self) -> list[aiosqlite.Row]:
        async with self._db.conn.execute(
            "SELECT * FROM verify_queue ORDER BY enqueued_at ASC"
        ) as cur:
            return await cur.fetchall()

    async def queue_bump(self, discord_id: int) -> None:
        await self._db.execute(
            "UPDATE verify_queue SET attempts = attempts + 1 WHERE discord_id = ?",
            (discord_id,),
        )

    async def queue_remove(self, discord_id: int) -> None:
        await self._db.execute(
            "DELETE FROM verify_queue WHERE discord_id = ?", (discord_id,)
        )


#: The profile sections a member manages themselves (column names).
PROFILE_FIELDS = (
    "timezone", "playtimes", "bio", "specialties", "birthday",
    "vehicles", "buildings",
)


class MemberProfilesRepo:
    """Self-managed member profiles (one row per Discord account)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def get(self, discord_user_id: int) -> aiosqlite.Row | None:
        async with self._db.conn.execute(
            "SELECT * FROM member_profiles WHERE discord_user_id = ?",
            (discord_user_id,),
        ) as cur:
            return await cur.fetchone()

    async def set_fields(self, discord_user_id: int, **fields: str | None) -> None:
        """Upsert the given profile fields; empty strings clear a field."""
        unknown = set(fields) - set(PROFILE_FIELDS)
        if unknown:
            raise ValueError(f"unknown profile fields: {sorted(unknown)}")
        if not fields:
            return
        now = utcnow_iso()
        cleaned = {k: (v.strip() if isinstance(v, str) else v) or None
                   for k, v in fields.items()}
        columns = ", ".join(cleaned)
        placeholders = ", ".join("?" for _ in cleaned)
        updates = ", ".join(f"{k} = excluded.{k}" for k in cleaned)
        await self._db.execute(
            f"INSERT INTO member_profiles (discord_user_id, {columns}, "
            "created_at, updated_at) "
            f"VALUES (?, {placeholders}, ?, ?) "
            "ON CONFLICT(discord_user_id) DO UPDATE SET "
            f"{updates}, updated_at = excluded.updated_at",
            (discord_user_id, *cleaned.values(), now, now),
        )


class MemberActionsRepo:
    """Central log of every bot-side member action (the admin feed and
    the per-member action history read from here)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def exists_since(
        self, *, action: str, since_iso: str,
        mc_user_id: int | None = None, actor_name: str | None = None,
    ) -> bool:
        """Did this member get the given bot action since ``since_iso``?
        Matched on MC id OR name (case-insensitive): a kicked member's log
        row often carries no profile link any more, so the id alone missed
        exactly the rows this check exists for (e.g. proving a game-log
        kick was the bot's own documented ``tax_kicked`` auto-kick)."""
        identity, params = [], []
        if mc_user_id is not None:
            identity.append("mc_user_id = ?")
            params.append(mc_user_id)
        if actor_name:
            identity.append("actor_name = ? COLLATE NOCASE")
            params.append(actor_name)
        if not identity:
            return False
        async with self._db.conn.execute(
            f"SELECT 1 FROM member_actions WHERE action = ? "
            f"AND ({' OR '.join(identity)}) AND created_at >= ? LIMIT 1",
            (action, *params, since_iso),
        ) as cur:
            return await cur.fetchone() is not None

    async def log(
        self, *, discord_user_id: int | None, mc_user_id: int | None,
        actor_name: str | None, action: str, detail: str | None = None,
    ) -> int:
        return await self._db.execute_returning_id(
            "INSERT INTO member_actions (discord_user_id, mc_user_id, "
            "actor_name, action, detail, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (discord_user_id, mc_user_id, actor_name, action,
             detail, utcnow_iso()),
        )

    async def for_member(
        self, *, discord_user_id: int | None = None,
        mc_user_id: int | None = None, name: str | None = None,
        limit: int = 25,
    ) -> list[aiosqlite.Row]:
        """A member's actions matched on ANY known handle. The name clause
        matters for targets without any id (e.g. a sanction against a
        departed, never-linked member) — id-only matching would hide those
        rows from every per-member view forever."""
        clauses, params = [], []
        if discord_user_id is not None:
            clauses.append("discord_user_id = ?")
            params.append(discord_user_id)
        if mc_user_id is not None:
            clauses.append("mc_user_id = ?")
            params.append(mc_user_id)
        if name:
            clauses.append("actor_name = ? COLLATE NOCASE")
            params.append(name)
        if not clauses:
            return []
        async with self._db.conn.execute(
            f"SELECT * FROM member_actions WHERE {' OR '.join(clauses)} "
            "ORDER BY id DESC LIMIT ?",
            (*params, limit),
        ) as cur:
            return list(await cur.fetchall())

    async def pending_feed(self, limit: int = 20) -> list[aiosqlite.Row]:
        async with self._db.conn.execute(
            "SELECT * FROM member_actions WHERE posted_at IS NULL "
            "ORDER BY id ASC LIMIT ?",
            (limit,),
        ) as cur:
            return list(await cur.fetchall())

    async def mark_posted(self, action_id: int) -> None:
        await self._db.execute(
            "UPDATE member_actions SET posted_at = ? WHERE id = ?",
            (utcnow_iso(), action_id),
        )


class GameSyncRepo:
    """Userscript-reported game data (one row per MC account)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def upsert(
        self, *, mc_user_id: int, discord_user_id: int | None,
        mc_name: str | None, building_count: int, vehicle_count: int,
        buildings_json: str, vehicles_json: str,
    ) -> None:
        await self._db.execute(
            """
            INSERT INTO game_sync
                (mc_user_id, discord_user_id, mc_name, building_count,
                 vehicle_count, buildings_json, vehicles_json, synced_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(mc_user_id) DO UPDATE SET
                discord_user_id = excluded.discord_user_id,
                mc_name = excluded.mc_name,
                building_count = excluded.building_count,
                vehicle_count = excluded.vehicle_count,
                buildings_json = excluded.buildings_json,
                vehicles_json = excluded.vehicles_json,
                synced_at = excluded.synced_at
            """,
            (mc_user_id, discord_user_id, mc_name, building_count,
             vehicle_count, buildings_json, vehicles_json, utcnow_iso()),
        )

    async def get_by_mc(self, mc_user_id: int) -> aiosqlite.Row | None:
        async with self._db.conn.execute(
            "SELECT * FROM game_sync WHERE mc_user_id = ?", (mc_user_id,)
        ) as cur:
            return await cur.fetchone()

    async def get_by_discord(self, discord_user_id: int) -> aiosqlite.Row | None:
        async with self._db.conn.execute(
            "SELECT * FROM game_sync WHERE discord_user_id = ?",
            (discord_user_id,),
        ) as cur:
            return await cur.fetchone()

    async def all_synced(self) -> list[aiosqlite.Row]:
        async with self._db.conn.execute(
            "SELECT * FROM game_sync ORDER BY mc_user_id"
        ) as cur:
            return list(await cur.fetchall())

    async def delete(self, mc_user_id: int) -> bool:
        """Self-service deletion (the panel's 'Delete my data' button).
        Returns True when a row was actually removed."""
        n = await self._db.execute(
            "DELETE FROM game_sync WHERE mc_user_id = ?", (mc_user_id,)
        )
        return n > 0

    async def delete_by_discord(self, discord_user_id: int) -> int:
        """Sweep companion to :meth:`delete`: any rows attached to this
        Discord account (returns the number removed)."""
        return await self._db.execute(
            "DELETE FROM game_sync WHERE discord_user_id = ?",
            (discord_user_id,),
        )


class FaqRepo:
    """Custom FAQ entries (reference bot: faqmanager). Soft-deleted rows
    stay for history but never surface in search or listings."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def add(
        self, *, question: str, answer: str, created_by: str,
        category: str | None = None, keywords: str | None = None,
    ) -> int:
        now = utcnow_iso()
        return await self._db.execute_returning_id(
            "INSERT INTO faq_entries (question, answer, category, keywords, "
            "created_by, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (question, answer, category, keywords, created_by, now, now),
        )

    async def get(self, faq_id: int) -> aiosqlite.Row | None:
        async with self._db.conn.execute(
            "SELECT * FROM faq_entries WHERE id = ? AND is_deleted = 0",
            (faq_id,),
        ) as cur:
            return await cur.fetchone()

    async def all_active(self) -> list[aiosqlite.Row]:
        async with self._db.conn.execute(
            "SELECT * FROM faq_entries WHERE is_deleted = 0 ORDER BY id ASC"
        ) as cur:
            return list(await cur.fetchall())

    async def update(
        self, faq_id: int, *, question: str | None = None,
        answer: str | None = None, category: str | None = None,
        keywords: str | None = None,
    ) -> bool:
        sets, params = ["updated_at = ?"], [utcnow_iso()]
        for column, value in (
            ("question", question), ("answer", answer),
            ("category", category), ("keywords", keywords),
        ):
            if value is not None:
                sets.append(f"{column} = ?")
                params.append(value)
        params.append(faq_id)
        n = await self._db.execute(
            f"UPDATE faq_entries SET {', '.join(sets)} "
            "WHERE id = ? AND is_deleted = 0",
            tuple(params),
        )
        return n == 1

    async def remove(self, faq_id: int) -> bool:
        n = await self._db.execute(
            "UPDATE faq_entries SET is_deleted = 1, updated_at = ? "
            "WHERE id = ? AND is_deleted = 0",
            (utcnow_iso(), faq_id),
        )
        return n == 1


class SanctionsRepo:
    """Sanctions register (reference bot: sanctionmanager). Since the v2
    migration (0022) records carry provenance (``source``), a real mute
    expiry (``expires_at``), an optional CoC rule code
    (``reason_category``) and a per-sanction ``sanction_history`` trail."""

    OFFICIAL_WARNINGS = (
        "Warning - Official 1st warning",
        "Warning - Official 2nd warning",
        "Warning - Official 3rd and last warning",
    )

    #: SQL mirror of ``sanction_rules.is_countable_offense`` — keep the
    #: two in sync. Warnings/mutes advance the CoC ladder; tax records
    #: and escalation consequences don't (or the engine would escalate
    #: on its own output).
    _COUNTABLE_WHERE = (
        "status IN ('active', 'expired') "
        "AND source NOT IN ('tax', 'escalation') "
        "AND NOT (source = 'dossier' "
        "AND sanction_type = 'Warning - Verbal warning') "
        "AND (sanction_type LIKE 'Warning%' OR sanction_type LIKE 'Mute%')"
    )

    def __init__(self, db: Database) -> None:
        self._db = db

    async def add(
        self, *, mc_user_id: int | None, mc_username: str | None,
        discord_user_id: int | None, admin_discord_id: int, admin_name: str,
        sanction_type: str, reason: str, notes: str | None = None,
        status: str = "active", reason_category: str | None = None,
        source: str = "manual", expires_at: str | None = None,
        created_at: str | None = None, same_incident_as: int | None = None,
    ) -> int:
        """``same_incident_as``: an earlier record about the same incident
        (see ``_one_per_incident``). ``created_at`` backdates a record to when it really happened.
        ``status='unverified'`` marks a game-log import awaiting a human
        Confirm/Dismiss (the reference bot's review flow)."""
        sanction_id = await self._db.execute_returning_id(
            """
            INSERT INTO sanctions
                (mc_user_id, mc_username, discord_user_id, admin_discord_id,
                 admin_name, sanction_type, reason, notes, status, created_at,
                 reason_category, source, expires_at, same_incident_as)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (mc_user_id, mc_username, discord_user_id, admin_discord_id,
             admin_name, sanction_type, reason, notes, status,
             created_at or utcnow_iso(), reason_category, source, expires_at,
             same_incident_as),
        )
        await self.add_history(
            sanction_id, action="created", actor=admin_name,
            detail=f"{sanction_type} — {reason[:200]} (source: {source})",
        )
        return sanction_id

    async def get(self, sanction_id: int) -> aiosqlite.Row | None:
        async with self._db.conn.execute(
            "SELECT * FROM sanctions WHERE id = ?", (sanction_id,)
        ) as cur:
            return await cur.fetchone()

    async def add_history(
        self, sanction_id: int, *, action: str, actor: str,
        detail: str | None = None,
    ) -> int:
        return await self._db.execute_returning_id(
            "INSERT INTO sanction_history (sanction_id, action, actor, "
            "detail, created_at) VALUES (?, ?, ?, ?, ?)",
            (sanction_id, action, actor, detail, utcnow_iso()),
        )

    async def history(self, sanction_id: int) -> list[aiosqlite.Row]:
        async with self._db.conn.execute(
            "SELECT * FROM sanction_history WHERE sanction_id = ? "
            "ORDER BY id ASC",
            (sanction_id,),
        ) as cur:
            return list(await cur.fetchall())

    async def edit(
        self, sanction_id: int, *, actor: str,
        sanction_type: str | None = None, reason: str | None = None,
        reason_category: str | None = None, notes: str | None = None,
        expires_at: str | None = None,
    ) -> bool:
        """Whitelist-update of the editable fields + audit stamp. (The
        reference bot silently dropped edits on some fields — here every
        change lands, and lands in the history too.)"""
        changes: dict[str, str | None] = {}
        if sanction_type is not None:
            changes["sanction_type"] = sanction_type
        if reason is not None:
            changes["reason"] = reason
        if reason_category is not None:
            changes["reason_category"] = reason_category
        if notes is not None:
            changes["notes"] = notes
        if expires_at is not None:
            changes["expires_at"] = expires_at
        if not changes:
            return False
        sets = ", ".join(f"{col} = ?" for col in changes)
        n = await self._db.execute(
            f"UPDATE sanctions SET {sets}, edited_at = ?, edited_by = ? "
            "WHERE id = ?",
            (*changes.values(), utcnow_iso(), actor, sanction_id),
        )
        if n != 1:
            return False
        await self.add_history(
            sanction_id, action="edited", actor=actor,
            detail="; ".join(
                f"{col} → {str(val)[:120]}" for col, val in changes.items()
            ),
        )
        return True

    async def resolve_review(
        self, sanction_id: int, *, confirm: bool, by: str
    ) -> bool:
        """Settle an 'unverified' game-log import: Confirm makes it a real
        active sanction, Dismiss retires it (kept for the audit trail)."""
        if confirm:
            n = await self._db.execute(
                "UPDATE sanctions SET status = 'active' "
                "WHERE id = ? AND status = 'unverified'",
                (sanction_id,),
            )
        else:
            n = await self._db.execute(
                "UPDATE sanctions SET status = 'dismissed', revoked_at = ?, "
                "revoked_by = ? WHERE id = ? AND status = 'unverified'",
                (utcnow_iso(), by, sanction_id),
            )
        if n == 1:
            await self.add_history(
                sanction_id,
                action="approved" if confirm else "dismissed", actor=by,
            )
        return n == 1

    async def find_matching(
        self, *, mc_user_id: int | None, name: str | None,
        sanction_type: str, created_after_iso: str,
    ) -> aiosqlite.Row | None:
        """A recent same-type sanction for this member — the game-log
        import's duplicate guard (an admin who kicked in game AND recorded
        the sanction manually must not get a review for it)."""
        clauses, params = [], []
        if mc_user_id is not None:
            clauses.append("mc_user_id = ?")
            params.append(mc_user_id)
        if name:
            clauses.append("mc_username = ? COLLATE NOCASE")
            params.append(name)
        if not clauses:
            return None
        async with self._db.conn.execute(
            f"""
            SELECT * FROM sanctions
            WHERE sanction_type = ? AND status IN ('active', 'unverified')
              AND created_at >= ? AND ({' OR '.join(clauses)})
            ORDER BY id DESC LIMIT 1
            """,
            (sanction_type, created_after_iso, *params),
        ) as cur:
            return await cur.fetchone()

    async def revoke(
        self, sanction_id: int, *, revoked_by: str,
        detail: str | None = None,
    ) -> bool:
        n = await self._db.execute(
            "UPDATE sanctions SET status = 'revoked', revoked_at = ?, "
            "revoked_by = ? WHERE id = ? AND status = 'active'",
            (utcnow_iso(), revoked_by, sanction_id),
        )
        if n == 1:
            await self.add_history(
                sanction_id, action="revoked", actor=revoked_by, detail=detail,
            )
        return n == 1

    async def void(self, sanction_id: int, *, by: str, detail: str) -> bool:
        """Retire an active record whose action never happened (the game
        refused it). 'dismissed', so nothing treats it as carried out."""
        n = await self._db.execute(
            "UPDATE sanctions SET status = 'dismissed', revoked_at = ?, "
            "revoked_by = ? WHERE id = ? AND status = 'active'",
            (utcnow_iso(), by, sanction_id),
        )
        if n == 1:
            await self.add_history(
                sanction_id, action="dismissed", actor=by, detail=detail,
            )
        return n == 1

    async def expire_due_mutes(self, now_iso: str) -> list[aiosqlite.Row]:
        """Book the active→expired transition for timed mutes whose
        expiry passed. The GAME lifts a timed chat ban itself — this is
        register bookkeeping only, no game request is involved."""
        async with self._db.conn.execute(
            "SELECT * FROM sanctions WHERE status = 'active' "
            "AND sanction_type LIKE 'Mute%' AND expires_at IS NOT NULL "
            "AND expires_at <= ?",
            (now_iso,),
        ) as cur:
            rows = list(await cur.fetchall())
        for row in rows:
            await self._db.execute(
                "UPDATE sanctions SET status = 'expired' "
                "WHERE id = ? AND status = 'active'",
                (row["id"],),
            )
            await self.add_history(
                row["id"], action="expired", actor="FRA Bot",
                detail="timed mute ran out (the game lifts the chat ban itself)",
            )
        return rows

    async def offense_count(
        self, *, mc_user_id: int | None = None,
        discord_user_id: int | None = None, name: str | None = None,
    ) -> int:
        """The member's CoC offense position (see ``_COUNTABLE_WHERE``).
        No expiry — per CoC section 5 older offenses keep counting;
        leniency is expressed through revoke/dismiss."""
        return len(await self.countable_offenses(
            mc_user_id=mc_user_id, discord_user_id=discord_user_id, name=name,
        ))

    async def countable_offenses(
        self, *, mc_user_id: int | None = None,
        discord_user_id: int | None = None, name: str | None = None,
    ) -> list[aiosqlite.Row]:
        rows = await self.for_member(
            mc_user_id=mc_user_id, discord_user_id=discord_user_id,
            name=name, limit=500,
        )
        return self._one_per_incident(
            [r for r in rows if self._is_countable(r)]
        )

    @staticmethod
    def _one_per_incident(rows: list) -> list:
        """A record about the same incident as another COUNTING record adds
        no offense. Revoke that other one and this one counts again."""
        counting = {r["id"] for r in rows}
        return [r for r in rows if r["same_incident_as"] not in counting]

    @staticmethod
    def _is_countable(row) -> bool:
        # Python mirror of _COUNTABLE_WHERE (and of
        # sanction_rules.is_countable_offense) — keep all three in sync.
        if row["status"] not in ("active", "expired"):
            return False
        if (row["source"] or "manual") in ("tax", "escalation"):
            return False
        if (
            row["source"] == "dossier"
            and row["sanction_type"] == "Warning - Verbal warning"
        ):
            return False
        return str(row["sanction_type"] or "").startswith(("Warning", "Mute"))

    async def all_countable(self) -> list[aiosqlite.Row]:
        """Every ladder-advancing record — the escalation engine groups
        these per member in Python (identities are OR-matched, which SQL
        GROUP BY can't express)."""
        async with self._db.conn.execute(
            f"SELECT * FROM sanctions WHERE {self._COUNTABLE_WHERE} "
            "ORDER BY id ASC"
        ) as cur:
            return self._one_per_incident(list(await cur.fetchall()))

    async def recent_own_mute(
        self, *, mc_user_id: int | None, name: str | None, since_iso: str,
    ) -> aiosqlite.Row | None:
        """A bot-issued mute for this member since ``since_iso`` — the
        game-log review's skip: our own chat ban appearing in the log
        needs no human review (mirror of the tax-kick skip)."""
        clauses, params = [], []
        if mc_user_id is not None:
            clauses.append("mc_user_id = ?")
            params.append(mc_user_id)
        if name:
            clauses.append("mc_username = ? COLLATE NOCASE")
            params.append(name)
        if not clauses:
            return None
        async with self._db.conn.execute(
            f"""
            SELECT * FROM sanctions
            WHERE sanction_type LIKE 'Mute%' AND source != 'game_log'
              AND status != 'dismissed' AND created_at >= ?
              AND ({' OR '.join(clauses)})
            ORDER BY id DESC LIMIT 1
            """,
            (since_iso, *params),
        ) as cur:
            return await cur.fetchone()

    async def open_tax_warnings(
        self, *, mc_user_id: int | None, name: str | None,
    ) -> list[aiosqlite.Row]:
        """Active tax-mirrored warnings for a member (Kick rows excluded)
        — revoked when the member fixes their donation."""
        clauses, params = [], []
        if mc_user_id is not None:
            clauses.append("mc_user_id = ?")
            params.append(mc_user_id)
        if name:
            clauses.append("mc_username = ? COLLATE NOCASE")
            params.append(name)
        if not clauses:
            return []
        async with self._db.conn.execute(
            f"""
            SELECT * FROM sanctions
            WHERE source = 'tax' AND status = 'active'
              AND sanction_type LIKE 'Warning%' AND ({' OR '.join(clauses)})
            ORDER BY id ASC
            """,
            params,
        ) as cur:
            return list(await cur.fetchall())

    async def for_member(
        self, *, mc_user_id: int | None = None,
        discord_user_id: int | None = None, name: str | None = None,
        limit: int = 25,
    ) -> list[aiosqlite.Row]:
        """A member's sanctions, newest first — matched on any known handle."""
        clauses, params = [], []
        if mc_user_id is not None:
            clauses.append("mc_user_id = ?")
            params.append(mc_user_id)
        if discord_user_id is not None:
            clauses.append("discord_user_id = ?")
            params.append(discord_user_id)
        if name:
            clauses.append("mc_username = ? COLLATE NOCASE")
            params.append(name)
        if not clauses:
            return []
        async with self._db.conn.execute(
            f"SELECT * FROM sanctions WHERE {' OR '.join(clauses)} "
            "ORDER BY id DESC LIMIT ?",
            (*params, limit),
        ) as cur:
            return list(await cur.fetchall())

    async def recent(self, limit: int = 15) -> list[aiosqlite.Row]:
        async with self._db.conn.execute(
            "SELECT * FROM sanctions ORDER BY id DESC LIMIT ?", (limit,)
        ) as cur:
            return list(await cur.fetchall())

    async def official_warning_count(
        self, *, mc_user_id: int | None = None,
        discord_user_id: int | None = None, name: str | None = None,
    ) -> int:
        """ACTIVE official warnings for a member (the escalation counter)."""
        rows = await self.for_member(
            mc_user_id=mc_user_id, discord_user_id=discord_user_id,
            name=name, limit=100,
        )
        return sum(
            1 for r in rows
            if r["status"] == "active"
            and r["sanction_type"] in self.OFFICIAL_WARNINGS
        )

    async def stats(self) -> list[aiosqlite.Row]:
        """Counts per (sanction_type, status)."""
        async with self._db.conn.execute(
            "SELECT sanction_type, status, COUNT(*) AS n FROM sanctions "
            "GROUP BY sanction_type, status ORDER BY n DESC"
        ) as cur:
            return list(await cur.fetchall())

    async def status_summary(self) -> dict[str, int]:
        async with self._db.conn.execute(
            "SELECT status, COUNT(*) AS n FROM sanctions GROUP BY status"
        ) as cur:
            return {row["status"]: row["n"] for row in await cur.fetchall()}

    async def issued_between(
        self, start_iso: str | None, end_iso: str,
    ) -> list[aiosqlite.Row]:
        """Records created in [start, end) — the sanctions report's input."""
        if start_iso is None:
            sql = "SELECT * FROM sanctions WHERE created_at < ? ORDER BY id ASC"
            params: tuple = (end_iso,)
        else:
            sql = ("SELECT * FROM sanctions WHERE created_at >= ? "
                   "AND created_at < ? ORDER BY id ASC")
            params = (start_iso, end_iso)
        async with self._db.conn.execute(sql, params) as cur:
            return list(await cur.fetchall())

    async def filtered(
        self, *, status: str | None = None, sanction_type: str | None = None,
        source: str | None = None, member: str | None = None,
        limit: int = 300,
    ) -> list[aiosqlite.Row]:
        """The web console's list query. ``status`` filters on the STORED
        status — the caller derives 'expired' display via
        ``effective_status`` (the sweep stores the transition, so stored
        and derived only diverge for minutes)."""
        clauses, params = [], []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if sanction_type:
            clauses.append("sanction_type = ?")
            params.append(sanction_type)
        if source:
            clauses.append("source = ?")
            params.append(source)
        if member:
            clauses.append(
                "(mc_username LIKE ? COLLATE NOCASE OR mc_user_id = ?)"
            )
            params.append(f"%{member}%")
            params.append(int(member) if member.isdigit() else -1)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        async with self._db.conn.execute(
            f"SELECT * FROM sanctions {where} ORDER BY id DESC LIMIT ?",
            (*params, limit),
        ) as cur:
            return list(await cur.fetchall())

    async def admin_leaderboard(self, limit: int = 5) -> list[aiosqlite.Row]:
        """Who records the most sanctions — human sources only (imports
        and automation would drown the humans)."""
        async with self._db.conn.execute(
            "SELECT admin_name, COUNT(*) AS n FROM sanctions "
            "WHERE source IN ('manual', 'panel', 'web') "
            "GROUP BY admin_name ORDER BY n DESC, admin_name ASC LIMIT ?",
            (limit,),
        ) as cur:
            return list(await cur.fetchall())

    async def member_leaderboard(self, limit: int = 5) -> list[aiosqlite.Row]:
        """Most-sanctioned members (active/expired records only)."""
        async with self._db.conn.execute(
            "SELECT MAX(mc_username) AS name, COUNT(*) AS n FROM sanctions "
            "WHERE status IN ('active', 'expired') AND mc_username IS NOT NULL "
            "GROUP BY lower(mc_username) ORDER BY n DESC, name ASC LIMIT ?",
            (limit,),
        ) as cur:
            return list(await cur.fetchall())


class TaxWarningsRepo:
    """Per-member tax (alliance donation) warning state for the automated
    5%-donation warning system."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def get(self, mc_user_id: int) -> aiosqlite.Row | None:
        async with self._db.conn.execute(
            "SELECT * FROM tax_warnings WHERE mc_user_id = ?", (mc_user_id,)
        ) as cur:
            return await cur.fetchone()

    async def all_open(self) -> list[aiosqlite.Row]:
        """Members with an unresolved warning trail (count > 0, not kicked)."""
        async with self._db.conn.execute(
            "SELECT * FROM tax_warnings WHERE warning_count > 0 "
            "AND kicked_at IS NULL"
        ) as cur:
            return list(await cur.fetchall())

    async def record_warning(
        self, mc_user_id: int, username: str, *, count: int
    ) -> None:
        now = utcnow_iso()
        await self._db.execute(
            "INSERT INTO tax_warnings (mc_user_id, username, warning_count, "
            "last_warning_at, resolved_at, updated_at) VALUES (?, ?, ?, ?, NULL, ?) "
            "ON CONFLICT(mc_user_id) DO UPDATE SET username = excluded.username, "
            "warning_count = excluded.warning_count, "
            "last_warning_at = excluded.last_warning_at, "
            "resolved_at = NULL, updated_at = excluded.updated_at",
            (mc_user_id, username, count, now, now),
        )

    async def mark_resolved(self, mc_user_id: int) -> None:
        """The member fixed their donation: warnings reset so they stop
        immediately, and a later dip starts over at warning 1 (a fresh
        friendly reminder — the old gap doesn't apply to a new dip)."""
        now = utcnow_iso()
        await self._db.execute(
            "UPDATE tax_warnings SET warning_count = 0, last_warning_at = NULL, "
            "kick_flagged_at = NULL, resolved_at = ?, updated_at = ? "
            "WHERE mc_user_id = ?",
            (now, now, mc_user_id),
        )

    async def mark_kick_flagged(self, mc_user_id: int) -> None:
        now = utcnow_iso()
        await self._db.execute(
            "UPDATE tax_warnings SET kick_flagged_at = ?, updated_at = ? "
            "WHERE mc_user_id = ?",
            (now, now, mc_user_id),
        )

    async def mark_kicked(self, mc_user_id: int) -> None:
        now = utcnow_iso()
        await self._db.execute(
            "UPDATE tax_warnings SET kicked_at = ?, updated_at = ? "
            "WHERE mc_user_id = ?",
            (now, now, mc_user_id),
        )

    async def kicked_rows(self) -> list[aiosqlite.Row]:
        """Trails whose member was (claimed) kicked — the roster
        verification re-checks these until the member is really gone."""
        async with self._db.conn.execute(
            "SELECT * FROM tax_warnings WHERE kicked_at IS NOT NULL"
        ) as cur:
            return list(await cur.fetchall())

    async def mark_kick_failed(self, mc_user_id: int) -> None:
        """Reopen a trail whose kick did not stick (the member is still on
        the roster): the kick-due stage re-arms; the warning count stays."""
        await self._db.execute(
            "UPDATE tax_warnings SET kicked_at = NULL, updated_at = ? "
            "WHERE mc_user_id = ?",
            (utcnow_iso(), mc_user_id),
        )

    async def clear(self, mc_user_id: int) -> None:
        """Forget a member entirely (left the alliance)."""
        await self._db.execute(
            "DELETE FROM tax_warnings WHERE mc_user_id = ?", (mc_user_id,)
        )

    async def reset_all(self) -> int:
        """Wipe every warning trail (admin reset). Returns rows removed."""
        return await self._db.execute("DELETE FROM tax_warnings")

    async def reset_by_username(self, username: str) -> int:
        """Wipe one member's warning trail by (case-insensitive) name."""
        return await self._db.execute(
            "DELETE FROM tax_warnings WHERE lower(username) = lower(?)",
            (username,),
        )


class MissionsForumRepo:
    """mission_key → forum-thread mapping for the missions-database forum.

    The primary key is what guarantees no mission is ever posted twice;
    ``content_hash`` (raw einsaetze.json data + format version) decides
    whether an existing post needs an in-place edit."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def get(self, mission_key: str) -> aiosqlite.Row | None:
        async with self._db.conn.execute(
            "SELECT * FROM missions_forum_posts WHERE mission_key = ?",
            (mission_key,),
        ) as cur:
            return await cur.fetchone()

    async def count(self) -> int:
        async with self._db.conn.execute(
            "SELECT COUNT(*) AS n FROM missions_forum_posts"
        ) as cur:
            row = await cur.fetchone()
        return int(row["n"]) if row else 0

    async def all(self) -> list[aiosqlite.Row]:
        async with self._db.conn.execute(
            "SELECT * FROM missions_forum_posts"
        ) as cur:
            return list(await cur.fetchall())

    async def record(
        self,
        mission_key: str,
        thread_id: int,
        content_hash: str,
        name: str,
        data_hash: str | None = None,
    ) -> None:
        now = utcnow_iso()
        await self._db.execute(
            "INSERT INTO missions_forum_posts (mission_key, thread_id, name, "
            "content_hash, data_hash, posted_at, updated_at, last_seen_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(mission_key) DO UPDATE SET "
            "thread_id = excluded.thread_id, name = excluded.name, "
            "content_hash = excluded.content_hash, "
            "data_hash = excluded.data_hash, "
            "updated_at = excluded.updated_at, last_seen_at = excluded.last_seen_at",
            (mission_key, thread_id, name, content_hash, data_hash, now, now, now),
        )

    async def touch_seen(self, mission_keys: list[str]) -> None:
        """Mark keys as still present in the JSON (bulk, no content change).

        Serialized via the DB transaction lock: a bare executemany+commit on
        the shared connection could commit another coroutine's transaction
        half-way through."""
        if not mission_keys:
            return
        now = utcnow_iso()
        async with self._db.transaction() as conn:
            await conn.executemany(
                "UPDATE missions_forum_posts SET last_seen_at = ? WHERE mission_key = ?",
                [(now, key) for key in mission_keys],
            )

    async def delete(self, mission_key: str) -> None:
        """Forget a mapping (e.g. its thread was deleted by hand)."""
        await self._db.execute(
            "DELETE FROM missions_forum_posts WHERE mission_key = ?",
            (mission_key,),
        )


class VehiclesForumRepo:
    """vehicle_key → forum-thread mapping for the vehicles-database forum.

    Same shape as :class:`MissionsForumRepo`: the primary key guarantees no
    vehicle is posted twice; ``content_hash`` (LSSM data + format version)
    decides whether an existing post needs an in-place edit, ``data_hash``
    (raw data only) whether that edit is a real game-side change worth a note."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def get(self, vehicle_key: str) -> aiosqlite.Row | None:
        async with self._db.conn.execute(
            "SELECT * FROM vehicles_forum_posts WHERE vehicle_key = ?",
            (vehicle_key,),
        ) as cur:
            return await cur.fetchone()

    async def count(self) -> int:
        async with self._db.conn.execute(
            "SELECT COUNT(*) AS n FROM vehicles_forum_posts"
        ) as cur:
            row = await cur.fetchone()
        return int(row["n"]) if row else 0

    async def all(self) -> list[aiosqlite.Row]:
        async with self._db.conn.execute(
            "SELECT * FROM vehicles_forum_posts"
        ) as cur:
            return list(await cur.fetchall())

    async def record(
        self,
        vehicle_key: str,
        thread_id: int,
        content_hash: str,
        name: str,
        data_hash: str | None = None,
    ) -> None:
        now = utcnow_iso()
        await self._db.execute(
            "INSERT INTO vehicles_forum_posts (vehicle_key, thread_id, name, "
            "content_hash, data_hash, posted_at, updated_at, last_seen_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(vehicle_key) DO UPDATE SET "
            "thread_id = excluded.thread_id, name = excluded.name, "
            "content_hash = excluded.content_hash, "
            "data_hash = excluded.data_hash, "
            "updated_at = excluded.updated_at, last_seen_at = excluded.last_seen_at",
            (vehicle_key, thread_id, name, content_hash, data_hash, now, now, now),
        )

    async def touch_seen(self, vehicle_keys: list[str]) -> None:
        """Mark keys as still present in the catalog (bulk, no content change).

        Serialized via the DB transaction lock — see
        :meth:`MissionsForumRepo.touch_seen`."""
        if not vehicle_keys:
            return
        now = utcnow_iso()
        async with self._db.transaction() as conn:
            await conn.executemany(
                "UPDATE vehicles_forum_posts SET last_seen_at = ? WHERE vehicle_key = ?",
                [(now, key) for key in vehicle_keys],
            )

    async def delete(self, vehicle_key: str) -> None:
        """Forget a mapping (e.g. its thread was deleted by hand)."""
        await self._db.execute(
            "DELETE FROM vehicles_forum_posts WHERE vehicle_key = ?",
            (vehicle_key,),
        )


class DmSystemRepo:
    """In-game system messages already posted to the system-message
    channel. Their ids are a separate namespace from
    ``dm_conversations.conversation_id`` (hence an own table)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def seen(self, system_id: str) -> bool:
        return await self.get(system_id) is not None

    async def get(self, system_id: str) -> aiosqlite.Row | None:
        async with self._db.conn.execute(
            "SELECT * FROM dm_system_messages WHERE system_id = ?",
            (str(system_id),),
        ) as cur:
            return await cur.fetchone()

    async def record(self, system_id: str, *, subject: str | None) -> None:
        now = utcnow_iso()
        await self._db.execute(
            "INSERT INTO dm_system_messages (system_id, subject, posted_at, "
            "created_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(system_id) DO UPDATE SET subject = excluded.subject, "
            "posted_at = excluded.posted_at",
            (str(system_id), subject, now, now),
        )

    async def count(self) -> int:
        async with self._db.conn.execute(
            "SELECT COUNT(*) AS n FROM dm_system_messages"
        ) as cur:
            return (await cur.fetchone())["n"]


class DmMirrorRepo:
    """conversation_id → forum-thread mapping for the in-game DM mirror,
    plus the per-conversation progress marker (newest mirrored message
    timestamp) that keeps rescans duplicate-free."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def get(self, conversation_id: str) -> aiosqlite.Row | None:
        async with self._db.conn.execute(
            "SELECT * FROM dm_conversations WHERE conversation_id = ?",
            (str(conversation_id),),
        ) as cur:
            return await cur.fetchone()

    async def by_thread(self, thread_id: int) -> aiosqlite.Row | None:
        async with self._db.conn.execute(
            "SELECT * FROM dm_conversations WHERE thread_id = ?", (thread_id,)
        ) as cur:
            return await cur.fetchone()

    async def count(self) -> int:
        async with self._db.conn.execute(
            "SELECT COUNT(*) AS n FROM dm_conversations"
        ) as cur:
            row = await cur.fetchone()
        return int(row["n"]) if row else 0

    async def record(
        self,
        conversation_id: str,
        *,
        username: str,
        subject: str,
        thread_id: int | None,
        last_activity: str | None,
        mirrored_count: int,
    ) -> None:
        now = utcnow_iso()
        await self._db.execute(
            "INSERT INTO dm_conversations (conversation_id, username, subject, "
            "thread_id, mirrored_count, last_activity, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(conversation_id) DO UPDATE SET "
            "username = excluded.username, subject = excluded.subject, "
            "thread_id = excluded.thread_id, "
            "mirrored_count = excluded.mirrored_count, "
            "last_activity = excluded.last_activity, "
            "updated_at = excluded.updated_at",
            (
                str(conversation_id), username, subject, thread_id,
                mirrored_count, last_activity, now, now,
            ),
        )


def game_period_keys(now_utc: dt.datetime | None = None) -> tuple[str, str]:
    """(daily, monthly) period keys for the current game day — the game
    resets its income lists at midnight UTC."""
    from ..reporting.period import GAME_TZ

    now_utc = now_utc or dt.datetime.now(dt.timezone.utc)
    game = now_utc.astimezone(GAME_TZ)
    return game.strftime("%Y-%m-%d"), game.strftime("%Y-%m")
