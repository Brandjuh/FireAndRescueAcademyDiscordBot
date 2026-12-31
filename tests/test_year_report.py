"""`!fra year`: twelve monthly lists added up, months read back from the
game, and old log rows without a year."""

import datetime as dt
from types import SimpleNamespace

import discord
import pytest
import pytest_asyncio

from fra_bot.cogs.reporting import ReportingCog, render_report
from fra_bot.db.database import Database
from fra_bot.db.repos import LogsRepo, StateRepo, TreasuryRepo
from fra_bot.mc.parsers.common import infer_log_event_ats
from fra_bot.mc.parsers.treasury import parse_income_page
from fra_bot.reporting.year import donations_csv, gather_year, year_report
from fra_bot.services.treasury_sync import TreasurySyncService

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 31, 19, 0, tzinfo=UTC)


@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(tmp_path / "year.sqlite3")
    await database.connect()
    yield database
    await database.close()


def page(label, rows, back="/verband/kasse?scroll=-1&amp;type=monthly"):
    """Shaped like the saved live page (daily view, 8 July 2026)."""
    body = "".join(
        f'<tr><td><a href="/profile/{i}"> {n} </a></td><td> {a:,} </td></tr>'
        for i, n, a in rows
    )
    return f"""<html><div class="panel" id="alliance-finances-earnings">
    <div class="panel-heading"><h4>Income Log <a href="/verband/kasse">Daily</a>
    <a href="/verband/kasse?type=monthly">Monthly</a></h4></div>
    <div class="panel-body"><a href="{back}">&lt;&lt;</a> {label}
    <a href="/verband/kasse?scroll=1&amp;type=monthly">&gt;&gt;</a>
    <table><thead><tr><th>Name</th><th>Credits</th></tr></thead>
    <tbody>{body}</tbody></table></div></div>
    <table><tr><th>Credits</th><th>Name</th><th>Description</th><th>Date</th></tr>
    </table></html>"""


class Game:
    """Monthly pages, newest first; "<<" leads one further back."""

    def __init__(self, pages):
        self.pages, self.fetched = pages, []

    async def fetch_page(self, path):
        self.fetched.append(path)
        index = int(path.split("scroll=-")[1].split("&")[0]) if "scroll" in path else 0
        label, rows = self.pages[min(index, len(self.pages) - 1)]
        return page(label, rows, f"/verband/kasse?scroll=-{index + 1}&amp;type=monthly")


async def snapshot(db, key, rows, taken):
    for rank, (mc_id, name, amount) in enumerate(rows, 1):
        await db.execute(
            "INSERT INTO income_snapshots (period, period_key, taken_at, rank, "
            "username, mc_user_id, amount) VALUES ('monthly',?,?,?,?,?,?)",
            (key, taken, rank, name, mc_id, amount),
        )


@pytest.mark.parametrize("label, key", [
    ("2026-07", "2026-07"), ("2026-07-01", "2026-07"),
    ("July 2026", "2026-07"), ("Sep 2026", "2026-09"), ("week 7", None),
])
def test_page_month_label(label, key):
    parsed = parse_income_page(page(label, [(5, "Ann", 1200)]))
    assert parsed.month_key == key
    assert parsed.previous_href == "/verband/kasse?scroll=-1&type=monthly"
    assert parsed.entries == [{"username": "Ann", "mc_user_id": 5, "amount": 1200}]


async def test_reads_back_finished_months_once(db):
    months = [(f"2026-{m:02d}", [(1, "Ann", m * 100)]) for m in range(12, 0, -1)]
    game = Game([*months, ("2025-12", [(1, "Ann", 9)])])
    sync = TreasurySyncService(None, game, db)
    assert await sync.fetch_finished_months(2026, now=NOW) is None
    repo = TreasuryRepo(db)
    assert await repo.snapshot_total("monthly", "2026-01") == 100
    assert await repo.snapshot_total("monthly", "2026-11") == 1100
    # December is still running: the regular sync owns it.
    assert await repo.snapshot_total("monthly", "2026-12") is None
    assert len(game.fetched) == 12
    # Stored "now" in reality, so after each month closed: not read again.
    real_now = dt.datetime.now(UTC)
    if real_now >= dt.datetime(2026, 12, 1, tzinfo=UTC):
        await sync.fetch_finished_months(2026, now=NOW)
        assert len(game.fetched) == 12


async def test_ignored_link_never_files_a_wrong_month(db):
    # The game keeps answering with the current month whatever we ask.
    sync = TreasurySyncService(None, Game([("2026-12", [(1, "Ann", 5)])]), db)
    problem = await sync.fetch_finished_months(2026, now=NOW)
    assert "does not go back" in problem
    assert await TreasuryRepo(db).snapshot_total("monthly", "2026-11") is None


async def test_unreadable_label_stores_nothing(db):
    sync = TreasurySyncService(None, Game([("???", [(1, "Ann", 5)])]), db)
    assert "names no month" in await sync.fetch_finished_months(2026, now=NOW)
    async with db.conn.execute("SELECT COUNT(*) FROM income_snapshots") as cur:
        assert (await cur.fetchone())[0] == 0


async def test_smaller_history_list_does_not_replace_the_capture(db):
    await snapshot(db, "2026-11", [(1, "Ann", 500)], "2026-11-30T23:55:00+00:00")
    game = Game([("2026-12", []), ("2026-11", [(1, "Ann", 50)]), ("2026-10", [])])
    await TreasurySyncService(None, game, db).fetch_finished_months(2026, now=NOW)
    assert await TreasuryRepo(db).snapshot_total("monthly", "2026-11") == 500


async def test_donations_add_up_per_member_and_name_gaps(db):
    await snapshot(db, "2026-10", [(1, "Ann", 300), (2, "Bo", 100)],
                   "2026-10-31T23:55:00+00:00")
    await snapshot(db, "2026-11", [(1, "Annie", 200)], "2026-11-20T10:00:00+00:00")
    await snapshot(db, "2026-12", [(3, "=Cy", 50)], "2026-12-31T18:30:00+00:00")
    data = await gather_year(db, 2026, now=NOW)
    assert [(d.name, d.total) for d in data.donors] == [
        ("Annie", 500), ("Bo", 100), ("=Cy", 50)]
    assert data.donated == 650
    assert data.missing_months == list(range(1, 10))
    assert data.partial_months == [11]      # captured ten days early
    text = render_report(year_report(data)).fields[0].value
    assert "650" in text and "Not in this total: Jan" in text
    rows = donations_csv(data).splitlines()
    assert rows[0] == "Rank,Name,MissionChief ID,Total,Oct,Nov,Dec"
    assert rows[1] == "1,Annie,1,500,300,200,0"
    assert "'=Cy" in rows[3]


def test_log_years_follow_the_neighbours():
    # Page 1, 2, 3 of a walk back in time; oldest first inside each page.
    raws = ["20 Feb 10:00", "21 Feb 10:00", "28 Dec 10:00", "02 Jan 10:00",
            "05 Dec 10:00", "06 Dec 10:00", "bad"]
    years = [
        iso[:4] if iso else None for iso in infer_log_event_ats(
            raws, first_seen=dt.datetime(2026, 3, 9, tzinfo=UTC))
    ]
    assert years == ["2026", "2026", "2025", "2026", "2025", "2025", None]


async def _log(db, raw, action, scraped, event_at=None):
    await db.execute(
        "INSERT INTO alliance_logs (signature, raw_timestamp, event_at, "
        "action_key, description, scraped_at) VALUES (?,?,?,?,?,?)",
        (f"{raw}{action}{scraped}", raw, event_at, action, action, scraped),
    )


async def test_undated_log_rows_count_in_their_own_year(db):
    walk = "2026-07-07T12:00:00+00:00"
    kick = "kicked_from_alliance"
    await _log(db, "03 May 10:00", kick, walk)
    await _log(db, "28 Dec 10:00", kick, walk)            # 2025
    await _log(db, "11 Oct 10:00", kick, walk)            # 2025, deeper back
    await db.execute(
        "INSERT INTO scrape_runs (scraper, started_at, finished_at, status) "
        "VALUES ('logs_backfill', ?, ?, 'success')", (walk, walk))
    await StateRepo(db).set("logs_backfill_done", "1")
    # Offline for two weeks in the autumn: recent, whatever came before.
    await _log(db, "01 Oct 10:00", kick, "2026-10-15T12:00:00+00:00")
    await _log(db, "x", kick, "2026-12-01T12:00:00+00:00",
               "2026-12-01T11:00:00+00:00")
    data = await gather_year(db, 2026, now=NOW)
    assert data.actions[kick] == 3
    assert data.logs_since is None and not data.logs_loading
    assert (await gather_year(db, 2025, now=NOW)).actions[kick] == 2


async def test_empty_year_never_reads_as_zeroes(db):
    report = year_report(await gather_year(db, 2024, now=NOW))
    texts = {f.name: f.value for f in report.fields}
    assert "No alliance log" in texts["👥 Members"]
    assert texts["📈 Credits earned"] == "Not measured in this year."
    assert "Not in this total" in texts["💰 Donations"]


class _Target:
    def __init__(self, id=0):
        self.id, self.sent = id, []

    async def send(self, content=None, **kw):
        self.sent.append((content, kw))


class _Ctx(_Target):
    def __init__(self, channel_id):
        super().__init__()
        self.channel, self.author = _Target(channel_id), _Target()
        self.guild = object()

    def typing(self):
        class _T:
            async def __aenter__(self): ...
            async def __aexit__(self, *a): ...
        return _T()


@pytest.mark.parametrize("channel, private", [(10, False), (99, True)])
async def test_only_admin_channels_get_the_report(db, channel, private):
    await snapshot(db, "2026-10", [(1, "Ann", 300)], "2026-10-31T23:55:00+00:00")

    async def fetch(year):
        return None

    cog = SimpleNamespace(bot=SimpleNamespace(
        db=db, treasury_sync=SimpleNamespace(fetch_finished_months=fetch),
        cfg=SimpleNamespace(discord=SimpleNamespace(channels=SimpleNamespace(
            admin_log=10, admin_reports=0, admin_actions=11))),
    ))
    ctx = _Ctx(channel)
    await ReportingCog.cmd_year(cog, ctx, 2026)
    used, other = ((ctx.author, ctx.channel) if private
                   else (ctx.channel, ctx.author))
    assert len(used.sent) == 1 and not other.sent
    assert isinstance(used.sent[0][1]["embed"], discord.Embed)
    assert used.sent[0][1]["files"][0].filename == "donations-2026.csv"
