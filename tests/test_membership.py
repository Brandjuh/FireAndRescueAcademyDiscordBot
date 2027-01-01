"""How long a member stayed: join-date sources, wording, the log line, the PM."""

import datetime as dt
from types import SimpleNamespace

import pytest
import pytest_asyncio

from fra_bot.cogs.notifications import NotificationsCog
from fra_bot.db.database import Database
from fra_bot.services import leave_feedback as lf
from fra_bot.services.membership import (
    Membership, MembershipService, parse_member_since, slash_order,
)

UTC = dt.timezone.utc
LEFT = dt.datetime(2026, 12, 20, 18, 0, tzinfo=UTC)


@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(tmp_path / "stay.sqlite3")
    await database.connect()
    yield database
    await database.close()


_sig = 0


async def _log(db, action, at, mc_id=7, *, name="Ann", raw="x", stored=None):
    global _sig
    _sig += 1
    person = "executed" if action == "left_alliance" else "affected"
    iso = at.isoformat(timespec="seconds") if at else None
    return await db.execute_returning_id(
        f"INSERT INTO alliance_logs (signature, raw_timestamp, event_at, action_key,"
        f" description, {person}_name, {person}_mc_id, scraped_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (f"m{_sig}", raw, iso, action, action, name, mc_id,
         stored or iso or LEFT.isoformat()),
    )


async def _member(db, since, mc_id=7, name="Ann"):
    await db.execute(
        "INSERT INTO members (mc_user_id, name, raw_member_since, is_active, "
        "first_seen_at, last_seen_at) VALUES (?, ?, ?, 1, '2026-07-07', '2026-12-20')",
        (mc_id, name, since))


async def _stay(db, *, mc_id=7, name="Ann", action="left_alliance"):
    log_id = await _log(db, action, LEFT, mc_id, name=name)
    return await MembershipService(db).at_departure(
        log_id=log_id, mc_user_id=mc_id, name=name, left_at=LEFT)


@pytest.mark.parametrize("ago, text, bucket", [
    (dt.timedelta(minutes=20), "less than an hour", "day"),
    (dt.timedelta(hours=1), "1 hour", "day"),
    (dt.timedelta(hours=23, minutes=59), "23 hours", "day"),
    (dt.timedelta(days=1), "1 day", "week"),
    (dt.timedelta(days=6, hours=23), "6 days", "week"),
    (dt.timedelta(days=7), "7 days", "normal"),
])
def test_short_stays(ago, text, bucket):
    stay = Membership(LEFT - ago, LEFT)
    assert (stay.text, stay.bucket) == (text, bucket)


@pytest.mark.parametrize("joined, text, bucket", [
    ((2026, 6, 21), "5 months and 29 days", "normal"),
    ((2026, 6, 20), "6 months", "long"),
    ((2025, 12, 20), "1 year", "long"),
    ((2024, 8, 1), "2 years and 4 months", "long"),
])
def test_long_stays(joined, text, bucket):
    stay = Membership(dt.datetime(*joined, 12, tzinfo=UTC), LEFT, exact=False)
    assert (stay.text, stay.bucket) == (text, bucket)


def test_month_end_join():
    stay = Membership(dt.datetime(2026, 1, 31, 18, tzinfo=UTC),
                      dt.datetime(2026, 3, 1, 18, tzinfo=UTC))
    assert stay.text == "1 month and 1 day"


def test_member_since_formats():
    def day(raw, order=None):
        found = parse_member_since(raw, order)
        return found and (found[0].date().isoformat(), found[1])

    assert day("July 06, 2026 14:23") == ("2026-07-06", True)
    assert day("06 Jul 2026") == ("2026-07-06", False)
    assert day("07/05/2024", "mdy") == ("2024-07-05", False)
    assert day("07/05/2024", "dmy") == ("2024-05-07", False)
    assert day("07/05/2024") is None          # could be either: say nothing
    assert day("06 Jul 14:23") is None        # no year
    assert day("x") is None and day(None) is None


def test_slash_order_is_read_from_the_whole_list():
    assert slash_order(["07/05/2024", "07/25/2024"]) == "mdy"
    assert slash_order(["07/05/2024", "25/07/2024", None]) == "dmy"
    assert slash_order(["07/05/2024"]) is None


async def test_join_from_the_log(db):
    await _log(db, "added_to_alliance", LEFT - dt.timedelta(days=3))
    assert (await _stay(db)).text == "3 days"


async def test_join_from_member_since(db):
    await _member(db, "08/01/2024")
    await _member(db, "08/25/2024", mc_id=8, name="Bob")
    assert (await _stay(db)).text == "2 years and 4 months"


async def test_first_scan_is_not_a_join_date(db):
    await _member(db, None)
    assert await _stay(db) is None


async def test_rejoin_counts_the_last_stay_only(db):
    await _member(db, "August 01, 2024")      # stale: from the first stay
    await _log(db, "added_to_alliance", LEFT - dt.timedelta(days=800))
    await _log(db, "kicked_from_alliance", LEFT - dt.timedelta(days=30))
    assert await _stay(db) is None            # the rejoin itself is unknown
    await _log(db, "added_to_alliance", LEFT - dt.timedelta(days=2))
    assert (await _stay(db)).text == "2 days"


async def test_undated_history_join_gets_its_year(db):
    # The history walk: newest first, no year shown.
    for raw in ("10 Jul 10:00", "20 Jan 10:00", "24 Dec 10:00"):
        await _log(db, "added_to_alliance" if raw == "24 Dec 10:00"
                   else "created_course", None, raw=raw,
                   stored="2026-07-20T00:00:00+00:00")
    assert (await _stay(db)).text == "11 months and 26 days"


async def test_name_only_leaver_needs_a_unique_name(db):
    await _member(db, "August 01, 2024")
    assert (await _stay(db, mc_id=None)).bucket == "long"
    await _member(db, "August 01, 2025", mc_id=8)
    assert await _stay(db, mc_id=None) is None


async def test_log_post_shows_the_duration_for_leave_and_kick(db):
    cog = NotificationsCog.__new__(NotificationsCog)
    cog.bot = SimpleNamespace(db=db)
    joined = LEFT - dt.timedelta(days=3)
    await _log(db, "added_to_alliance", joined)
    for action, shown in (("left_alliance", True), ("kicked_from_alliance", True),
                          ("set_admin", False)):
        log_id = await _log(db, action, LEFT)
        async with db.conn.execute(
            "SELECT * FROM alliance_logs WHERE id = ?", (log_id,)
        ) as cur:
            row = await cur.fetchone()
        text = cog._alliance_log_embed(
            row, {}, await cog._stay_for_log(row)).description
        line = f"**Member for:** 3 days (since <t:{int(joined.timestamp())}:D>)"
        assert (line in text) is shown


@pytest.mark.parametrize("ago, duration, phrase", [
    (dt.timedelta(hours=5), "5 hours", "fewer members were online"),
    (dt.timedelta(days=3), "3 days", "without giving it a full week"),
    (dt.timedelta(days=61), "2 months", "No hard feelings"),
    (dt.timedelta(days=400), "1 year and 1 month", "everything we can to keep"),
])
def test_pm_text_per_duration(ago, duration, phrase):
    body = lf.build_body("Ann", Membership(LEFT - ago, LEFT))
    assert f"member for {duration}" in body and phrase in body
    assert "1. I joined another alliance" in body and "{" not in body


def test_pm_without_a_known_join_date_names_no_duration():
    body = lf.build_body("Ann", None)
    assert "member for" not in body and "Could you tell us why you left?" in body
