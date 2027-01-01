"""One member's complete history as plain text (`/dossier` → Full history).

The tabs show the newest lines only; this is everything the bot has on
file, uncapped and unshortened. Nothing is scraped for it."""

from __future__ import annotations

import datetime as dt

from ..db.database import Database
from .sanction_rules import effective_status
from .timeline import build_timeline

RULE = "=" * 60


def _when(iso: str | None) -> str:
    """UTC, to the minute; a date-only value stays a date."""
    return (iso or "????-??-??")[:16].replace("T", " ")


def _section(title: str, lines: list[str]) -> list[str]:
    return ["", RULE, title, RULE, *(lines or ["Nothing on file."])]


def _flat(text) -> str:
    return " ".join(str(text or "").split())


async def _requests(db: Database, table: str, person) -> list:
    clauses, params = [], []
    if person.mc_user_id is not None:
        clauses += ["requester_mc_id = ?", "requester_name = ? COLLATE NOCASE"]
        params += [person.mc_user_id, person.name]
    if person.discord_id is not None and table == "scheduled_missions":
        clauses.append("discord_user_id = ?")
        params.append(person.discord_id)
    if not clauses:
        return []
    async with db.conn.execute(
        f"SELECT * FROM {table} WHERE {' OR '.join(clauses)} ORDER BY id DESC",
        params,
    ) as cur:
        return list(await cur.fetchall())


async def build_history_text(db: Database, desk, person) -> str:
    """``desk`` is the MemberDeskService, ``person`` what it found."""
    now = dt.datetime.now(dt.timezone.utc)
    dossier = await desk.dossier(person)
    standing = await desk.standing(person)

    lines = [
        f"FULL HISTORY - {person.name}",
        f"Made on {now:%Y-%m-%d %H:%M}. All times are UTC, newest first.",
        "Staff only: this includes internal notes.",
        "",
        f"In-game id:    {person.mc_user_id or 'not linked'}",
        f"Discord id:    {person.discord_id or 'not linked'}",
    ]
    if dossier is not None:
        rate = dossier.contribution_rate
        credits = dossier.earned_credits
        lines += [
            "Alliance:      " + (
                "member" if dossier.is_active
                else f"left on {_when(dossier.left_at)}"),
            f"Rank:          {dossier.role or '-'}",
            f"Member since:  {dossier.member_since or '-'}",
            f"First seen:    {_when(dossier.first_seen_at)}",
            f"Credits:       {f'{credits:,}' if credits is not None else '-'}",
            f"Contribution:  {f'{rate:g}%' if rate is not None else '-'}",
        ]
    lines += [
        f"Offenses:      {standing.counting} counting, "
        f"{standing.verbal} verbal, {standing.donation} open donation warnings",
    ]
    if standing.ban:
        lines.append(f"BANNED:        {standing.ban}")

    out: list[str] = []
    rows = await desk.records(person, limit=-1)
    for row in rows:
        out.append(
            f"#{row['id']}  {_when(row['created_at'])}  "
            f"{row['sanction_type']}  [{effective_status(row)}]")
        out.append(f"    Reason: {_flat(row['reason'])}")
        if row["notes"]:
            out.append(f"    Notes:  {_flat(row['notes'])}")
        out.append(f"    By:     {row['admin_name']} (via {row['source']})")
        if row["expires_at"]:
            out.append(f"    Until:  {_when(row['expires_at'])}")
        if row["same_incident_as"]:
            out.append(f"    Same incident as #{row['same_incident_as']}")
        for h in await desk.repo.history(row["id"]):
            if h["action"] == "created":
                continue
            out.append(
                f"    - {_when(h['created_at'])} {h['action']} by {h['actor']}"
                + (f": {_flat(h['detail'])}" if h["detail"] else ""))
    lines += _section(f"SANCTIONS ({len(rows)})", out)

    rows = await _requests(db, "automation_requests", person)
    lines += _section(f"TRAINING AND BUILDING REQUESTS ({len(rows)})", [
        f"#{r['id']}  {_when(r['created_at'])}  {r['kind']}  [{r['status']}]"
        + (f"  {_flat(r['status_detail'])}" if r["status_detail"] else "")
        for r in rows
    ])
    rows = await _requests(db, "scheduled_missions", person)
    lines += _section(f"MISSION AND EVENT REQUESTS ({len(rows)})", [
        f"#{r['id']}  {_when(r['created_at'])}  {r['kind']}  [{r['status']}]"
        f"  {_flat(r['address'] or r['location_text'] or 'no location')}"
        + (f"  ({_flat(r['status_detail'])})" if r["status_detail"] else "")
        for r in rows
    ])

    events = await build_timeline(
        db, mc_user_id=person.mc_user_id,
        name=person.name if person.mc_user_id is not None else None,
        discord_user_id=person.discord_id, full=True,
    )
    lines += _section(f"TIMELINE ({len(events)})", [
        f"{_when(e.at)}  {e.title}"
        + (f" - {_flat(e.detail).removeprefix(': ')}" if e.detail else "")
        for e in events
    ])
    return "\n".join(lines) + "\n"
