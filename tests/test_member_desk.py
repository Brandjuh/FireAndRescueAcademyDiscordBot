"""/dossier: finding people by either identity, removals that are real and
proven, mutes that don't lie, and the confirmation in front of them."""

import datetime as dt
from types import SimpleNamespace as NS

import discord
import pytest
import pytest_asyncio

from fra_bot.cogs import member_desk as ui
from fra_bot.db.database import Database, utcnow_iso
from fra_bot.db.repos import SanctionsRepo, StateRepo
from fra_bot.services import member_desk as md
from fra_bot.services import sanctions as sanctions_mod
from fra_bot.services.member_desk import MemberDeskService, Person
from fra_bot.services.sanction_review import SanctionReviewService
from fra_bot.services.sanction_rules import is_countable_offense
from fra_bot.services.sanctions import SanctionService

pytestmark = pytest.mark.asyncio

VERBAL = "Warning - Verbal warning"
OFFICIAL = "Warning - Official 1st warning"
WHO = {"admin_id": 1, "admin_name": "Boss"}


def _cfg(*, dry_run=False, mute_exec=True):
    return NS(automation=NS(dry_run=dry_run, sanctions=NS(
        game_log_review_enabled=True, escalation_mode="button",
        escalation_offense_threshold=3, escalation_gap_hours=24,
        escalation_notice=True, escalation_mute_type="Mute 1d",
        mute_execution_enabled=mute_exec, reapply_block_days=60,
    )))


@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(tmp_path / "desk.sqlite3")
    await database.connect()
    now = utcnow_iso()
    for mc_id, name, active in (
        (42, "FireFred", 1), (43, "FireFrida", 1), (44, "GoneGuy", 0),
    ):
        await database.execute(
            "INSERT INTO members (mc_user_id, name, is_active, first_seen_at,"
            " last_seen_at) VALUES (?, ?, ?, ?, ?)",
            (mc_id, name, active, now, now),
        )
    await database.execute(
        "INSERT INTO member_links (discord_id, mc_user_id, status, "
        "created_at, updated_at) VALUES (900000000000000042, 42, 'approved',"
        " ?, ?)", (now, now),
    )
    yield database
    await database.close()


GUILD = [
    NS(id=900000000000000042, name="fred_dc", global_name="Freddy",
       display_name="Fred the Chief"),
    NS(id=900000000000000099, name="visitor", global_name=None,
       display_name="Visitor"),
]


class Game:
    """Records the order of what reaches the member and the game."""

    def __init__(self, monkeypatch, *, kick_ok=True, mute_ok=True):
        self.calls = []

        async def kick(client, mc_id):
            self.calls.append(("kick", mc_id))
            return kick_ok, "kick confirmed" if kick_ok else "HTTP 403"

        async def mute(client, mc_id, *, duration_minutes=None):
            self.calls.append(("mute", mc_id, duration_minutes))
            return mute_ok, "ok" if mute_ok else "HTTP 403"

        monkeypatch.setattr(md, "kick_alliance_member", kick)
        monkeypatch.setattr(sanctions_mod, "set_chat_ban", mute)

    async def notify(self, discord_id, name, sanction_type, reason):
        self.calls.append(("notify", discord_id, name))


def _desk(db, game=None, **cfg):
    config = _cfg(**cfg)
    service = SanctionService(config, NS(), db)
    if game is not None:
        service.notify_member = game.notify
    return MemberDeskService(config, NS(), db, service)


async def _one(desk, query):
    people = await desk.find(query, GUILD)
    assert len(people) == 1, people
    return people[0]


# -- finding ---------------------------------------------------------------

@pytest.mark.parametrize("query", [
    "42", "firefred", "900000000000000042", "<@900000000000000042>",
    "<@!900000000000000042>", "fred_dc", "@fred_dc", "FREDDY",
    "Fred the Chief", "the chief",
])
async def test_every_handle_finds_the_same_person(db, query):
    person = await _one(_desk(db), query)
    assert (person.mc_user_id, person.discord_id, person.name) == (
        42, 900000000000000042, "FireFred")


async def test_partial_name_lists_everyone_and_nobody_is_empty(db):
    desk = _desk(db)
    assert [p.mc_user_id for p in await desk.find("fire", GUILD)] == [42, 43]
    assert await desk.find("nobody-here", GUILD) == []
    assert await desk.find("  ", GUILD) == []


async def test_linked_member_who_left_the_server_is_found_by_discord_id(db):
    people = await _desk(db).find("900000000000000042", [])
    assert [p.mc_user_id for p in people] == [42]


async def test_discord_only_person_can_be_warned_not_removed(db, monkeypatch):
    game = Game(monkeypatch)
    desk = _desk(db, game)
    person = await _one(desk, "visitor")
    assert person.mc_user_id is None and await desk.dossier(person) is None
    assert (await desk.warn(person, VERBAL, "x", **WHO)).ok
    # No name: a player called "Visitor" must not get the PM.
    assert game.calls == [("notify", 900000000000000099, None)]
    assert not (await desk.remove(person, "Kick", "x", **WHO)).ok
    assert not (await desk.mute(person, "Mute 1h", "x", **WHO)).ok
    assert (await desk.standing(person)).verbal == 1


# -- counting --------------------------------------------------------------

async def test_verbal_is_on_file_but_never_counts(db):
    desk = _desk(db)
    person = await _one(desk, "42")
    for _ in range(3):
        await desk.warn(person, VERBAL, "x", **WHO)
    await desk.warn(person, OFFICIAL, "x", **WHO)
    standing = await desk.standing(person)
    assert (standing.counting, standing.verbal, standing.total) == (1, 3, 4)
    # All three mirrors of the counting rule agree, so the existing
    # panel and the auto escalation don't act on them either.
    repo = SanctionsRepo(db)
    assert await repo.offense_count(mc_user_id=42) == 1
    assert len(await repo.all_countable()) == 1
    rows = await repo.for_member(mc_user_id=42)
    assert sum(is_countable_offense(r) for r in rows) == 1


async def test_verbal_from_the_existing_commands_still_counts_there(db):
    repo = SanctionsRepo(db)
    await repo.add(
        mc_user_id=42, mc_username="FireFred", discord_user_id=None,
        admin_discord_id=1, admin_name="Boss", sanction_type=VERBAL,
        reason="x", source="panel",
    )
    assert await repo.offense_count(mc_user_id=42) == 1
    desk = _desk(db)
    standing = await desk.standing(await _one(desk, "42"))
    assert (standing.counting, standing.verbal) == (0, 1)


# -- removing --------------------------------------------------------------

async def test_kick_notifies_then_removes_then_records(db, monkeypatch):
    game = Game(monkeypatch)
    desk = _desk(db, game)
    person = await _one(desk, "42")
    outcome = await desk.remove(person, "Kick", "x", **WHO)
    assert outcome.ok
    assert [c[0] for c in game.calls] == ["notify", "kick"]
    row = await desk.repo.get(outcome.sanction_id)
    assert (row["sanction_type"], row["source"], row["status"]) == (
        "Kick", "dossier", "active")
    # Until the roster catches up a second kick is refused.
    assert not (await desk.remove(person, "Kick", "x", **WHO)).ok
    assert len(game.calls) == 2


async def test_refused_kick_is_not_a_kick(db, monkeypatch):
    desk = _desk(db, Game(monkeypatch, kick_ok=False))
    outcome = await desk.remove(await _one(desk, "42"), "Ban", "x", **WHO)
    assert not outcome.ok and "HTTP 403" in outcome.message
    assert await desk.repo.recent() == []


async def test_dry_run_neither_acts_nor_records(db, monkeypatch):
    game = Game(monkeypatch)
    desk = _desk(db, game, dry_run=True)
    person = await _one(desk, "42")
    assert not (await desk.remove(person, "Kick", "x", **WHO)).ok
    assert not (await desk.mute(person, "Mute 1h", "x", **WHO)).ok
    assert game.calls == [] and await desk.repo.recent() == []


async def test_former_member_can_be_banned_once_but_not_kicked(db, monkeypatch):
    game = Game(monkeypatch)
    desk = _desk(db, game)
    person = await _one(desk, "GoneGuy")
    assert not (await desk.remove(person, "Kick", "x", **WHO)).ok
    assert (await desk.remove(person, "Ban", "x", **WHO)).ok
    assert not (await desk.remove(person, "Ban", "x", **WHO)).ok
    assert game.calls == []


async def _backdate(db, sanction_id, hours):
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours))
    await StateRepo(db).set(
        f"dossier_kick_verify:{sanction_id}",
        since.isoformat(timespec="seconds"),
    )


async def test_roster_proves_or_undoes_a_removal(db, monkeypatch):
    desk = _desk(db, Game(monkeypatch))
    fred = await desk.remove(await _one(desk, "42"), "Kick", "x", **WHO)
    frida = await desk.remove(await _one(desk, "43"), "Ban", "x", **WHO)
    assert await desk.sweep() == []          # too early for a verdict
    await _backdate(db, fred.sanction_id, 3)  # still seen just now
    await db.execute("UPDATE members SET is_active = 0 WHERE mc_user_id = 43")
    lines = await desk.sweep()
    assert len(lines) == 1 and "FireFred" in lines[0]
    assert (await desk.repo.get(fred.sanction_id))["status"] == "revoked"
    assert (await desk.repo.get(frida.sanction_id))["status"] == "active"
    assert await desk.sweep() == []


async def test_stale_roster_gives_no_verdict(db, monkeypatch):
    desk = _desk(db, Game(monkeypatch))
    out = await desk.remove(await _one(desk, "42"), "Kick", "x", **WHO)
    await _backdate(db, out.sanction_id, 3)
    old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=4)
    await db.execute(
        "UPDATE members SET last_seen_at = ? WHERE mc_user_id = 42",
        (old.isoformat(timespec="seconds"),))
    assert await desk.sweep() == []
    assert (await desk.repo.get(out.sanction_id))["status"] == "active"


async def test_own_kick_and_ban_need_no_game_log_review(db, monkeypatch):
    desk = _desk(db, Game(monkeypatch))
    review = SanctionReviewService(desk.cfg, db)
    await review.scan()
    await desk.remove(await _one(desk, "42"), "Kick", "x", **WHO)
    await desk.remove(await _one(desk, "43"), "Ban", "x", **WHO)
    for mc_id, name in ((42, "FireFred"), (43, "FireFrida")):
        await db.execute(
            "INSERT INTO alliance_logs (signature, raw_timestamp, event_at, "
            "action_key, description, affected_name, affected_type, "
            "affected_mc_id, scraped_at) VALUES (?, 't', ?, "
            "'kicked_from_alliance', 'k', ?, 'user', ?, ?)",
            (f"s{mc_id}", utcnow_iso(), name, mc_id, utcnow_iso()))
    assert (await review.scan())["created"] == []


# -- muting ----------------------------------------------------------------

async def test_mute_outcomes(db, monkeypatch):
    game = Game(monkeypatch)
    desk = _desk(db, game)
    person = await _one(desk, "42")
    out = await desk.mute(person, "Mute 1h", "x", **WHO)
    assert out.ok and out.expires_at
    assert [c[0] for c in game.calls] == ["mute", "notify"]
    assert game.calls[0] == ("mute", 42, 60)

    game = Game(monkeypatch, mute_ok=False)
    desk = _desk(db, game)
    out = await desk.mute(person, "Mute 1h", "x", **WHO)
    assert not out.ok and [c[0] for c in game.calls] == ["mute"]
    rows = await desk.records(person)
    assert rows[0]["status"] == "dismissed"
    assert (await desk.standing(person)).counting == 1

    game = Game(monkeypatch)
    desk = _desk(db, game, mute_exec=False)
    out = await desk.mute(person, "Mute 1h", "x", **WHO)
    assert out.ok and "not set in the game" in out.message
    assert game.calls == []                  # not muted, so not told so


# -- the Discord side ------------------------------------------------------

class FakeResponse:
    def __init__(self, inter):
        self.inter, self.done = inter, False

    def is_done(self):
        return self.done

    async def defer(self, **kw):
        self.done = True

    async def edit_message(self, **kw):
        self.done = True
        self.inter.shown = kw

    async def send_message(self, content=None, **kw):
        self.done = True
        self.inter.shown = {"content": content, **kw}


class FakeMember(NS):
    __class__ = discord.Member               # passes the isinstance checks


def _inter(bot, *, admin=True):
    user = FakeMember(id=1, display_name="Boss", roles=[NS(id=7 if admin else 8)],
                      guild_permissions=NS(administrator=False))
    inter = NS(user=user, client=bot, guild=NS(members=GUILD), shown=None)
    inter.response = FakeResponse(inter)

    async def edit(**kw):
        inter.shown = kw

    inter.edit_original_response = edit
    return inter


def _bot(db, desk):
    async def noop(*a, **kw):
        return None

    cfg = desk.cfg
    cfg.discord = NS(
        admin_role_ids=[7], staff_role_ids=[8], decision_role_ids=[])
    bot = NS(db=db, cfg=cfg, member_desk=desk, sanction_service=desk.sanctions,
             get_cog=lambda name: None, log_member_action=noop,
             notify_admin=noop)
    return bot


async def _press(view, label, bot, **kw):
    inter = _inter(bot, **kw)
    button = next(c for c in view.children if getattr(c, "label", "") == label)
    assert not button.disabled
    if await view.interaction_check(inter):
        await button.callback(inter)
    return inter


@pytest.mark.parametrize("label,action,sanction", [
    ("Kick", "kick", "Kick"), ("Ban", "ban", "Ban"),
    ("Mute", "mute", "Mute 1h"),
])
async def test_nothing_happens_before_the_confirmation(
    db, monkeypatch, label, action, sanction,
):
    game = Game(monkeypatch)
    desk = _desk(db, game)
    bot = _bot(db, desk)
    cog = ui.MemberDeskCog(bot)
    inter = _inter(bot)
    await cog.dossier.callback(cog, inter, "42")
    inter = await _press(inter.shown["view"], label, bot)
    compose = inter.shown["view"]
    assert compose.go.disabled               # no reason yet
    draft = ui.ActionDraft(action, sanction, "1.4", "1.4. No drama")
    inter = _inter(bot)
    await cog.compose(inter, compose.person, draft)
    inter = await _press(inter.shown["view"], "Continue", bot)
    assert game.calls == [] and await desk.repo.recent() == []

    confirm = inter.shown["view"]
    inter = await _press(confirm, f"Yes, {action} FireFred", bot)
    done = "mute" if action == "mute" else "kick"
    assert [c[0] for c in game.calls].count(done) == 1
    rows = await desk.repo.recent()
    assert [r["sanction_type"] for r in rows] == [sanction]
    assert rows[0]["reason_category"] == "1.4"
    assert isinstance(inter.shown["view"], ui.DeskView)
    # A second click on the same confirmation does nothing.
    await confirm.yes.callback(_inter(bot))
    assert len(await desk.repo.recent()) == 1


async def test_only_admins_manage_sanctions(db):
    desk = _desk(db)
    bot = _bot(db, desk)
    cog = ui.MemberDeskCog(bot)
    person = await _one(desk, "42")
    out = await desk.warn(person, OFFICIAL, "x", **WHO)
    inter = _inter(bot)
    await cog.show(inter, person)
    label = "Manage sanction (admin)"
    denied = await _press(inter.shown["view"], label, bot, admin=False)
    assert "Only admins" in denied.shown["content"]
    allowed = await _press(inter.shown["view"], label, bot)
    assert isinstance(allowed.shown["view"], ui.SanctionPickView)

    inter = _inter(bot)
    await cog.show_sanction(inter, person, out.sanction_id)
    inter = await _press(inter.shown["view"], "Revoke", bot)
    assert (await desk.repo.get(out.sanction_id))["status"] == "active"
    await _press(inter.shown["view"], "Yes, revoke", bot)
    assert (await desk.repo.get(out.sanction_id))["status"] == "revoked"


async def test_decision_role_handles_sanctions_but_not_links(db):
    desk = _desk(db)
    bot = _bot(db, desk)
    desk.cfg.discord.decision_role_ids = [9]
    cog = ui.MemberDeskCog(bot)
    person = await _one(desk, "42")
    out = await desk.warn(person, OFFICIAL, "x", **WHO)

    async def press(view, label):
        inter = _inter(bot, admin=False)
        inter.user.roles = [NS(id=9)]
        button = next(
            c for c in view.children if getattr(c, "label", "") == label)
        if await view.interaction_check(inter):
            await button.callback(inter)
        return inter

    inter = _inter(bot)
    await cog.show(inter, person)
    desk_view = inter.shown["view"]
    picked = await press(desk_view, "Manage sanction (admin)")
    assert isinstance(picked.shown["view"], ui.SanctionPickView)
    refused = await press(desk_view, "Unlink Discord (admin)")
    assert "Only admins" in refused.shown["content"]

    await cog.show_sanction(inter, person, out.sanction_id)
    asked = await press(inter.shown["view"], "Revoke")
    await press(asked.shown["view"], "Yes, revoke")
    assert (await desk.repo.get(out.sanction_id))["status"] == "revoked"


async def test_every_tab_renders_and_outsiders_are_refused(db):
    desk = _desk(db)
    bot = _bot(db, desk)
    cog = ui.MemberDeskCog(bot)
    for query in ("42", "visitor"):
        person = await _one(desk, query)
        await desk.warn(person, VERBAL, "x", **WHO)
        for tab in ("overview", "history", "sanctions", "profile"):
            inter = _inter(bot)
            await cog.show(inter, person, tab=tab)
            assert inter.shown["embed"] is not None
    inter = _inter(bot)
    inter.user.roles = []
    await cog.dossier.callback(cog, inter, "42")
    assert "permission" in inter.shown["content"]
    inter = _inter(bot)
    await cog.dossier.callback(cog, inter, "fire")
    assert isinstance(inter.shown["view"], ui.PickView)


async def test_unverified_game_ban_shows_on_the_dossier(db):
    desk = _desk(db)
    bot = _bot(db, desk)
    cog = ui.MemberDeskCog(bot)
    person = await _one(desk, "GoneGuy")
    await desk.repo.add(
        mc_user_id=44, mc_username="GoneGuy", discord_user_id=None,
        admin_discord_id=0, admin_name="MissionChief log: Roel",
        sanction_type="Ban", reason="Not allowed to apply for the alliance",
        status="unverified", source="game_log",
        created_at="2026-12-30T10:00:00+00:00")
    for tab in ("overview", "sanctions"):
        inter = _inter(bot)
        await cog.show(inter, person, tab=tab)
        embed = inter.shown["embed"]
        text = (embed.description or "") + "".join(f.value for f in embed.fields)
        assert "Banned on 2026-12-30" in text and "not verified yet" in text
    inter = _inter(bot)
    await cog.show(inter, person, tab="history")
    assert "Ban (unverified)" in inter.shown["embed"].description


async def test_unlink_is_admin_only_confirmed_and_drops_the_role(db):
    from fra_bot.cogs.membersync import MemberSyncCog
    from fra_bot.db.repos import LinksRepo

    desk = _desk(db)
    bot = _bot(db, desk)
    role, taken = NS(id=5), []

    async def remove_roles(r, *, reason):
        taken.append(r)

    member = NS(id=900000000000000042, roles=[role], remove_roles=remove_roles)
    sync = MemberSyncCog.__new__(MemberSyncCog)
    sync.bot, sync.service = bot, NS(links=LinksRepo(db))
    sync._guild = lambda: NS(get_member=lambda i: member)
    sync._role = lambda guild: role
    bot.get_cog = lambda name: sync if name == "MemberSyncCog" else None
    cog = ui.MemberDeskCog(bot)
    person = await _one(desk, "42")
    label = "Unlink Discord (admin)"

    inter = _inter(bot)
    await cog.show(inter, person)
    view = inter.shown["view"]
    denied = await _press(view, label, bot, admin=False)
    assert "Only admins" in denied.shown["content"]
    asked = await _press(view, label, bot)
    assert (await desk.refresh(person)).discord_id and taken == []
    done = await _press(asked.shown["view"], "Yes, unlink", bot)
    assert (await desk.refresh(person)).discord_id is None
    assert taken == [role] and "Unlinked" in done.shown["content"]
    assert label not in [
        getattr(c, "label", "") for c in done.shown["view"].children]


# -- one incident, one offense ----------------------------------------------

async def test_warning_plus_mute_for_one_incident_counts_once(db, monkeypatch):
    desk = _desk(db, Game(monkeypatch))
    person = await _one(desk, "42")
    warning = await desk.warn(person, OFFICIAL, "x", rule_code="1.6", **WHO)
    found = await desk.incident_candidate(person, "mute")
    assert found["id"] == warning.sanction_id
    assert await desk.incident_candidate(person, "warn") is None
    await desk.mute(person, "Mute 1d", "x", rule_code="1.6",
                    same_incident_as=warning.sanction_id, **WHO)
    assert (await desk.standing(person)).counting == 1
    # The panel and the auto escalation read the same register.
    assert await desk.repo.offense_count(mc_user_id=42) == 1
    assert len(await desk.repo.all_countable()) == 1
    # That pair is complete: a next mute is a new offense.
    assert await desk.incident_candidate(person, "mute") is None
    await desk.mute(person, "Mute 1d", "x", **WHO)
    assert (await desk.standing(person)).counting == 2
    # Warning withdrawn: its mute stands on its own again.
    await desk.repo.revoke(warning.sanction_id, revoked_by="Boss")
    assert (await desk.standing(person)).counting == 2


async def test_old_warnings_are_not_the_same_incident(db):
    desk = _desk(db)
    person = await _one(desk, "42")
    await desk.warn(person, OFFICIAL, "x", **WHO)
    old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=25)
    await db.execute("UPDATE sanctions SET created_at = ?",
                     (old.isoformat(timespec="seconds"),))
    assert await desk.incident_candidate(person, "mute") is None


async def test_same_incident_button_defaults_on_the_rule(db, monkeypatch):
    desk = _desk(db, Game(monkeypatch))
    bot = _bot(db, desk)
    cog = ui.MemberDeskCog(bot)
    person = await _one(desk, "42")
    first = await desk.warn(person, OFFICIAL, "x", rule_code="1.6", **WHO)
    no, yes = (f"Same incident as #{first.sanction_id}: {w}"
               for w in ("no", "yes"))

    inter = _inter(bot)
    await cog.compose(inter, person, ui.ActionDraft("mute", "Mute 1h", "1.4", "r"))
    flipped = await _press(inter.shown["view"], no, bot)
    assert any(c.label == yes for c in flipped.shown["view"].children
               if hasattr(c, "label"))

    inter = _inter(bot)
    await cog.compose(inter, person, ui.ActionDraft("mute", "Mute 1h", "1.6", "r"))
    assert "one offense" in inter.shown["embed"].description
    asked = await _press(inter.shown["view"], "Continue", bot)
    assert f"#{first.sanction_id}" in asked.shown["embed"].description
    await _press(asked.shown["view"], "Yes, mute FireFred", bot)
    assert (await desk.standing(person)).counting == 1
    assert (await desk.repo.recent())[0]["same_incident_as"] == first.sanction_id


# -- the full history as text ------------------------------------------------

async def test_full_history_is_complete_and_private(db):
    from fra_bot.db.repos import MemberActionsRepo

    desk = _desk(db)
    bot = _bot(db, desk)
    cog = ui.MemberDeskCog(bot)
    person = await _one(desk, "42")
    first = await desk.warn(person, OFFICIAL, "r" * 250, notes="inside\ninfo",
                            **WHO)
    for i in range(129):
        await desk.warn(person, VERBAL, f"verbal-{i}", **WHO)
    await desk.repo.revoke(first.sanction_id, revoked_by="Chief", detail="oops")
    for i in range(130):
        await MemberActionsRepo(db).log(
            discord_user_id=None, mc_user_id=42, actor_name="FireFred",
            action="profile_edit", detail=f"edit-{i} " + "d" * 200)
    now = utcnow_iso()
    await db.conn.executemany(
        "INSERT INTO member_events (mc_user_id, name, event_type, old_value, "
        "new_value, occurred_at) VALUES (42, 'FireFred', "
        "'contribution_changed', ?, '9%', ?)",
        [(f"old{i}%", now) for i in range(230)])
    await db.execute(
        "INSERT INTO automation_requests (kind, thread_id, post_id, "
        "requester_name, requester_mc_id, status, created_at, updated_at) "
        "VALUES ('training', 1, 1, 'FireFred', 42, 'done', ?, ?)", (now, now))
    await db.execute(
        "INSERT INTO scheduled_missions (source, kind, requester_mc_id, "
        "address, status, created_at, updated_at) VALUES "
        "('board', 'large', 42, 'Main Street', 'done', ?, ?)", (now, now))

    inter = _inter(bot)
    await cog.show(inter, person)
    view = inter.shown["view"]
    sent = {}

    async def followup(content, **kw):
        sent.update(kw, content=content)

    inter = _inter(bot)
    inter.followup = NS(send=followup)
    await view.export.callback(inter)
    assert sent["ephemeral"] is True
    assert sent["file"].filename == "history-FireFred.txt"
    text = sent["file"].fp.read().decode("utf-8-sig")
    assert "SANCTIONS (130)" in text
    assert "r" * 250 in text and "Notes:  inside info" in text
    assert "revoked by Chief: oops" in text
    assert all(f"verbal-{i}\n" in text for i in range(129))
    assert all(f"edit-{i} " + "d" * 200 in text for i in range(130))
    assert all(f"old{i}% → 9%" in text for i in range(230))
    assert "training  [done]" in text and "Main Street" in text


async def test_full_history_of_a_discord_only_person(db):
    from fra_bot.services.member_history import build_history_text

    desk = _desk(db)
    person = await _one(desk, "visitor")
    text = await build_history_text(db, desk, person)
    assert "not linked" in text and "Nothing on file." in text


# -- the panel -------------------------------------------------------------

async def test_panel_button_opens_a_private_dossier_for_staff_only(db):
    desk = _desk(db)
    bot = _bot(db, desk)
    cog = ui.MemberDeskCog(bot)
    button = cog.panel_view().children[0]
    assert cog.panel_view().is_persistent()      # survives a bot restart

    def pressed():
        inter = _inter(bot)
        inter.modal = None

        async def send_modal(modal):
            inter.modal = modal

        async def defer(**kw):
            inter.response.done, inter.deferred = True, kw

        inter.response.send_modal = send_modal
        inter.response.defer = defer
        return inter

    outsider = pressed()
    outsider.user.roles = []
    await button.callback(outsider)
    assert outsider.modal is None
    assert outsider.shown["ephemeral"] and "permission" in outsider.shown["content"]

    inter = pressed()
    await button.callback(inter)
    inter.modal.query._value = "fred_dc"
    await inter.modal.on_submit(inter)
    # Without "thinking" the dossier would overwrite the public panel.
    assert inter.deferred == {"ephemeral": True, "thinking": True}
    assert isinstance(inter.shown["view"], ui.DeskView)
    assert "FireFred" in inter.shown["embed"].title
