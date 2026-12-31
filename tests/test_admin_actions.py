"""Everything an admin has to act on reaches the one admin-action channel."""

import asyncio
import datetime as dt
import logging
from types import SimpleNamespace

import discord
import pytest
import pytest_asyncio

from fra_bot.bot import FRABot
from fra_bot.cogs.automation import AutomationCog
from fra_bot.cogs.missions import MissionsCog
from fra_bot.cogs.notifications import NotificationsCog
from fra_bot.cogs.sanctions import SanctionsCog
from fra_bot.config import DiscordChannels
from fra_bot.core.admin_alerts import (
    NO_ALERT,
    ActionLine,
    ErrorAlertHandler,
    action_channel,
    chunks,
)
from fra_bot.core.pacing import CircuitOpenError
from fra_bot.db.database import Database
from fra_bot.db.repos import AutomationRepo, MissionsRepo, SanctionsRepo
from fra_bot.mc.errors import FetchError, LoginError


@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(tmp_path / "actions.sqlite3")
    await database.connect()
    yield database
    await database.close()


class Channel:
    def __init__(self, *, broken=False):
        self.sent = []
        self.broken = broken

    async def send(self, content=None, *, embed=None, view=None, **kwargs):
        if self.broken:
            raise discord.HTTPException(
                SimpleNamespace(status=403, reason="Forbidden"), "no access")
        self.sent.append(content if embed is None else embed.title)


class Bot(SimpleNamespace):
    """The real notification methods on a bot without a Discord login."""

    for _name in (
        "notify_admin", "notify_action", "notify_report", "_send_action",
        "_action_due", "_action_sent", "_report_job_failure",
        "_flush_error_alerts", "_guarded", "job_lock",
    ):
        locals()[_name] = getattr(FRABot, _name)
    _action_key = staticmethod(FRABot._action_key)
    _summary_lines = staticmethod(FRABot._summary_lines)

    def channel_for(self, key):
        return self.channels.get(key)

    def add_dynamic_items(self, *items):
        pass

    def add_view(self, *args, **kwargs):
        pass

    async def wait_until_ready(self):
        await asyncio.Event().wait()


def make_bot(db, **channels):
    return Bot(
        db=db, _job_failures={}, _job_locks={}, error_alerts=ErrorAlertHandler(),
        presence=SimpleNamespace(
            mark_running=lambda n: None, mark_done=lambda n: None),
        mc=SimpleNamespace(health=SimpleNamespace(outage_seconds=lambda: 0.0)),
        cfg=SimpleNamespace(
            discord=SimpleNamespace(error_alerts=True),
            automation=SimpleNamespace(
                dry_run=False, applications=SimpleNamespace(auto_accept=False),
                mission=SimpleNamespace(announce="off"),
                sanctions=SimpleNamespace(
                    escalation_mode="buttons", escalation_gap_hours=24,
                    escalation_mute_type="Mute 24h", reapply_block_days=60),
            ),
        ),
        channels=channels or {"admin_actions": Channel(), "admin_log": Channel()},
    )


def test_default_channel_is_the_admins_channel():
    assert DiscordChannels(0, 0, 0, 0, 0).admin_actions == 1421625293130567690


# -- routing ----------------------------------------------------------------

async def test_report_splits_actions_from_the_rest(db):
    bot = make_bot(db)
    await bot.notify_report("**T**", ["fine", ActionLine("do this"), "also fine"])
    assert bot.channels["admin_log"].sent == ["**T**\nfine\nalso fine"]
    assert bot.channels["admin_actions"].sent == ["**T**\ndo this"]


async def test_long_reports_lose_no_action(db):
    bot = make_bot(db)
    lines = [ActionLine(f"{i:03d} " + "x" * 300) for i in range(30)]
    await bot.notify_report("**T**", lines)
    sent = bot.channels["admin_actions"].sent
    assert all(len(text) <= 2000 for text in sent)
    assert sum(text.count("x" * 300) for text in sent) == 30
    assert chunks([]) == []


async def test_keyed_action_is_repeated_once_a_day(db):
    bot = make_bot(db)
    for _ in range(3):
        await bot.notify_action("broken", key="k")
    await bot.notify_action("other", key="k2")
    assert bot.channels["admin_actions"].sent == ["broken", "other"]
    old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=25)).isoformat()
    await db.execute("UPDATE scraper_state SET value = ?", (old,))
    await bot.notify_action("broken", key="k")
    assert bot.channels["admin_actions"].sent[-1] == "broken"


async def test_unreachable_channel_falls_back_to_the_admin_log(db):
    for actions in (None, Channel(broken=True)):
        bot = make_bot(db, admin_actions=actions, admin_log=Channel())
        assert await bot.notify_action("help")
        assert bot.channels["admin_log"].sent == ["help"]


async def test_unposted_action_is_not_marked_as_sent(db):
    bot = make_bot(db, admin_actions=Channel(broken=True))
    assert not await bot.notify_action("help", key="k")
    bot.channels["admin_actions"].broken = False
    assert await bot.notify_action("help", key="k")
    assert bot.channels["admin_actions"].sent == ["help"]


def test_action_channel_prefers_the_one_channel():
    bot = SimpleNamespace(channel_for={
        "admin_actions": 1, "sanctions": 2, "admin_log": 3}.get)
    assert action_channel(bot, "sanctions") == 1
    bot = SimpleNamespace(channel_for={"sanctions": 2, "admin_log": 3}.get)
    assert action_channel(bot, "sanctions") == 2
    assert action_channel(bot) == 3


# -- failing jobs -------------------------------------------------------------

async def test_job_alerts_only_when_it_keeps_failing(db):
    bot = make_bot(db)

    async def fail():
        raise FetchError("/x", 500)

    async def works():
        return None

    for func in (fail, fail, works, fail, fail):
        await bot._guarded(func, "logs")()
    assert bot.channels["admin_actions"].sent == []
    assert len(bot.channels["admin_log"].sent) == 4
    for _ in range(3):
        await bot._guarded(fail, "logs")()
    assert len(bot.channels["admin_actions"].sent) == 1


async def test_broken_login_is_one_alert_and_an_outage_none(db):
    bot = make_bot(db)
    for name in ("logs", "members"):
        bot._job_failures[name] = 5
        await bot._report_job_failure(name, LoginError("no"))
    assert len(bot.channels["admin_actions"].sent) == 1

    bot = make_bot(db)
    bot.mc.health.outage_seconds = lambda: 60.0
    bot._job_failures["treasury"] = 5
    await bot._report_job_failure("treasury", FetchError("/x", 503))
    assert bot.channels["admin_actions"].sent == []


# -- errors from the log ------------------------------------------------------

@pytest.fixture
def handler():
    h = ErrorAlertHandler()
    names = ("fra_bot.x", "fra_bot.cogs.admin", "discord.ext.tasks",
             "discord.client")
    for name in names:
        logging.getLogger(name).addHandler(h)
    yield h
    for name in names:
        logging.getLogger(name).removeHandler(h)


def _raise(exc):
    raise exc


def test_only_errors_an_admin_must_see_are_collected(handler):
    log = logging.getLogger("fra_bot.x")
    log.warning("retried by itself")
    log.error("already reported", extra=NO_ALERT)
    logging.getLogger("fra_bot.cogs.admin").error("answered in the channel")
    logging.getLogger("discord.client").error("Attempting a reconnect")
    try:
        _raise(CircuitOpenError(0.0))
    except CircuitOpenError:
        log.exception("skipped")
    assert handler.drain() == []
    log.error("needs a look")
    logging.getLogger("discord.ext.tasks").error("loop died")
    assert [text for _, text in handler.drain()] == ["needs a look", "loop died"]
    assert handler.drain() == []


def test_same_crash_for_several_members_is_one_alert(handler):
    log = logging.getLogger("fra_bot.x")
    for name in ("Ann", "Bob"):
        try:
            _raise(KeyError(name))
        except KeyError:
            log.exception("could not update %s", name)
    for n in (1, 2):
        log.error("page %d skipped", n)
    assert len(handler.drain()) == 2


def test_api_keys_in_urls_are_not_posted(handler):
    logging.getLogger("fra_bot.x").error(
        "geocode failed: https://geo.example/search?key=SECRET&q=x")
    assert "SECRET" not in handler.drain()[0][1]


async def test_error_alerts_can_be_switched_off(db):
    bot = make_bot(db)
    bot.error_alerts.pending.append(("k", "boom"))
    await bot._flush_error_alerts()
    assert "boom" in bot.channels["admin_actions"].sent[0]
    bot.cfg.discord.error_alerts = False
    bot.error_alerts.pending.append(("k2", "bang"))
    await bot._flush_error_alerts()
    assert len(bot.channels["admin_actions"].sent) == 1
    assert not bot.error_alerts.pending


# -- the cards ----------------------------------------------------------------

async def test_application_to_decide_goes_to_the_action_channel(db):
    bot = make_bot(db, admin_actions=Channel(), applications=Channel())
    await db.execute(
        "INSERT INTO applications (application_id, applicant_name, "
        "first_seen_at, last_seen_at) VALUES (1, 'Ann', '2026-01-01', '2026-01-01')")
    cog = NotificationsCog(bot)
    try:
        await cog._publish_applications()
    finally:
        cog.cog_unload()
    assert bot.channels["admin_actions"].sent == ["📥 New alliance application"]
    assert bot.channels["applications"].sent == []


async def test_failed_request_card_goes_to_the_action_channel(db):
    bot = make_bot(db, admin_actions=Channel(), admin_approvals=Channel())
    repo = AutomationRepo(db)
    rid = await repo.create(
        kind="training", thread_id=0, post_id=0, requester_name="Ann",
        requester_mc_id=None, payload="{}")
    cog = AutomationCog(bot)
    try:
        await cog._post_approval(await repo.get(rid))
    finally:
        cog.cog_unload()
    assert len(bot.channels["admin_actions"].sent) == 1
    assert bot.channels["admin_approvals"].sent == []


async def test_failed_mission_is_reported_even_with_announcements_off(db):
    bot = make_bot(db)
    bot.missions_service = None
    repo = MissionsRepo(db)
    for status in ("failed", "done"):
        mid = await repo.create(
            source="discord", kind="large", mission_source="preset",
            location_text="NYC", channel_id=1, requester_name="Ann")
        await repo.set_status(mid, status, detail="x", announce=True)
    cog = MissionsCog(bot)
    try:
        await cog._publish_outcomes()
    finally:
        cog.cog_unload()
    assert len(bot.channels["admin_actions"].sent) == 1
    assert bot.channels["admin_log"].sent == []
    assert await repo.pending_announcements() == []


async def test_sanction_reviews_and_steps_go_to_the_action_channel(db):
    bot = make_bot(db, admin_actions=Channel(), sanctions=Channel())
    cog = SanctionsCog.__new__(SanctionsCog)
    cog.bot, cog.repo = bot, SanctionsRepo(db)
    await cog.post_reviews([{
        "sanction_id": 1, "name": "Ann", "mc_user_id": 5,
        "discord_user_id": None, "sanction_type": "Kick", "executor": "Bob",
        "event_at": None, "raw_timestamp": "now", "description": "", "log_id": 1,
    }])
    step = {"count": 3, "step": "final", "advice": "remove", "mode": "buttons"}
    await cog._post_escalation(step, sanction_id=1, name="Ann")
    await cog._post_escalation(
        {**step, "mode": "advisory"}, sanction_id=1, name="Ann")
    assert len(bot.channels["admin_actions"].sent) == 3
    assert bot.channels["sanctions"].sent == []


async def test_admins_hear_when_a_member_was_not_told(db):
    bot = make_bot(db)

    async def send_new(*args):
        return {"ok": False, "detail": "recipient not found"}

    bot.dm_mirror = SimpleNamespace(send_new=send_new)
    cog = SanctionsCog.__new__(SanctionsCog)
    cog.bot = bot
    await cog._notify_member(None, "Ann", "Kick", "why")
    assert "Ann" in bot.channels["admin_actions"].sent[0]
