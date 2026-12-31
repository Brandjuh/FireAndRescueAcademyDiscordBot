"""The member desk behind ``/dossier``: find anyone, then act on them.

Runs NEXT TO the existing ``/member`` console and sanction commands (the
alliance admin wants to try it before anything is replaced), on the same
register. What is different here, by the admin's decision:

* a **Kick/Ban really removes the member** — and is only recorded when
  the game accepted it. The roster then has to prove it, because the kick
  route answers 200 even when the game silently refuses;
* a **mute the game rejected is not left standing** as a sanction;
* **verbal warnings are on file but never count** towards removal.

Everything recorded here carries ``source='dossier'``. Discord-free, so
the rules are testable; the cog owns buttons and confirmations.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass

from ..config import Config
from ..core.admin_alerts import ActionLine
from ..db.database import Database, utcnow_iso
from ..db.repos import LinksRepo, MembersRepo, SanctionsRepo, StateRepo
from ..mc.kick import kick_alliance_member
from .dossier import Dossier, DossierService
from .sanction_rules import (
    VERBAL_WARNING,
    effective_status,
    is_countable_offense,
)
from .tax_warnings import KICK_VERIFY_MARGIN_HOURS, KICK_VERIFY_MIN_HOURS

log = logging.getLogger(__name__)

SOURCE = "dossier"
#: Discord select menus hold 25 options.
MAX_MATCHES = 25
_VERIFY_KEY = "dossier_kick_verify:"
#: A warning and a mute this close together may be about one incident.
INCIDENT_HOURS = 24.0
#: SanctionService's note when the game accepted the chat ban / refused it.
_MUTE_SET = "in-game chat ban set"
_MUTE_FAILED = "FAILED"


@dataclass
class Person:
    """Somebody we can show: known in the game, on Discord, or both."""
    name: str
    mc_user_id: int | None = None
    discord_id: int | None = None
    is_active: bool = False          # currently in the alliance
    score: float = 0.0


@dataclass
class Standing:
    counting: int = 0                # offenses that count towards removal
    verbal: int = 0                  # on file, never counted
    donation: int = 0                # open donation (tax) warnings
    total: int = 0
    latest: str | None = None
    ban: str | None = None           # the open ban, if any


@dataclass
class Outcome:
    ok: bool
    message: str
    sanction_id: int | None = None
    expires_at: str | None = None
    mute_note: str | None = None


def _hours_since(iso: str | None, now: dt.datetime) -> float | None:
    try:
        then = dt.datetime.fromisoformat(iso) if iso else None
    except ValueError:
        return None
    if then is None:
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=dt.timezone.utc)
    return (now - then).total_seconds() / 3600.0


class MemberDeskService:
    def __init__(self, cfg: Config, client, db: Database, sanctions) -> None:
        self.cfg = cfg
        self.client = client
        self.sanctions = sanctions   # SanctionService: records, real mutes
        self.repo = SanctionsRepo(db)
        self.links = LinksRepo(db)
        self.members = MembersRepo(db)
        self.state = StateRepo(db)
        self.dossiers = DossierService(db)
        self._removing: set[int] = set()

    # -- finding people ----------------------------------------------------

    async def _person(self, mc_user_id: int, score: float) -> Person | None:
        row = await self.members.get(int(mc_user_id))
        if row is None:
            return None
        link = await self.links.get_by_mc(int(mc_user_id))
        linked = link is not None and link["status"] == "approved"
        return Person(
            name=row["name"], mc_user_id=int(mc_user_id),
            discord_id=int(link["discord_id"]) if linked else None,
            is_active=bool(row["is_active"]), score=score,
        )

    async def _discord_person(
        self, discord_id: int, name: str, score: float,
    ) -> Person:
        """A Discord account, joined to its game account when verified."""
        mc_user_id = await self.dossiers.resolve_discord(discord_id)
        if mc_user_id is not None:
            person = await self._person(mc_user_id, score)
            if person is not None:
                return person
        return Person(
            name=name, mc_user_id=mc_user_id, discord_id=discord_id,
            score=score,
        )

    async def find(self, query: str, guild_members=()) -> list[Person]:
        """Match on Discord id, Discord name, in-game id or in-game name.

        ``guild_members`` are the server's members (id, name, global_name,
        display_name). Best matches first; one entry per person. Exact
        matches shut out partial ones."""
        query = (query or "").strip()
        if query.startswith("<@") and query.endswith(">"):
            query = query.strip("<@!&>")
        query = query.removeprefix("@").strip()
        if not query:
            return []
        wanted = query.casefold()
        found: list[Person] = []
        for hit in await self.dossiers.search(query):
            person = await self._person(hit.mc_user_id, hit.score)
            if person is not None:
                found.append(person)
        in_guild = False
        for member in guild_members:
            names = {
                str(n).casefold()
                for n in (
                    getattr(member, "name", None),
                    getattr(member, "global_name", None),
                    getattr(member, "display_name", None),
                ) if n
            }
            if query == str(member.id):
                score = 1.0
                in_guild = True
            elif wanted in names:
                score = 1.0
            elif any(wanted in n for n in names):
                score = 0.8
            else:
                continue
            found.append(await self._discord_person(
                int(member.id), str(member.display_name), score,
            ))
        if query.isdigit() and not in_guild:
            # Linked, but no longer on the Discord server.
            mc_user_id = await self.dossiers.resolve_discord(int(query))
            if mc_user_id is not None:
                person = await self._person(mc_user_id, 1.0)
                if person is not None:
                    found.append(person)

        best: dict[tuple, Person] = {}
        for person in found:
            key = (
                ("mc", person.mc_user_id) if person.mc_user_id is not None
                else ("dc", person.discord_id)
            )
            if key not in best or best[key].score < person.score:
                best[key] = person
        people = sorted(
            best.values(),
            key=lambda p: (-p.score, not p.is_active, p.name.casefold()),
        )
        if people and people[0].score >= 1.0:
            people = [p for p in people if p.score >= 1.0]
        return people[:MAX_MATCHES]

    async def refresh(self, person: Person) -> Person:
        """The same person with today's name, link and alliance status."""
        if person.mc_user_id is not None:
            return await self._person(person.mc_user_id, 1.0) or person
        return await self._discord_person(
            int(person.discord_id), person.name, 1.0,
        )

    async def dossier(self, person: Person) -> Dossier | None:
        if person.mc_user_id is None:
            return None
        return await self.dossiers.build(person.mc_user_id)

    # -- the register ------------------------------------------------------

    async def records(self, person: Person, limit: int = 100) -> list:
        return await self.repo.for_member(
            mc_user_id=person.mc_user_id, discord_user_id=person.discord_id,
            name=person.name if person.mc_user_id is not None else None,
            limit=limit,
        )

    async def standing(self, person: Person) -> Standing:
        rows = await self.records(person, limit=500)
        out = Standing(
            total=len(rows), counting=len(await self._counting(person)))
        for row in rows:
            status = effective_status(row)
            if (
                row["sanction_type"] == "Ban" and out.ban is None
                and status in ("active", "unverified")
            ):
                out.ban = (
                    f"Banned on {row['created_at'][:10]} (#{row['id']}"
                    + (", from the game log, not verified yet)"
                       if status == "unverified" else ")")
                )
            if row["sanction_type"] == VERBAL_WARNING:
                out.verbal += status == "active"
            elif (
                row["source"] == "tax" and status == "active"
                and str(row["sanction_type"]).startswith("Warning")
            ):
                out.donation += 1
        if rows:
            latest = rows[0]
            out.latest = (
                f"#{latest['id']} {latest['sanction_type']} "
                f"({latest['created_at'][:10]}, {effective_status(latest)})"
            )
        return out

    async def _counting(self, person: Person) -> list:
        """The offenses that count, newest first. Verbal warnings from the
        existing commands still count over there, never here."""
        rows = [
            r for r in await self.records(person, limit=500)
            if is_countable_offense(r) and r["sanction_type"] != VERBAL_WARNING
        ]
        return self.repo._one_per_incident(rows)

    async def incident_candidate(self, person: Person, action: str):
        """The recent record a new warning/mute may belong with: a mute
        for a warning and the other way round, not yet paired up."""
        other = {"warn": "Mute", "mute": "Warning"}.get(action)
        if other is None:
            return None
        now = dt.datetime.now(dt.timezone.utc)
        rows = await self._counting(person)
        paired = {
            r["same_incident_as"] for r in await self.records(person, 500)
            if is_countable_offense(r)
        }
        for row in rows:
            age = _hours_since(row["created_at"], now)
            if (
                str(row["sanction_type"]).startswith(other)
                and row["id"] not in paired
                and age is not None and age <= INCIDENT_HOURS
            ):
                return row
        return None

    # -- acting ------------------------------------------------------------

    @property
    def dry_run(self) -> bool:
        return bool(self.cfg.automation.dry_run)

    @property
    def mutes_are_real(self) -> bool:
        return bool(self.cfg.automation.sanctions.mute_execution_enabled)

    def blocked(self, person: Person, action: str) -> str | None:
        """Why this action can't be taken on this person, or None."""
        if action == "warn":
            return None
        if person.mc_user_id is None:
            return (
                f"{person.name} has no verified MissionChief account, so "
                f"the bot can't {action} them in the game."
            )
        if action in ("mute", "kick") and not person.is_active:
            return f"{person.name} is not in the alliance."
        return None

    async def _record(
        self, person: Person, sanction_type: str, reason: str, *,
        rule_code: str | None, notes: str | None, admin_id: int,
        admin_name: str, same_incident_as: int | None = None,
    ) -> dict:
        return await self.sanctions.issue(
            mc_user_id=person.mc_user_id, mc_username=person.name,
            discord_user_id=person.discord_id, admin_discord_id=admin_id,
            admin_name=admin_name, sanction_type=sanction_type,
            reason=reason, reason_category=rule_code, notes=notes,
            source=SOURCE, same_incident_as=same_incident_as,
        )

    async def _notify(
        self, person: Person, sanction_type: str, reason: str,
    ) -> None:
        notify = self.sanctions.notify_member
        if notify is None:
            return
        try:
            # Without a game account there is nobody to PM: a player who
            # happens to share the Discord name must not get this.
            name = person.name if person.mc_user_id is not None else None
            await notify(person.discord_id, name, sanction_type, reason)
        except Exception:  # noqa: BLE001 — a message must never block the action
            log.exception("dossier: could not notify %s", person.name)

    async def warn(
        self, person: Person, sanction_type: str, reason: str, *,
        rule_code: str | None = None, notes: str | None = None,
        admin_id: int, admin_name: str, same_incident_as: int | None = None,
    ) -> Outcome:
        if not sanction_type.startswith("Warning"):
            return Outcome(False, "⚠️ That is not a warning type.")
        result = await self._record(
            person, sanction_type, reason, rule_code=rule_code, notes=notes,
            admin_id=admin_id, admin_name=admin_name,
            same_incident_as=same_incident_as,
        )
        await self._notify(person, sanction_type, reason)
        return Outcome(
            True, f"✅ {sanction_type} recorded for **{person.name}**.",
            result["sanction_id"],
        )

    async def mute(
        self, person: Person, sanction_type: str, reason: str, *,
        rule_code: str | None = None, notes: str | None = None,
        admin_id: int, admin_name: str, same_incident_as: int | None = None,
    ) -> Outcome:
        if not sanction_type.startswith("Mute"):
            return Outcome(False, "⚠️ That is not a mute type.")
        person = await self.refresh(person)
        why = self.blocked(person, "mute")
        if why:
            return Outcome(False, f"⚠️ {why}")
        if self.dry_run:
            return Outcome(False, (
                f"📝 Dry-run is on: **{person.name}** was NOT muted and "
                "nothing was recorded."
            ))
        result = await self._record(
            person, sanction_type, reason, rule_code=rule_code, notes=notes,
            admin_id=admin_id, admin_name=admin_name,
            same_incident_as=same_incident_as,
        )
        sanction_id, note = result["sanction_id"], result["mute_note"] or ""
        if _MUTE_FAILED in note:
            # Not 'revoked': the game-log review reads any other status as
            # "the bot muted them itself" and would then skip the mute an
            # admin sets by hand after this failure.
            await self.repo.void(
                sanction_id, by="FRA Bot", detail="the game refused the mute",
            )
            return Outcome(False, (
                f"⚠️ **{person.name}** was NOT muted — {note}. Sanction "
                f"#{sanction_id} was dismissed and does not count."
            ))
        if not note.startswith(_MUTE_SET):
            return Outcome(
                True,
                f"🟠 {sanction_type} recorded for **{person.name}**, but "
                f"**not set in the game**: {note}. The member was not "
                "messaged.",
                sanction_id, result["expires_at"], note,
            )
        await self._notify(person, sanction_type, reason)
        return Outcome(
            True, f"🔇 **{person.name}** muted ({sanction_type}).",
            sanction_id, result["expires_at"], note,
        )

    async def remove(
        self, person: Person, sanction_type: str, reason: str, *,
        rule_code: str | None = None, notes: str | None = None,
        admin_id: int, admin_name: str,
    ) -> Outcome:
        """Kick or ban: out of the alliance first, then on record."""
        if sanction_type not in ("Kick", "Ban"):
            return Outcome(False, "⚠️ That is not a kick or ban.")
        person = await self.refresh(person)
        why = self.blocked(person, sanction_type.lower())
        if why:
            return Outcome(False, f"⚠️ {why}")
        if self.dry_run:
            return Outcome(False, (
                f"📝 Dry-run is on: **{person.name}** was NOT removed and "
                "nothing was recorded."
            ))
        mc_user_id = int(person.mc_user_id)
        if mc_user_id in self._removing:
            return Outcome(False, (
                f"⏳ **{person.name}** is already being removed."
            ))
        self._removing.add(mc_user_id)
        try:
            return await self._remove(
                person, mc_user_id, sanction_type, reason,
                rule_code=rule_code, notes=notes, admin_id=admin_id,
                admin_name=admin_name,
            )
        finally:
            self._removing.discard(mc_user_id)

    async def _remove(
        self, person: Person, mc_user_id: int, sanction_type: str,
        reason: str, *, rule_code, notes, admin_id, admin_name,
    ) -> Outcome:
        pending = await self._pending_removal(person)
        if pending is not None:
            return Outcome(False, (
                f"⏳ **{person.name}** was already removed (sanction "
                f"#{pending}); waiting for the member list to confirm it."
            ))
        if any(
            r["sanction_type"] == "Ban" and r["status"] == "active"
            for r in await self.records(person)
        ) and not person.is_active:
            return Outcome(False, f"⚠️ **{person.name}** is already banned.")
        detail = "already outside the alliance"
        if person.is_active:
            # The message goes FIRST: the in-game fallback resolves the
            # recipient on the roster, which a kicked member drops off.
            await self._notify(person, sanction_type, reason)
            ok, detail = await kick_alliance_member(self.client, mc_user_id)
            if not ok:
                return Outcome(False, (
                    f"⚠️ **{person.name}** was NOT removed — {detail}. "
                    "Nothing was recorded, but the member may already have "
                    "received the message about it."
                ))
        execution = f"Removal by the bot: {detail}."
        result = await self._record(
            person, sanction_type, reason, rule_code=rule_code,
            notes=f"{notes}\n{execution}" if notes else execution,
            admin_id=admin_id, admin_name=admin_name,
        )
        sanction_id = result["sanction_id"]
        if not person.is_active:
            return Outcome(True, (
                f"⛔ **{person.name}** banned. They had already left the "
                "alliance, so there was nobody to remove."
            ), sanction_id)
        await self.state.set(f"{_VERIFY_KEY}{sanction_id}", utcnow_iso())
        return Outcome(True, (
            f"👢 **{person.name}** removed from the alliance "
            f"({sanction_type}). The member list confirms this within a "
            "few hours; if they are still on it, I'll report that."
        ), sanction_id)

    async def _pending_removal(self, person: Person) -> int | None:
        for row in await self.records(person):
            if (
                row["source"] == SOURCE and row["status"] == "active"
                and await self.state.get(f"{_VERIFY_KEY}{row['id']}")
            ):
                return int(row["id"])
        return None

    # -- proof -------------------------------------------------------------

    async def sweep(self) -> list[str]:
        """Check removals against the roster; undo the ones that did not
        stick. Same margins as the donation auto-kick."""
        now = dt.datetime.now(dt.timezone.utc)
        lines: list[str] = []
        for key, since in await self.state.with_prefix(_VERIFY_KEY):
            sanction_id = int(key.removeprefix(_VERIFY_KEY))
            row = await self.repo.get(sanction_id)
            if row is None or row["status"] != "active":
                await self.state.delete(key)
                continue
            member = await self.members.get(int(row["mc_user_id"]))
            if member is None or not member["is_active"]:
                await self.state.delete(key)
                await self.repo.add_history(
                    sanction_id, action="verified", actor="FRA Bot",
                    detail="gone from the member list",
                )
                continue
            removed_h = _hours_since(since, now)
            seen_h = _hours_since(member["last_seen_at"], now)
            if removed_h is None or removed_h < KICK_VERIFY_MIN_HOURS:
                continue
            if seen_h is None or seen_h + KICK_VERIFY_MARGIN_HOURS >= removed_h:
                continue  # the roster has not been read since — no verdict
            await self.state.delete(key)
            await self.repo.revoke(
                sanction_id, revoked_by="FRA Bot",
                detail="did not stick — member still in the alliance",
            )
            lines.append(ActionLine(
                f"⚠️ **{row['mc_username']}** is still in the alliance "
                f"{removed_h:.1f}h after their {row['sanction_type'].lower()} "
                f"— sanction #{sanction_id} was revoked. Check the bot "
                "account's alliance rights."
            ))
        return lines
