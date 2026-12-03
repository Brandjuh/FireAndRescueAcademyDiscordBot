"""Training detect→execute flow (M6) through the new state machine,
driven by a fake client so no network is touched."""

import datetime as dt
import json
from types import SimpleNamespace

import pytest
import pytest_asyncio

from fra_bot.db.database import Database
from fra_bot.db.repos import AutomationRepo
from fra_bot.mc.parsers.board import BoardPost
from fra_bot.services.trainings import TrainingsService

pytestmark = pytest.mark.asyncio


class FakeClient:
    def __init__(self, pages, post_result=(200, "", "")):
        self.pages = pages
        self.post_result = post_result
        self.posts = []

    async def start(self):
        pass

    def url(self, path):
        return "https://www.missionchief.com/" + path.lstrip("/")

    async def fetch_page(self, path, *, referer=None):
        return self.pages.get(path, self.pages.get("*", "<html></html>"))

    async def post_form(self, path, data, **kwargs):
        self.posts.append((path, data))
        return self.post_result


@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(tmp_path / "tr.sqlite3")
    await database.connect()
    yield database
    await database.close()


def _cfg(dry_run, *, reply_to_board=False, hint_when_unmatched=True):
    return SimpleNamespace(
        automation=SimpleNamespace(
            dry_run=dry_run,
            reply_to_board=reply_to_board,
            training=SimpleNamespace(
                enabled=True, thread_id=5935, interval=5,
                min_contribution_rate=5.0,
                preferred_academies={"fire": 4951748},
                hint_when_unmatched=hint_when_unmatched,
            ),
        )
    )


@pytest_asyncio.fixture(autouse=True)
async def _roster_alice(db):
    """The contribution gate is fail-closed for board rows now: give the
    rig's standard requester (mc 42, 'Alice') a healthy roster rate so
    the flow tests exercise what they test, not the gate."""
    await db.execute(
        "INSERT INTO members (mc_user_id, name, contribution_rate, is_active, "
        "first_seen_at, last_seen_at) "
        "VALUES (42, 'Alice', 10.0, 1, '2026-01-01', '2026-07-01')"
    )
    await db.execute(
        "INSERT INTO members (mc_user_id, name, contribution_rate, is_active, "
        "first_seen_at, last_seen_at) "
        "VALUES (7, 'Bob', 10.0, 1, '2026-01-01', '2026-07-01')"
    )


ACADEMY_LIST = (
    "<table><tr search_attribute='Fire Academy'>"
    "<td><img building_id='4951748' src='/img/fire.png' alt='Fire'/></td>"
    "<td><a href='/buildings/4951748' class='btn btn-success'>"
    "Start a new training course</a></td></tr></table>"
)
ACADEMY_PAGE = (
    "<form action='/buildings/4951748/education' method='post'>"
    "<input type='hidden' name='authenticity_token' value='tok'/>"
    "<select name='building_rooms_use'><option value='1'>1</option>"
    "<option value='2'>2</option></select>"
    "<select name='alliance[cost]'><option value='0'>Free</option></select>"
    "<select name='education_select'><option value='12'>HazMat</option></select>"
    "<input type='submit' value='Educate'/></form>"
)


def _service(db, dry_run):
    svc = TrainingsService.__new__(TrainingsService)
    # minimal init without the real client wiring
    from fra_bot.db.repos import (
        BoardDeletionRepo,
        BoardRepo,
        MemberPrefsRepo,
        MembersRepo,
        RemindersRepo,
        RunsRepo,
        StateRepo,
    )
    from fra_bot.mc.board import BoardClient

    cfg = _cfg(dry_run)
    client = FakeClient({
        "/verband/gebauede": ACADEMY_LIST,
        "/buildings/4951748": ACADEMY_PAGE,
    })
    svc.cfg = cfg
    svc.client = client
    svc.board = BoardClient(client)
    svc.board_repo = BoardRepo(db)
    svc.requests = AutomationRepo(db)
    svc.members = MembersRepo(db)
    svc.prefs = MemberPrefsRepo(db)
    svc.runs = RunsRepo(db)
    svc.state = StateRepo(db)
    svc.deletions = BoardDeletionRepo(db)
    svc.reminders = RemindersRepo(db)
    svc._auto = cfg.automation.training
    return svc, client


class _GuideBoard:
    """Records guide find/create/edit/delete calls to test find-or-edit."""

    def __init__(self, *, existing=None, order_ids=None):
        self.existing = existing
        # {marker: id|None} the order check sees; None -> return the five posts
        # already in canonical order (so the repair is a no-op for plain tests).
        self.order_ids = order_ids
        self.created: list[tuple[int, str]] = []
        self.edited: list[tuple[int, str]] = []
        self.deleted: list[tuple[int, int]] = []

    async def find_bot_post(self, thread_id, marker, *, max_pages=None):
        return self.existing

    async def find_bot_posts(self, thread_id, markers, *, max_pages=None):
        if self.order_ids is not None:
            return {m: self.order_ids.get(m) for m in markers}
        return {m: 100 + i for i, m in enumerate(markers)}  # already in order

    async def create_post_get_id(self, thread_id, content):
        self.created.append((int(thread_id), content))
        return 77

    async def edit_post(self, post_id, content):
        self.edited.append((int(post_id), content))
        return True

    async def delete_post(self, thread_id, post_id):
        self.deleted.append((int(thread_id), int(post_id)))
        return True


async def test_parse_request_detects_training(db):
    svc, _ = _service(db, dry_run=True)
    post = BoardPost(1, "Alice", 42, "t", "Please open a HazMat training")
    req = await svc.parse_request(post)
    assert req is not None
    payload = json.loads(req["payload"])
    assert payload["trainings"][0]["name"] == "HazMat"


async def test_parse_request_ignores_chatter(db):
    svc, _ = _service(db, dry_run=True)
    post = BoardPost(1, "Alice", 42, "t", "thanks everyone!")
    assert await svc.parse_request(post) is None


async def test_execute_dry_run_reaches_done_without_posting(db):
    svc, client = _service(db, dry_run=True)
    repo = svc.requests
    rid = await repo.create(
        kind="training", thread_id=5935, post_id=1,
        requester_name="Alice", requester_mc_id=42,
        payload=json.dumps({
            "trainings": [{"discipline": "fire", "name": "HazMat", "duration": 3}],
            "ambiguous": [],
        }),
    )
    await repo.claim(rid)
    request = await repo.get(rid)
    await svc.execute_request(request, announce=True)

    row = await repo.get(rid)
    assert row["status"] == "done"
    assert client.posts == []  # dry-run performed NO education POST


async def test_dry_run_board_reply_says_would_open(db):
    """Dry-run feedback still posts to the board, but must be honest: it
    says what WOULD happen instead of claiming a class was opened."""
    svc, _ = _service(db, dry_run=True)
    svc.cfg.automation.reply_to_board = True
    replies: list[str] = []

    class _Recorder:
        async def post_reply(self, thread_id, content):
            replies.append(content)
            return True

        async def find_bot_post(self, thread_id, marker, *, max_pages=None):
            return None

    svc.board = _Recorder()
    rid = await svc.requests.create(
        kind="training", thread_id=5935, post_id=8,
        requester_name="Alice", requester_mc_id=42,
        payload=json.dumps({
            "trainings": [{"discipline": "fire", "name": "HazMat", "duration": 3}],
            "ambiguous": [],
        }),
    )
    await svc.requests.claim(rid)
    await svc.execute_request(await svc.requests.get(rid), announce=True)

    assert replies, "dry-run must still post board feedback"
    text = "\n".join(replies)
    assert "dry-run" in text and "Would open" in text
    assert "nothing was started" in text
    assert "Opened:" not in text          # never claims a real open


async def test_busy_retry_is_bounded_with_backoff(db):
    """A request that can't proceed (no academy of that discipline) must
    retry with a bumped attempt count and a future next_attempt_at — so
    MAX_ATTEMPTS eventually ends it instead of re-walking the academy list
    on every poll forever."""
    svc, _ = _service(db, dry_run=True)   # list only contains a FIRE academy
    repo = svc.requests
    rid = await repo.create(
        kind="training", thread_id=5935, post_id=2,
        requester_name="Alice", requester_mc_id=42,
        payload=json.dumps({
            "trainings": [{"discipline": "police", "name": "SWAT", "duration": 5}],
            "ambiguous": [],
        }),
    )
    await repo.claim(rid)
    await svc.execute_request(await repo.get(rid), announce=True)

    row = await repo.get(rid)
    assert row["status"] == "waiting"
    assert row["attempts"] == 1                        # bumped -> cap reachable
    assert row["next_attempt_at"] is not None          # backed off, not next poll
    import datetime as dt
    assert row["next_attempt_at"] > dt.datetime.now(dt.timezone.utc).isoformat()


async def test_execute_live_posts_education_form(db):
    # A verified academy page whose classroom count drops after the POST.
    after_page = ACADEMY_PAGE.replace(
        "<option value='2'>2</option>", ""  # only 1 room now -> count dropped
    )
    svc, client = _service(db, dry_run=False)
    # After the POST, re-fetching the academy shows fewer rooms.
    client.pages["/buildings/4951748"] = ACADEMY_PAGE
    calls = {"n": 0}
    orig_fetch = client.fetch_page

    async def fetch(path, *, referer=None):
        if path == "/buildings/4951748":
            calls["n"] += 1
            return ACADEMY_PAGE if calls["n"] == 1 else after_page
        return await orig_fetch(path, referer=referer)

    client.fetch_page = fetch

    repo = svc.requests
    rid = await repo.create(
        kind="training", thread_id=5935, post_id=1,
        requester_name="Alice", requester_mc_id=42,
        payload=json.dumps({
            "trainings": [{"discipline": "fire", "name": "HazMat", "duration": 3}],
            "ambiguous": [],
        }),
    )
    await repo.claim(rid)
    await svc.execute_request(await repo.get(rid), announce=True)

    assert len(client.posts) == 1
    assert client.posts[0][0] == "/buildings/4951748/education"
    row = await repo.get(rid)
    assert row["status"] == "done"


# -- Discord-sourced requests (thread_id = 0) --------------------------------

async def test_reply_for_skips_discord_source(db):
    svc, _ = _service(db, dry_run=False)
    svc.cfg.automation.reply_to_board = True
    sent: list[str] = []

    class _Recorder:
        async def post_reply(self, thread_id, content):
            sent.append(content)
            return True

        async def find_bot_post(self, thread_id, marker, *, max_pages=None):
            return None

    svc.board = _Recorder()
    await svc.reply_for({"thread_id": 5935}, "to the board")
    await svc.reply_for({"thread_id": 0}, "never to the board")
    assert sent == ["to the board"]


async def test_failed_board_reply_is_recorded_for_the_operator(db):
    # A reply the forum refuses must not vanish into the log file: the
    # failure lands in state, where `!fra automation` surfaces it.
    import json as _json

    svc, _ = _service(db, dry_run=False)
    svc.cfg.automation.reply_to_board = True

    class _NoToken:
        last_error = "no reply form/token on the thread"

        async def post_reply(self, thread_id, content):
            return False

    svc.board = _NoToken()
    await svc.reply("hello board")
    raw = await svc.state.get("board_reply_last_failure:training")
    assert raw is not None
    assert "token" in _json.loads(raw)["detail"]

    # A later SUCCESSFUL reply clears the recorded failure.
    class _OK:
        last_error = None

        async def post_reply(self, thread_id, content):
            return True

        async def find_bot_post(self, thread_id, marker, *, max_pages=None):
            return None

    svc.board = _OK()
    await svc.reply("hello again")
    assert await svc.state.get("board_reply_last_failure:training") is None


async def test_discord_training_request_schedules_reminder(db):
    """A Discord request (thread 0) with remind=True runs the normal open
    flow and leaves a reminder due when the course should finish; the
    Discord flags survive the payload rewrite."""
    import datetime as dt

    svc, _ = _service(db, dry_run=True)
    rid = await svc.requests.create(
        kind="training", thread_id=0, post_id=999,
        requester_name="Alice", requester_mc_id=None,
        payload=json.dumps({
            "trainings": [{"discipline": "fire", "name": "HazMat", "duration": 3}],
            "ambiguous": [],
            "discord_user_id": 42, "channel_id": 7, "remind": True,
        }),
    )
    await svc.requests.claim(rid)
    await svc.execute_request(await svc.requests.get(rid), announce=True)

    row = await svc.requests.get(rid)
    assert row["status"] == "done"
    assert json.loads(row["payload"])["discord_user_id"] == 42   # flags kept
    async with db.conn.execute("SELECT * FROM training_reminders") as cur:
        reminders = await cur.fetchall()
    assert len(reminders) == 1
    r = reminders[0]
    assert r["training"] == "HazMat" and r["discord_user_id"] == 42
    soon = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)).isoformat()
    assert r["due_at"] > soon                                    # ~3 days out


async def test_reminders_repo_due_and_mark(db):
    import datetime as dt

    from fra_bot.db.repos import RemindersRepo

    repo = RemindersRepo(db)
    now = dt.datetime.now(dt.timezone.utc)
    a = await repo.add(
        discord_user_id=1, channel_id=2, training="X",
        due_at=(now - dt.timedelta(hours=1)).isoformat(),
    )
    await repo.add(
        discord_user_id=1, channel_id=2, training="Y",
        due_at=(now + dt.timedelta(hours=1)).isoformat(),
    )
    due = await repo.due()
    assert [r["training"] for r in due] == ["X"]                 # only the past one
    await repo.mark_posted(a)
    assert await repo.due() == []


class _SeqBoard:
    """Board stub whose posts can be appended between polls."""

    def __init__(self):
        self.posts = []
        self._page = SimpleNamespace(current_user_id=999)

    async def fetch_new_posts(self, thread_id, last_seen):
        fresh = [p for p in self.posts if p.post_id > (last_seen or 0)]
        return self._page, fresh


async def test_poll_executes_queue_even_when_board_is_broken(db):
    """THE starvation fix: a Discord-sourced request must execute even when
    the board thread is unreachable — before, the scan error aborted the poll
    ahead of _execute_ready and the request hung 'pending' forever."""
    from fra_bot.mc.errors import FetchError

    svc, _ = _service(db, dry_run=True)

    class _BrokenBoard:
        async def fetch_new_posts(self, thread_id, last_seen):
            raise FetchError("/alliance_threads/5935", 403)

    svc.board = _BrokenBoard()
    rid = await svc.requests.create(
        kind="training", thread_id=0, post_id=1234,
        requester_name="Alice", requester_mc_id=None,
        payload=json.dumps({
            "trainings": [{"discipline": "fire", "name": "HazMat", "duration": 3}],
            "ambiguous": [], "discord_user_id": 42, "channel_id": 7,
            "remind": False,
        }),
    )
    await svc.poll()                                  # board raises inside
    row = await svc.requests.get(rid)
    assert row["status"] == "done"                    # queue still ran


async def test_first_post_on_initially_empty_thread_is_processed(db):
    """An empty thread's first poll is the baseline; the FIRST real post that
    arrives later must be processed — not swallowed as baseline again."""
    svc, _ = _service(db, dry_run=True)
    board = _SeqBoard()
    svc.board = board

    await svc.poll()                                   # empty thread: baseline
    board.posts.append(SimpleNamespace(
        post_id=101, author_name="Bob", author_mc_id=7,
        raw_timestamp="t", content="HazMat please",
    ))
    await svc.poll()                                   # first real post

    rows = await svc.requests.recent()
    assert len(rows) == 1
    assert rows[0]["status"] == "done"                 # processed (dry-run)


# -- board guide: find-or-edit, never duplicate -----------------------------

async def test_training_guide_creates_all_sections_then_skips(db):
    from fra_bot.services.trainings import _AGENCY_ORDER

    svc, _ = _service(db, dry_run=True)
    svc.cfg.automation.reply_to_board = True
    board = _GuideBoard(existing=None)
    svc.board = board
    await svc._ensure_guide()
    # Overview + one post per agency, each small enough for the forum.
    assert len(board.created) == 1 + len(_AGENCY_ORDER)
    assert board.created[0][1].startswith("[FRA] 📋 How to request a TRAINING")
    assert "[b]Training Request Guide[/b]" in board.created[0][1]
    assert "short [code]" in board.created[0][1]   # overview names the codes
    fire_post = board.created[1][1]
    assert fire_post.startswith("[FRA] 📋 Fire Station training request text")
    assert "- [HAZ] HazMat (3 days)" in fire_post
    assert ("- [LGTF] Fire Station - Lifeguard Training (5 days) "
            "- opens Lifeguard Training") in fire_post
    # EMS Mobile Command resolves to the EMS academy by preference, so
    # the fire section keeps the prefix form while the EMS section lists
    # the bare name.
    assert "- [EMCF] Fire Station - EMS Mobile Command (7 days)" in fire_post
    ems_post = board.created[3][1]
    assert ems_post.startswith("[FRA] 📋 EMS training request text")
    assert "- [EMC] EMS Mobile Command (7 days)" in ems_post
    assert "EMS - EMS Mobile Command" not in ems_post
    assert all(len(content) < 2000 for _, content in board.created)
    assert await svc.state.get(svc._guide_id_key()) == "77"
    assert await svc.state.get(svc._section_id_key("fire")) == "77"
    # Same content next poll: no duplicates, no needless edits.
    await svc._ensure_guide()
    assert len(board.created) == 1 + len(_AGENCY_ORDER)
    assert board.edited == []


async def test_training_guide_edits_existing_instead_of_duplicating(db):
    svc, _ = _service(db, dry_run=True)
    svc.cfg.automation.reply_to_board = True
    board = _GuideBoard(existing=91)                   # every marker already posted
    svc.board = board
    await svc._ensure_guide()
    assert board.created == []                         # found -> edit, never create
    assert len(board.edited) == 5 and board.edited[0][0] == 91
    assert await svc.state.get(svc._guide_id_key()) == "91"


async def test_training_guide_suppressed_when_replies_off(db):
    svc, _ = _service(db, dry_run=True)                # cfg default: reply_to_board=False
    board = _GuideBoard(existing=None)
    svc.board = board
    await svc._ensure_guide()
    assert board.created == [] and board.edited == []


async def test_training_overview_has_availability_and_timestamp(db):
    import json as _json

    import fra_bot.services.trainings as tr

    svc, _ = _service(db, dry_run=True)
    # The overview renders from the availability CACHE (the hourly job
    # fills it) — never by walking the academies itself.
    await svc.state.set(tr.AVAILABILITY_STATE_KEY, _json.dumps({
        "counts": {"fire": 2}, "complete": {"fire": True}, "at": 999,
    }))
    desired = await svc._overview_content(now_epoch=1000.0)
    assert desired.startswith("[FRA] 📋 How to request a TRAINING")
    assert "[b]Current academy availability[/b]" in desired
    assert "Last updated:" in desired
    assert "🚒 Fire Station: 2 classes" in desired


async def test_force_guide_creates_and_reports_sections(db):
    svc, _ = _service(db, dry_run=True)
    svc.cfg.automation.reply_to_board = True
    board = _GuideBoard(existing=None)
    svc.board = board
    line = await svc.force_guide()
    assert line.startswith("✅")
    for part in ("overview #77", "fire #77", "police #77", "ems #77", "coastal #77"):
        assert part in line
    assert len(board.created) == 5 and board.deleted == []


async def test_force_guide_repost_deletes_then_recreates(db):
    svc, _ = _service(db, dry_run=True)
    svc.cfg.automation.reply_to_board = True
    board = _GuideBoard(existing=None)
    svc.board = board
    await svc.state.set(svc._guide_id_key(), "55")       # buried overview
    await svc.state.set(svc._section_id_key("fire"), "56")
    line = await svc.force_guide(repost=True)
    assert (5935, 55) in board.deleted                   # old posts removed
    assert (5935, 56) in board.deleted
    assert len(board.created) == 5                       # fresh set at the bottom
    assert line.startswith("✅") and "overview #77" in line


async def test_force_guide_is_quick_and_arms_availability_refresh(db):
    """The forced sync must not spend minutes walking academy pages: it
    posts with an availability placeholder and clears the refresh marker so
    the next poll fills the numbers in."""
    svc, _ = _service(db, dry_run=True)
    svc.cfg.automation.reply_to_board = True
    board = _GuideBoard(existing=None)
    svc.board = board
    calls = {"n": 0}
    orig = svc._collect_availability

    async def counting():
        calls["n"] += 1
        return await orig()

    svc._collect_availability = counting
    line = await svc.force_guide()
    assert line.startswith("✅")
    assert calls["n"] == 0                              # no walk during force
    overview = board.created[0][1]
    assert "being refreshed" in overview                # placeholder shown
    # Refresh marker cleared; the guide itself NEVER walks — the hourly
    # availability job fills the cache, and the next guide rebuild
    # renders those numbers.
    assert await svc.state.get(svc._guide_refreshed_key()) is None
    await svc.refresh_availability()
    assert calls["n"] == 1                              # the job walked, once
    await svc._ensure_guide()
    assert calls["n"] == 1                              # the guide did not
    assert board.edited and "🚒 Fire Station: 2 classes" in board.edited[-1][1]


async def test_force_guide_reports_failure_reason(db):
    """A section that can't post must say WHY (e.g. no reply form)."""
    svc, _ = _service(db, dry_run=True)
    svc.cfg.automation.reply_to_board = True

    class _DeadBoard:
        last_error = None

        async def find_bot_post(self, thread_id, marker, *, max_pages=None):
            return None

        async def find_bot_posts(self, thread_id, markers, *, max_pages=None):
            return {m: None for m in markers}

        async def create_post_get_id(self, thread_id, content):
            self.last_error = (
                "no reply form/token on the thread — can the bot's "
                "MissionChief account post there?"
            )
            return None

        async def edit_post(self, post_id, content):
            return False

        async def delete_post(self, thread_id, post_id):
            return True

    svc.board = _DeadBoard()
    line = await svc.force_guide()
    assert "❌" in line and "overview ❌" in line
    assert "no reply form/token" in line                # the actual reason


async def test_force_guide_reports_replies_off(db):
    svc, _ = _service(db, dry_run=True)                # reply_to_board=False
    line = await svc.force_guide()
    assert "reply_to_board is off" in line


async def test_training_guide_skips_availability_fetch_when_throttled(db):
    """The expensive availability walk must NOT run on quiet polls: with the
    overview up-to-date and inside the refresh window, _ensure_guide returns
    before the availability content is ever built."""
    import hashlib

    from fra_bot.mc.board import guide_now
    from fra_bot.services.trainings import _AGENCY_ORDER, _discipline_guide

    svc, _ = _service(db, dry_run=True)
    svc.cfg.automation.reply_to_board = True
    board = _GuideBoard(existing=None)
    svc.board = board
    calls = {"n": 0}
    orig = svc._collect_availability

    async def counting():
        calls["n"] += 1
        return await orig()

    svc._collect_availability = counting

    # Prime state: every post exists, signatures current, refreshed just now.
    now = repr(guide_now())
    signature = hashlib.sha1(svc.guide_body().encode("utf-8")).hexdigest()[:12]
    await svc.state.set(svc._guide_id_key(), "77")
    await svc.state.set(svc._guide_hash_key(), signature)
    await svc.state.set(svc._guide_refreshed_key(), now)
    for key in _AGENCY_ORDER:
        sig = hashlib.sha1(_discipline_guide(key).encode("utf-8")).hexdigest()[:12]
        await svc.state.set(svc._section_id_key(key), "78")
        await svc.state.set(svc._section_hash_key(key), sig)
        await svc.state.set(svc._section_refreshed_key(key), now)

    await svc._ensure_guide()
    assert calls["n"] == 0                              # nothing fetched
    assert board.edited == [] and board.created == []   # nothing written

    # Push the overview's refresh outside the window -> it rebuilds ONCE
    # from the cache (never walking); the static agency posts stay put.
    await svc.state.set(svc._guide_refreshed_key(), repr(guide_now() - 7200))
    await svc._ensure_guide()
    assert calls["n"] == 0
    assert board.edited == [(77, await svc._overview_content(0.0))] or (
        len(board.edited) == 1 and board.edited[0][0] == 77
    )


def _guide_markers():
    from fra_bot.services.trainings import (
        GUIDE_MARKER, _AGENCY_ORDER, _section_marker,
    )
    return [GUIDE_MARKER] + [_section_marker(k) for k in _AGENCY_ORDER]


async def test_guide_order_leaves_ordered_posts_untouched(db):
    from fra_bot.mc.board import guide_now

    svc, _ = _service(db, dry_run=True)
    svc.cfg.automation.reply_to_board = True
    order = {m: 10 + i for i, m in enumerate(_guide_markers())}  # strictly increasing
    board = _GuideBoard(order_ids=order)
    svc.board = board
    await svc._maybe_repair_guide_order(guide_now())
    assert board.deleted == []  # already in order -> no rebuild


async def test_guide_order_rebuilds_when_out_of_order(db):
    from fra_bot.mc.board import guide_now

    svc, _ = _service(db, dry_run=True)
    svc.cfg.automation.reply_to_board = True
    markers = _guide_markers()
    # Police (12) sits BEFORE Fire (20): a post was deleted and reposted at the
    # bottom, breaking the canonical order.
    order = {markers[0]: 10, markers[1]: 20, markers[2]: 12,
             markers[3]: 13, markers[4]: 14}
    # Prime stored ids so the rebuild must clear them.
    await svc.state.set(svc._guide_id_key(), "10")
    board = _GuideBoard(order_ids=order)
    svc.board = board
    await svc._maybe_repair_guide_order(guide_now())
    # Every surviving guide post is deleted so the ensure pass recreates them
    # top-to-bottom in order; bookkeeping is cleared.
    assert sorted(pid for _, pid in board.deleted) == [10, 12, 13, 14, 20]
    assert await svc.state.get(svc._guide_id_key()) is None


async def test_guide_order_rebuilds_when_a_post_is_missing(db):
    from fra_bot.mc.board import guide_now

    svc, _ = _service(db, dry_run=True)
    svc.cfg.automation.reply_to_board = True
    markers = _guide_markers()
    order = {markers[0]: 10, markers[1]: 11, markers[2]: None,  # EMS deleted
             markers[3]: 13, markers[4]: 14}
    board = _GuideBoard(order_ids=order)
    svc.board = board
    await svc._maybe_repair_guide_order(guide_now())
    assert sorted(pid for _, pid in board.deleted) == [10, 11, 13, 14]


async def test_guide_order_check_is_throttled(db):
    from fra_bot.mc.board import guide_now

    svc, _ = _service(db, dry_run=True)
    svc.cfg.automation.reply_to_board = True
    board = _GuideBoard(order_ids={})  # every marker missing -> would rebuild
    svc.board = board
    now = guide_now()
    await svc.state.set(svc._guide_order_key(), repr(now))  # just checked
    await svc._maybe_repair_guide_order(now + 60)            # 1 min later
    assert board.deleted == []  # throttled: no board walk, no rebuild


async def test_live_success_reply_uses_reference_format_and_sends_pm(db):
    """Board success: the reply follows the reference bot's structure and
    the requester gets an in-game PM (board posts have no Discord id)."""
    after_page = ACADEMY_PAGE.replace("<option value='2'>2</option>", "")
    svc, client = _service(db, dry_run=False)
    svc.cfg.automation.reply_to_board = True
    compose = (
        "<form action='/messages' method='post'>"
        "<input type='hidden' name='authenticity_token' value='tok'/>"
        "<input type='text' name='message[recipient]' value=''/>"
        "<input type='text' name='message[subject]' value=''/>"
        "<textarea name='message[body]'></textarea></form>"
    )
    calls = {"n": 0}
    orig_fetch = client.fetch_page

    async def fetch(path, *, referer=None):
        if path == "/buildings/4951748":
            calls["n"] += 1
            return ACADEMY_PAGE if calls["n"] == 1 else after_page
        if path == "/messages/new":
            return compose
        return await orig_fetch(path, referer=referer)

    client.fetch_page = fetch
    replies: list[str] = []

    class _Board:
        async def post_reply(self, thread_id, content):
            replies.append(content)
            return True

        async def find_bot_post(self, thread_id, marker, *, max_pages=None):
            return None

    svc.board = _Board()
    rid = await svc.requests.create(
        kind="training", thread_id=5935, post_id=11,
        requester_name="Alice", requester_mc_id=42,
        payload=json.dumps({
            "trainings": [{"discipline": "fire", "name": "HazMat", "duration": 3}],
            "ambiguous": [],
        }),
    )
    await svc.requests.claim(rid)
    await svc.execute_request(await svc.requests.get(rid), announce=True)

    text = "\n".join(replies)
    assert "Training request processed for Alice." in text
    assert "- HazMat: opened 1 class in academy 4951748" in text
    assert "Where to find and join the class:" in text
    assert "https://www.missionchief.com/buildings/4951748" in text

    # One education POST + one in-game PM.
    pm_posts = [p for p in client.posts if p[0] == "/messages"]
    assert len(pm_posts) == 1
    assert pm_posts[0][1]["message[recipient]"] == "Alice"
    assert "started automatically" in pm_posts[0][1]["message[body]"]


async def test_all_failed_reply_uses_could_not_be_processed(db):
    """When nothing can be opened at all, the reference bot's error format
    is used instead of the processed format."""
    svc, _ = _service(db, dry_run=True)
    svc.cfg.automation.reply_to_board = True
    replies: list[str] = []

    class _Board:
        async def post_reply(self, thread_id, content):
            replies.append(content)
            return True

        async def find_bot_post(self, thread_id, marker, *, max_pages=None):
            return None

    svc.board = _Board()
    rid = await svc.requests.create(
        kind="training", thread_id=5935, post_id=12,
        requester_name="Alice", requester_mc_id=42,
        payload=json.dumps({
            "trainings": [],
            "ambiguous": [{"name": "Lifeguard Training",
                           "disciplines": ["fire", "coastal"]}],
        }),
    )
    await svc.requests.claim(rid)
    await svc.execute_request(await svc.requests.get(rid), announce=True)

    assert replies
    assert "Training request could not be processed for Alice." in replies[0]
    assert "exists in multiple academy types" in replies[0]
    assert "Fire Station - Lifeguard Training" in replies[0]


# -- multi-class requests (Discord: up to 4 copies of one course) ------------

async def test_clamp_class_count_bounds():
    from fra_bot.services.trainings import clamp_class_count

    assert clamp_class_count(0) == 1
    assert clamp_class_count(1) == 1
    assert clamp_class_count("3") == 3
    assert clamp_class_count(9) == 4       # MAX_CLASSES_PER_REQUEST
    assert clamp_class_count(None) == 1
    assert clamp_class_count("junk") == 1


async def test_multi_class_request_opens_every_copy_once(db):
    """count=3 opens the course three times but schedules ONE reminder
    (the copies share start + duration)."""
    svc, _ = _service(db, dry_run=True)
    rid = await svc.requests.create(
        kind="training", thread_id=0, post_id=1,
        requester_name="Alice", requester_mc_id=None,
        payload=json.dumps({
            "trainings": [{"discipline": "fire", "name": "HazMat",
                           "duration": 3, "count": 3}],
            "ambiguous": [],
            "discord_user_id": 42, "channel_id": 7, "remind": True,
        }),
    )
    await svc.requests.claim(rid)
    await svc.execute_request(await svc.requests.get(rid), announce=True)

    row = await svc.requests.get(rid)
    assert row["status"] == "done"
    results = json.loads(row["payload"])["results"]
    assert [r["outcome"] for r in results] == ["opened"] * 3
    async with db.conn.execute("SELECT * FROM training_reminders") as cur:
        assert len(await cur.fetchall()) == 1


async def test_multi_class_parks_the_remainder_when_rooms_run_out(db):
    """count=2 with one free room: the first copy opens (verified by the
    room-count drop), the second finds no room and is parked with its
    remaining count for the next pass."""
    one_room = ACADEMY_PAGE.replace("<option value='2'>2</option>", "")
    no_rooms = one_room.replace("<option value='1'>1</option>", "")
    svc, client = _service(db, dry_run=False)
    calls = {"n": 0}
    orig_fetch = client.fetch_page

    async def fetch(path, *, referer=None):
        if path == "/buildings/4951748":
            calls["n"] += 1
            return one_room if calls["n"] == 1 else no_rooms
        return await orig_fetch(path, referer=referer)

    client.fetch_page = fetch
    rid = await svc.requests.create(
        kind="training", thread_id=0, post_id=2,
        requester_name="Alice", requester_mc_id=None,
        payload=json.dumps({
            "trainings": [{"discipline": "fire", "name": "HazMat",
                           "duration": 3, "count": 2}],
            "ambiguous": [],
            "discord_user_id": 42, "channel_id": 7,
        }),
    )
    await svc.requests.claim(rid)
    await svc.execute_request(await svc.requests.get(rid), announce=True)

    assert len(client.posts) == 1          # only the first copy was posted
    row = await svc.requests.get(rid)
    assert row["status"] == "waiting"
    pending = json.loads(row["payload"])["pending_trainings"]
    assert pending == [{"discipline": "fire", "name": "HazMat", "count": 1}]
    assert "HazMat" in row["status_detail"]


# -- live course harvest (the Discord dropdown must never miss a course) -----

RICH_ACADEMY_PAGE = ACADEMY_PAGE.replace(
    "<select name='education_select'><option value='12'>HazMat</option></select>",
    "<select name='education_select'>"
    "<option value='12'>HazMat</option>"
    "<option value='31'>Brand New Course</option>"
    "<option value='32'>Foam Firefighting Training (2 days)</option>"
    "</select>",
)


async def test_availability_walk_harvests_the_live_course_list(db):
    from fra_bot.db.repos import StateRepo
    from fra_bot.services.trainings import (
        TRAINING_COURSES_STATE_KEY,
        merged_course_catalog,
    )

    svc, client = _service(db, dry_run=True)
    client.pages["/buildings/4951748"] = RICH_ACADEMY_PAGE
    assert await svc._collect_availability() is not None

    raw = await StateRepo(db).get(TRAINING_COURSES_STATE_KEY)
    assert raw is not None
    catalog = await merged_course_catalog(StateRepo(db))
    fire = catalog["fire"]
    # The live dropdown ADDS to the built-in fire list — it never cuts
    # into it. A dropdown is only what ONE academy showed on ONE walk;
    # treating it as the whole truth made a plain "Hazmat" post
    # unrecognised the moment an academy left HazMat out.
    assert {"HazMat", "Brand New Course",
            "Foam Firefighting Training"} <= set(fire)
    assert "Technical Rescue Training" in fire     # built-in, not in the dropdown
    assert fire["HazMat"] == 3                     # days from the built-in catalog
    assert fire["Foam Firefighting Training"] == 2  # days from the "(2 days)" label
    assert fire["Brand New Course"] == 0            # brand new: unknown duration
    # Agencies without an academy in the walk keep the built-in catalog.
    assert catalog["police"]  # non-empty static fallback


async def test_empty_harvest_keeps_the_previous_course_list(db):
    from fra_bot.db.repos import StateRepo
    from fra_bot.services.trainings import merged_course_catalog

    svc, client = _service(db, dry_run=True)
    client.pages["/buildings/4951748"] = RICH_ACADEMY_PAGE
    await svc._collect_availability()
    # A later walk that can't read any academy page must not wipe the list.
    client.pages["/buildings/4951748"] = "<html>maintenance</html>"
    await svc._collect_availability()
    catalog = await merged_course_catalog(StateRepo(db))
    assert "Brand New Course" in catalog["fire"]


async def test_board_parse_uses_the_live_catalog_and_counts(db):
    """A board post naming a live-harvested course (absent from the
    built-in list) parses into a request with its copy count."""
    from fra_bot.db.repos import StateRepo
    from fra_bot.services.trainings import TRAINING_COURSES_STATE_KEY

    await StateRepo(db).set(TRAINING_COURSES_STATE_KEY, json.dumps({
        "courses": {"fire": {"Technical Rescue Training": 4}}, "at": 1,
    }))
    svc, _ = _service(db, dry_run=True)
    request = await svc.parse_request(BoardPost(
        post_id=1, author_name="Alice", author_mc_id=42,
        raw_timestamp="", content="3x Technical Rescue Training",
    ))
    assert request is not None
    payload = json.loads(request["payload"])
    assert payload["trainings"] == [{
        "discipline": "fire", "name": "Technical Rescue Training",
        "duration": 4, "count": 3,
    }]


async def test_a_partial_harvest_cannot_unlearn_a_built_in_course(db):
    """The live bug: one fire academy's dropdown listed Lifeguard Training
    and Mobile command but not HazMat, and because the harvest REPLACED
    the fire list, a plain "Hazmat" board post came back as "Training
    request not recognized" with three unrelated suggestions."""
    from fra_bot.db.repos import StateRepo
    from fra_bot.services.trainings import TRAINING_COURSES_STATE_KEY

    await StateRepo(db).set(TRAINING_COURSES_STATE_KEY, json.dumps({
        "courses": {"fire": {"Lifeguard Training": 3, "Mobile command": 3}},
        "at": 1,
    }))
    svc, _ = _service(db, dry_run=True)
    request = await svc.parse_request(BoardPost(
        post_id=1, author_name="Gregsmith001222", author_mc_id=42,
        raw_timestamp="", content="Hazmat",
    ))
    assert request is not None
    payload = json.loads(request["payload"])
    assert payload["trainings"] == [{
        "discipline": "fire", "name": "HazMat", "duration": 3, "count": 1,
    }]


async def test_every_guide_course_survives_any_harvest(db):
    """The reply that started this said "the guide posts above list the
    exact names to use" — while refusing a name off that very guide. The
    guide is built from the built-in catalogue, so the parser's catalogue
    must always contain it, whatever a walk happened to see."""
    from fra_bot.db.repos import StateRepo
    from fra_bot.mc.trainings_catalog import DISCIPLINES
    from fra_bot.services.trainings import (
        TRAINING_COURSES_STATE_KEY,
        merged_course_catalog,
    )

    # A harvest that saw exactly one course per agency — the worst case.
    await StateRepo(db).set(TRAINING_COURSES_STATE_KEY, json.dumps({
        "courses": {key: {next(iter(courses)): 1}
                    for key, courses in DISCIPLINES.items()},
        "at": 1,
    }))
    catalog = await merged_course_catalog(StateRepo(db))
    for key, courses in DISCIPLINES.items():
        assert set(courses) <= set(catalog[key])


async def test_find_academies_uses_api_type_id(db):
    import json
    svc, _ = _service(db, dry_run=True)
    # A coastal academy (type 24) with NO list-page start button — the API
    # type-id must still find it; a fire station (type 0) is ignored.
    svc.client = FakeClient({
        "/api/buildings": json.dumps([
            {"id": 700, "building_type": 24, "latitude": 1.0, "longitude": 2.0},
            {"id": 701, "building_type": 0, "latitude": 1.0, "longitude": 2.0},
        ]),
    })
    academies = await svc._find_academies("coastal")
    assert [a.building_id for a in academies] == [700]
    assert academies[0].discipline == "coastal"


async def test_find_academies_falls_back_to_list_scrape(db):
    # No usable /api/buildings JSON → the alliance-buildings scrape still finds
    # the fire academy (it has a list-page start button).
    svc, _ = _service(db, dry_run=True)
    academies = await svc._find_academies("fire")
    assert [a.building_id for a in academies] == [4951748]


async def test_find_academies_unions_api_and_alliance_list(db):
    # /api/buildings only lists OUR OWN buildings; academies built by other
    # alliance members appear only on /verband/gebauede. Both must be found —
    # the old API-first short-circuit hid the alliance list entirely.
    import json
    svc, _ = _service(db, dry_run=True)
    svc.client = FakeClient({
        "/api/buildings": json.dumps([
            {"id": 700, "building_type": 4, "latitude": 1.0, "longitude": 2.0},
        ]),
        "/verband/gebauede": ACADEMY_LIST,  # fire academy 4951748 (preferred)
    })
    academies = await svc._find_academies("fire")
    # Preferred (from config) sorts first; both sources contribute.
    assert [a.building_id for a in academies] == [4951748, 700]


async def test_find_academies_sees_coordinate_less_api_academy(db):
    # An /api/buildings record without lat/lon must still count as an
    # academy — the coordinate filter is for the build dedup, not for us.
    import json
    svc, _ = _service(db, dry_run=True)
    svc.client = FakeClient({
        "/api/buildings": json.dumps([{"id": 700, "building_type": 24}]),
    })
    academies = await svc._find_academies("coastal")
    assert [a.building_id for a in academies] == [700]


async def test_open_training_reports_detection_failure_not_full_classes(db):
    # NO academy found anywhere: the reason must say detection came up
    # empty, not the misleading "classrooms busy?" (members were told
    # classes were full while detection was simply broken).
    from fra_bot.mc.trainings_catalog import TrainingMatch
    svc, _ = _service(db, dry_run=True)
    svc.client = FakeClient({})
    svc._auto.preferred_academies = {}
    match = TrainingMatch(discipline="ems", name="EMT", duration_days=1, count=1)
    outcome = await svc._open_training(match)
    assert outcome["status"] == "busy"
    assert "no ems academy could be found" in outcome["reason"]


async def test_open_training_circuit_open_on_post_is_retry_safe(db):
    # The pacer refuses BEFORE anything is sent, so the outcome must be
    # 'busy' (retry), never 'uncertain' (which burns the copy and tells the
    # member to double-check a class that was never submitted).
    from fra_bot.core.pacing import CircuitOpenError
    from fra_bot.mc.trainings_catalog import TrainingMatch

    class _CircuitClient(FakeClient):
        async def post_form(self, path, data, **kwargs):
            raise CircuitOpenError(0.0)

    svc, _ = _service(db, dry_run=False)
    svc.client = _CircuitClient({
        "/verband/gebauede": ACADEMY_LIST,
        "/buildings/4951748": ACADEMY_PAGE,
    })
    match = TrainingMatch(discipline="fire", name="HazMat", duration_days=3, count=1)
    outcome = await svc._open_training(match)
    assert outcome["status"] == "busy"


async def test_poll_skips_everything_while_disabled(db):
    # The poll job is now ALWAYS registered; the switch is read live inside.
    svc, client = _service(db, dry_run=True)
    fetched = []
    original = client.fetch_page

    async def _spy(path, **kwargs):
        fetched.append(path)
        return await original(path, **kwargs)

    client.fetch_page = _spy
    svc._auto.enabled = False
    await svc.poll()
    assert fetched == []
    svc._auto.enabled = True
    assert svc.poll_enabled is True


async def test_open_training_uses_given_signup_duration(db):
    from fra_bot.mc.trainings_catalog import TrainingMatch
    svc, client = _service(db, dry_run=False)
    match = TrainingMatch(discipline="fire", name="HazMat", duration_days=3, count=1)
    await svc._open_training(match, duration=43200)
    assert client.posts, "expected an education POST"
    assert client.posts[-1][1]["alliance[duration]"] == "43200"


async def test_on_give_up_notifies_member(db):
    import json
    svc, _ = _service(db, dry_run=False)
    replies = []

    async def _rec(request, content):
        replies.append(content)

    svc.reply_for = _rec
    request = {
        "payload": json.dumps({"pending_trainings": [{"name": "HazMat", "count": 1}]}),
        "requester_name": "Alice", "thread_id": 5935, "post_id": 0,
    }
    # No PM could be delivered (the fake game has no compose form), so the
    # member still hears it on the board.
    await svc._on_give_up(request)
    assert replies and "HazMat" in replies[0] and "could not be completed" in replies[0]


async def test_on_give_up_prefers_a_pm(db, monkeypatch):
    import json
    svc, _ = _service(db, dry_run=False)
    replies, sent = [], []

    async def _rec(request, content):
        replies.append(content)

    async def fake_send(client, recipient, subject, body):
        sent.append(body)
        return True

    monkeypatch.setattr("fra_bot.mc.messages.send_ingame_message", fake_send)
    svc.reply_for = _rec
    request = {
        "payload": json.dumps({"pending_trainings": [{"name": "HazMat", "count": 1}]}),
        "requester_name": "Alice", "thread_id": 5935, "post_id": 0,
    }
    await svc._on_give_up(request)
    assert replies == []
    assert "No free classroom became available for: HazMat" in sent[0]
    assert "Ask an admin" in sent[0]


async def test_collect_availability_uses_api_type_id(db):
    import json
    svc, _ = _service(db, dry_run=False)
    api = json.dumps([{"id": 800, "building_type": 24, "latitude": 1.0, "longitude": 2.0}])
    page = (
        "<form action='/buildings/800/education' method='post'>"
        "<input type='hidden' name='authenticity_token' value='tok'/>"
        "<select name='building_rooms_use'><option value='1'>1</option>"
        "<option value='3'>3</option></select>"
        "<select name='alliance[cost]'><option value='0'>Free</option></select>"
        "<select name='education_select'><option value='7'>Ocean Navigation</option></select>"
        "</form>"
    )
    svc.client = FakeClient({"/api/buildings": api, "/buildings/800": page})
    counts = await svc._collect_availability()
    assert counts is not None and counts["coastal"] == 3


async def test_collect_availability_marks_formless_page_incomplete(db):
    # An academy page that fetches fine but has NO parseable education form
    # is "unreadable", not "0 free classrooms" — a fresh false 0 would feed
    # auto-scale a shortage that isn't there.
    import json
    svc, _ = _service(db, dry_run=False)
    api = json.dumps([{"id": 800, "building_type": 24, "latitude": 1.0, "longitude": 2.0}])
    svc.client = FakeClient({
        "/api/buildings": api,
        "/buildings/800": "<html><p>layout changed</p></html>",
    })
    counts = await svc._collect_availability()
    assert counts is not None and counts["coastal"] == 0
    cached = await svc.cached_availability()
    assert cached["complete"]["coastal"] is False


async def test_guide_renders_from_cache_and_never_walks(db, monkeypatch):
    # ROOT CAUSE of the recurring "poll has not run for N min" watchdog
    # alerts: the availability walk (bulk-paced, up to its whole budget)
    # ran INSIDE the poll tick, holding the board-trainings job lock while
    # every scheduled tick skipped. The guide must render from the cache
    # the hourly class-availability job maintains — never walk itself.
    import json as _json

    import fra_bot.services.trainings as tr

    svc, _client = _service(db, dry_run=False)
    await svc.state.set(tr.AVAILABILITY_STATE_KEY, _json.dumps({
        "counts": {"fire": 3}, "complete": {"fire": True}, "at": 1752797640,
    }))

    async def boom():
        raise AssertionError("the guide must not walk the academies")

    monkeypatch.setattr(svc, "_collect_availability", boom)
    content = await svc._overview_content(1753300000.0)  # cache days old
    assert "Current academy availability" in content
    assert "3 classes" in content
    assert "the hourly recount refreshes them" in content

    # A fresh cache renders without the staleness note.
    await svc.state.set(tr.AVAILABILITY_STATE_KEY, _json.dumps({
        "counts": {"fire": 3}, "complete": {"fire": True}, "at": 1753299000,
    }))
    content = await svc._overview_content(1753300000.0)
    assert "3 classes" in content
    assert "recount refreshes" not in content


async def test_board_gate_fails_closed_on_missing_or_unknown_rate(db):
    # The 0%-contributor incident: a member who never SET a donation has
    # no rate on the roster at all, and `rate is not None and rate < min`
    # waved exactly those through. NULL rate = 0% -> refused; a requester
    # the roster doesn't know yet waits for the next members sync.
    svc, _ = _service(db, dry_run=True)

    # NULL rate on the roster -> known 0% -> refused.
    await db.execute(
        "UPDATE members SET contribution_rate = NULL WHERE mc_user_id = 42"
    )
    rid = await svc.requests.create(
        kind="training", thread_id=5935, post_id=1,
        requester_name="Alice", requester_mc_id=42,
        payload=json.dumps({
            "trainings": [{"discipline": "fire", "name": "HazMat", "duration": 3}],
            "ambiguous": [],
        }),
    )
    await svc.requests.claim(rid)
    await svc.execute_request(await svc.requests.get(rid), announce=True)
    row = await svc.requests.get(rid)
    assert row["status"] == "skipped"
    assert "0% is below the required 5%" in row["status_detail"]

    # Not on the stored roster at all -> parked until the sync knows them.
    rid = await svc.requests.create(
        kind="training", thread_id=5935, post_id=2,
        requester_name="Stranger", requester_mc_id=777,
        payload=json.dumps({
            "trainings": [{"discipline": "fire", "name": "HazMat", "duration": 3}],
            "ambiguous": [],
        }),
    )
    await svc.requests.claim(rid)
    await svc.execute_request(await svc.requests.get(rid), announce=True)
    row = await svc.requests.get(rid)
    assert row["status"] == "waiting"
    assert "not on the stored roster" in row["status_detail"]
    assert row["attempts"] == 1 and row["next_attempt_at"] is not None


async def test_low_contribution_reply_says_where_to_change_it(db):
    # A refusal that only names the number sends the member to an admin to
    # ask where the setting lives — the reply carries the click path.
    svc, _ = _service(db, dry_run=True)
    svc.cfg.automation.reply_to_board = True
    replies: list[str] = []

    class _Recorder:
        async def post_reply(self, thread_id, content):
            replies.append(content)
            return True

        async def find_bot_post(self, thread_id, marker, *, max_pages=None):
            return None

    svc.board = _Recorder()
    await db.execute(
        "UPDATE members SET contribution_rate = 0 WHERE mc_user_id = 42"
    )
    rid = await svc.requests.create(
        kind="training", thread_id=5935, post_id=9,
        requester_name="Alice", requester_mc_id=42,
        payload=json.dumps({
            "trainings": [{"discipline": "fire", "name": "HazMat", "duration": 3}],
            "ambiguous": [],
        }),
    )
    await svc.requests.claim(rid)
    await svc.execute_request(await svc.requests.get(rid), announce=True)

    text = "\n".join(replies)
    assert "the minimum is 5%" in text
    assert "How to update your alliance donation" in text
    assert "Show Alliance" in text and "Alliance Funds" in text
    assert "at least 5%" in text


# -- unmatched board posts: a hint instead of silence -----------------------

class _ReplyBoard(_SeqBoard):
    """_SeqBoard that also records the bot's own replies. Guide upkeep runs
    for real here (it only runs with reply_to_board on), so the guide calls
    are stubbed — and kept OUT of ``replies``."""

    def __init__(self):
        super().__init__()
        self.replies: list[str] = []
        self.guide_posts: list[str] = []

    async def post_reply(self, thread_id, content):
        self.replies.append(content)
        return True

    async def find_bot_post(self, thread_id, marker, *, max_pages=None):
        return None

    async def find_bot_posts(self, thread_id, markers, *, max_pages=None):
        return {m: 100 + i for i, m in enumerate(markers)}

    async def create_post_get_id(self, thread_id, content):
        self.guide_posts.append(content)
        return 77

    async def edit_post(self, post_id, content):
        return True


def _hint_service(db, **cfg_kwargs):
    svc, _ = _service(db, dry_run=True)
    cfg = _cfg(True, reply_to_board=True, **cfg_kwargs)
    svc.cfg = cfg
    svc._auto = cfg.automation.training
    board = _ReplyBoard()
    svc.board = board
    return svc, board


async def _post(board, svc, *, content, post_id=101, author="Bob", mc_id=7):
    board.posts.append(SimpleNamespace(
        post_id=post_id, author_name=author, author_mc_id=mc_id,
        raw_timestamp="t", content=content,
    ))
    await svc.poll()


async def test_unrecognized_post_gets_a_hint_with_suggestions(db):
    """The live failure: 'X2 SWOT' produced no request, no reply and no log
    — the member simply never heard back. Now an unmatched post is answered
    once, with the closest course names when we can name them."""
    svc, board = _hint_service(db)
    await svc.poll()                                   # baseline (empty)
    await _post(board, svc, content="x2 Advanced Sandwich Making")

    assert len(board.replies) == 1
    assert "not recognized" in board.replies[0]
    assert "Bob" in board.replies[0]
    # Recorded, so the next poll never repeats the hint.
    await svc.poll()
    assert len(board.replies) == 1


async def test_hint_names_the_course_the_member_probably_meant(db):
    # Close enough to name (the suggestion floor is far below the match
    # threshold), far enough that the matcher itself refuses to guess.
    svc, board = _hint_service(db)
    await svc.poll()
    await _post(board, svc, content="hazmadd stuff")
    assert "Did you mean" in board.replies[0]
    assert "HazMat" in board.replies[0]
    assert await svc.requests.recent() == []           # still no request


async def test_recognized_post_gets_no_hint(db):
    svc, board = _hint_service(db)
    await svc.poll()
    await _post(board, svc, content="X2 SWOT")         # matches SWAT now
    assert not any("not recognized" in r for r in board.replies)
    rows = await svc.requests.recent()
    assert len(rows) == 1
    payload = json.loads(rows[0]["payload"])
    assert payload["trainings"] == [{
        "discipline": "police", "name": "SWAT", "duration": 5, "count": 2,
    }]


async def test_hint_can_be_switched_off(db):
    svc, board = _hint_service(db, hint_when_unmatched=False)
    await svc.poll()
    await _post(board, svc, content="total nonsense here")
    assert board.replies == []


async def test_hint_skips_the_baseline_pass_and_bot_replies(db):
    """History must not be answered retroactively, and the bot must never
    reply to its own [FRA] posts (that would loop)."""
    svc, board = _hint_service(db)
    board.posts.append(SimpleNamespace(
        post_id=50, author_name="Old", author_mc_id=7,
        raw_timestamp="t", content="ancient chatter",
    ))
    await svc.poll()                                   # baseline: records only
    assert board.replies == []

    await _post(board, svc, post_id=51,
                content="[FRA] Training request processed for Alice.")
    assert board.replies == []


async def test_guide_documents_every_accepted_count_form():
    """The guide is the ONLY place members learn the syntax; it must match
    what the parser accepts (it used to show 3x only, while the board is
    full of x2), and must not claim one class per training now that copies
    are honoured."""
    from fra_bot.mc.trainings_catalog import match_trainings
    from fra_bot.services.trainings import _overview_guide

    guide = _overview_guide(5.0)
    for form in ("x2 SWAT", "2x SWAT", "SWAT x2"):
        assert form in guide, form
        matches, _ = match_trainings(form)
        assert [(m.name, m.count) for m in matches] == [("SWAT", 2)], form
    assert "1 class per recognized training" not in guide


class _RecordingClient(FakeClient):
    def __init__(self, pages):
        super().__init__(pages)
        self.fetched = []

    async def fetch_page(self, path, *, referer=None):
        self.fetched.append(path)
        return await super().fetch_page(path, referer=referer)


async def test_alliance_api_is_authoritative_and_skips_the_keyword_scrape(db):
    # The live incident: the /verband/gebauede keyword scrape filed every
    # alliance prison ("police" in the row) as a police academy, so the hourly
    # availability walk fetched 600+ prison pages and never finished. With
    # /api/alliance_buildings answering, academies come by TYPE only and the
    # scrape is not even fetched.
    import json
    svc, _ = _service(db, dry_run=True)
    svc.client = _RecordingClient({
        "/api/buildings": json.dumps([{"id": 700, "building_type": 4}]),
        "/api/alliance_buildings": json.dumps([
            {"id": 800, "building_type": 7},    # police academy
            {"id": 801, "building_type": 10},   # prison — never an academy
            {"id": 802, "building_type": 2},    # hospital
            {"id": 803, "building_type": 19},   # EMS academy
            {"id": 700, "building_type": 4},    # also ours: no duplicate
        ]),
        "/verband/gebauede": ACADEMY_LIST,
    })
    ids = await svc._academy_ids_by_discipline()
    assert ids == {"fire": [700], "police": [800], "ems": [803], "coastal": []}
    assert not any("gebauede" in p for p in svc.client.fetched)

    academies = await svc._find_academies("police")
    assert [a.building_id for a in academies] == [800]
    assert not any("gebauede" in p for p in svc.client.fetched)


async def test_empty_alliance_api_still_falls_back_to_the_scrape(db):
    # An empty alliance list is not a believable answer — fall back rather
    # than report "no academies".
    import json
    svc, _ = _service(db, dry_run=True)
    svc.client = FakeClient({
        "/api/alliance_buildings": json.dumps([]),
        "/verband/gebauede": ACADEMY_LIST,
    })
    academies = await svc._find_academies("fire")
    assert [a.building_id for a in academies] == [4951748]


async def test_open_training_full_academy_is_busy_not_broken(db):
    # A fully booked academy hides its form; that must read as "no free
    # classroom" (busy → retried later), not "has no education form".
    import json
    from fra_bot.mc.trainings_catalog import TrainingMatch
    svc, _ = _service(db, dry_run=True)
    svc._auto.preferred_academies = {}
    svc.client = FakeClient({
        "/api/alliance_buildings": json.dumps([{"id": 700, "building_type": 24}]),
        "/buildings/700": "<p>The classrooms are all full.</p>",
    })
    match = TrainingMatch(discipline="coastal", name="Ocean Navigation",
                          duration_days=5, count=1)
    outcome = await svc._open_training(match)
    assert outcome["status"] == "busy"
    assert "no free classroom" in outcome["reason"]


# -- unlimited requesters: the `!fra classes` override on the board ----------


async def test_unlimited_requester_board_count_is_not_capped(db):
    """A requester on automation.training.unlimited_requesters keeps the
    copy count they typed and the row is marked as an override; everyone
    else stays capped at MAX_CLASSES_PER_REQUEST."""
    svc, _ = _service(db, dry_run=True)
    svc._auto.unlimited_requesters = frozenset({42})

    req = await svc.parse_request(BoardPost(1, "Alice", 42, "t", "x10 HazMat"))
    payload = json.loads(req["payload"])
    assert payload["trainings"][0]["count"] == 10
    assert payload["override"] is True

    req = await svc.parse_request(BoardPost(2, "Bob", 7, "t", "x10 HazMat"))
    payload = json.loads(req["payload"])
    assert payload["trainings"][0]["count"] == 4
    assert "override" not in payload


async def test_override_row_opens_past_the_cap(db):
    svc, client = _service(db, dry_run=True)
    rid = await svc.requests.create(
        kind="training", thread_id=5935, post_id=3,
        requester_name="Alice", requester_mc_id=42,
        payload=json.dumps({
            "trainings": [{"discipline": "fire", "name": "HazMat",
                           "duration": 3, "count": 7}],
            "ambiguous": [], "override": True,
        }),
    )
    await svc.requests.claim(rid)
    await svc.execute_request(await svc.requests.get(rid), announce=True)

    row = await svc.requests.get(rid)
    assert row["status"] == "done"
    results = json.loads(row["payload"])["results"]
    assert [r["outcome"] for r in results] == ["opened"] * 7


async def test_override_row_stops_when_rooms_run_out_without_queueing(db):
    """Like `!fra classes`: one free room for x3 opens one class, then
    stops and reports '1 of 3' — no pending_trainings, no retry."""
    one_room = ACADEMY_PAGE.replace("<option value='2'>2</option>", "")
    no_rooms = one_room.replace("<option value='1'>1</option>", "")
    svc, client = _service(db, dry_run=False)
    calls = {"n": 0}
    orig_fetch = client.fetch_page

    async def fetch(path, *, referer=None):
        if path == "/buildings/4951748":
            calls["n"] += 1
            return one_room if calls["n"] == 1 else no_rooms
        return await orig_fetch(path, referer=referer)

    client.fetch_page = fetch
    replies = []

    async def reply_for(request, content):
        replies.append(content)

    async def no_pm(requester, opened):
        return None

    svc.reply_for = reply_for
    svc._notify_ingame = no_pm
    rid = await svc.requests.create(
        kind="training", thread_id=5935, post_id=4,
        requester_name="Alice", requester_mc_id=42,
        payload=json.dumps({
            "trainings": [{"discipline": "fire", "name": "HazMat",
                           "duration": 3, "count": 3}],
            "ambiguous": [], "override": True,
        }),
    )
    await svc.requests.claim(rid)
    await svc.execute_request(await svc.requests.get(rid), announce=True)

    assert len(client.posts) == 1
    row = await svc.requests.get(rid)
    assert row["status"] == "done"
    assert "pending_trainings" not in json.loads(row["payload"])
    assert "HazMat: opened 1 of 3" in replies[-1]


async def test_override_row_with_no_free_room_fails_instead_of_waiting(db):
    no_rooms = (
        ACADEMY_PAGE.replace("<option value='2'>2</option>", "")
        .replace("<option value='1'>1</option>", "")
    )
    svc, client = _service(db, dry_run=False)
    client.pages["/buildings/4951748"] = no_rooms
    rid = await svc.requests.create(
        kind="training", thread_id=5935, post_id=5,
        requester_name="Alice", requester_mc_id=42,
        payload=json.dumps({
            "trainings": [{"discipline": "fire", "name": "HazMat",
                           "duration": 3, "count": 5}],
            "ambiguous": [], "override": True,
        }),
    )
    await svc.requests.claim(rid)
    await svc.execute_request(await svc.requests.get(rid), announce=True)

    assert client.posts == []
    assert (await svc.requests.get(rid))["status"] == "failed"


async def test_match_trainings_max_count_none_lifts_the_cap():
    from fra_bot.mc.trainings_catalog import match_trainings

    (capped,), _ = match_trainings("x12 HazMat")
    (free,), _ = match_trainings("x12 HazMat", max_count=None)
    assert capped.count == 4
    assert free.count == 12


async def test_harvested_course_gets_a_stable_auto_code(db):
    """A course the game added is matched by its generated code and shown
    with it in the guide; the code never changes on later walks."""
    from fra_bot.db.repos import StateRepo
    from fra_bot.services.trainings import (
        _discipline_guide,
        merged_course_catalog,
        merged_course_codes,
    )

    svc, client = _service(db, dry_run=True)
    client.pages["/buildings/4951748"] = RICH_ACADEMY_PAGE
    await svc._collect_availability()
    codes = await merged_course_codes(StateRepo(db))
    assert codes["BNF"] == ("fire", "Brand New Course")
    assert codes["FFF"] == ("fire", "Foam Firefighting Training")
    # Courses with a static code never get a second one.
    assert ("fire", "HazMat") not in codes.values()

    await svc._collect_availability()
    assert await merged_course_codes(StateRepo(db)) == codes

    request = await svc.parse_request(BoardPost(
        post_id=1, author_name="Alice", author_mc_id=42,
        raw_timestamp="", content="2x bnf",
    ))
    payload = json.loads(request["payload"])
    assert payload["trainings"] == [{
        "discipline": "fire", "name": "Brand New Course",
        "duration": 0, "count": 2,
    }]

    catalog = await merged_course_catalog(StateRepo(db))
    guide = _discipline_guide("fire", catalog, codes)
    assert "- [BNF] Brand New Course" in guide
    assert "- [HAZ] HazMat (3 days)" in guide


async def test_unknown_academy_type_lands_under_other(db):
    """A building type the bot doesn't know that turns out to have an
    education form is an academy: its courses go under "other", in the
    catalog, the codes and the guide sections. The type is probed once."""
    from fra_bot.db.repos import StateRepo
    from fra_bot.services.trainings import (
        merged_course_catalog,
        merged_course_codes,
    )

    svc, _ = _service(db, dry_run=True)
    api = json.dumps([
        {"id": 900, "building_type": 77, "latitude": 1.0, "longitude": 2.0},
        {"id": 901, "building_type": 88, "latitude": 1.0, "longitude": 2.0},
    ])
    page = (
        "<form action='/buildings/900/education' method='post'>"
        "<input type='hidden' name='authenticity_token' value='tok'/>"
        "<select name='building_rooms_use'><option value='1'>1</option>"
        "<option value='2'>2</option></select>"
        "<select name='alliance[cost]'><option value='0'>Free</option></select>"
        "<select name='education_select'>"
        "<option value='5'>Space Rescue (4 days)</option></select>"
        "</form>"
    )
    fetched = []

    class CountingClient(FakeClient):
        async def fetch_page(self, path, *, referer=None):
            fetched.append(path)
            return await super().fetch_page(path, referer=referer)

    svc.client = CountingClient({
        "/api/buildings": api, "/buildings/900": page,
        "/buildings/901": "<html>a hospital-ish page</html>",
    })
    counts = await svc._collect_availability()
    assert counts["other"] == 2

    catalog = await merged_course_catalog(StateRepo(db))
    assert catalog["other"] == {"Space Rescue": 4}
    assert (await merged_course_codes(StateRepo(db)))["SRO"] == (
        "other", "Space Rescue"
    )
    assert "[FRA] 📋 Other training request text" in (
        await svc._guide_markers_in_order()
    )

    academies = await svc._find_academies("other")
    assert [a.building_id for a in academies] == [900]
    # The verdicts are cached: the second lookup probed nothing again.
    assert fetched.count("/buildings/901") == 1


async def test_no_other_section_without_other_courses(db):
    from fra_bot.db.repos import StateRepo
    from fra_bot.services.trainings import merged_course_catalog

    svc, _ = _service(db, dry_run=True)
    assert "other" not in await merged_course_catalog(StateRepo(db))
    assert len(await svc._guide_markers_in_order()) == 5


# ---------------------------------------------------------------------------
# Resumable availability walk
# ---------------------------------------------------------------------------

def _coastal_page(building_id, rooms):
    options = "".join(f"<option value='{n}'>{n}</option>" for n in range(1, rooms + 1))
    return (
        f"<form action='/buildings/{building_id}/education' method='post'>"
        "<input type='hidden' name='authenticity_token' value='tok'/>"
        f"<select name='building_rooms_use'>{options}</select>"
        "<select name='alliance[cost]'><option value='0'>Free</option></select>"
        "<select name='education_select'><option value='7'>Ocean Navigation</option></select>"
        "</form>"
    )


def _three_coastal_academies(svc):
    import json
    api = json.dumps([
        {"id": i, "building_type": 24, "latitude": 1.0, "longitude": 2.0}
        for i in (801, 802, 803)
    ])
    svc.client = FakeClient({
        "/api/buildings": api,
        "/buildings/801": _coastal_page(801, 1),
        "/buildings/802": _coastal_page(802, 2),
        "/buildings/803": _coastal_page(803, 3),
    })
    fetched = []
    orig = svc.client.fetch_page

    async def counting(path, *, referer=None):
        fetched.append(path)
        return await orig(path, referer=referer)

    svc.client.fetch_page = counting
    return fetched


async def test_availability_walk_pauses_on_budget_and_resumes(db, monkeypatch):
    import fra_bot.services.trainings as tr

    svc, _ = _service(db, dry_run=False)
    fetched = _three_coastal_academies(svc)
    # A fake clock: every academy page "takes" 20 minutes, the tick budget
    # is 30, so one tick reads two academies and then pauses.
    clock = {"t": 0.0}
    monkeypatch.setattr(tr.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(tr, "AVAILABILITY_WALK_TICK_BUDGET_S", 30 * 60)
    orig = svc.client.fetch_page

    async def slow(path, *, referer=None):
        if path.startswith("/buildings/"):
            clock["t"] += 20 * 60
        return await orig(path, referer=referer)

    svc.client.fetch_page = slow

    assert await svc._collect_availability() is None          # paused
    assert await svc.cached_availability() is None            # nothing final yet
    assert [p for p in fetched if p.startswith("/buildings/")] == [
        "/buildings/801", "/buildings/802",
    ]

    clock["t"] = 0.0                                          # a new tick
    counts = await svc._collect_availability()
    assert counts is not None and counts["coastal"] == 1 + 2 + 3
    # The resumed tick read ONLY the remaining academy, not the list again.
    assert [p for p in fetched if p.startswith("/buildings/")] == [
        "/buildings/801", "/buildings/802", "/buildings/803",
    ]
    assert fetched.count("/api/buildings") == 1
    assert await svc.state.get(tr.AVAILABILITY_WALK_STATE_KEY) is None
    cached = await svc.cached_availability()
    assert cached["complete"]["coastal"] is True


async def test_availability_walk_survives_a_killed_tick(db):
    # The scheduler cancels a tick mid-fetch: the academies read before it
    # stay counted and the interrupted one is read again next time.
    import asyncio

    import fra_bot.services.trainings as tr

    svc, _ = _service(db, dry_run=False)
    fetched = _three_coastal_academies(svc)
    orig = svc.client.fetch_page
    kill = {"on": "/buildings/803"}

    async def dying(path, *, referer=None):
        if path == kill["on"]:
            kill["on"] = None
            raise asyncio.CancelledError
        return await orig(path, referer=referer)

    svc.client.fetch_page = dying
    with pytest.raises(asyncio.CancelledError):
        await svc._collect_availability()
    assert await svc.state.get(tr.AVAILABILITY_WALK_STATE_KEY) is not None

    counts = await svc._collect_availability()
    assert counts["coastal"] == 6
    assert fetched.count("/buildings/801") == 1               # not re-read


async def test_availability_walk_restarts_when_too_old(db):
    import json

    import fra_bot.services.trainings as tr

    svc, _ = _service(db, dry_run=False)
    fetched = _three_coastal_academies(svc)
    stale = tr._new_availability_walk({"coastal": [801, 802, 803]})
    stale["started_at"] -= tr.AVAILABILITY_WALK_MAX_AGE_S + 60
    stale["pos"] = 2
    stale["counts"]["coastal"] = 99                           # must not leak in
    await svc.state.set(tr.AVAILABILITY_WALK_STATE_KEY, json.dumps(stale))

    counts = await svc._collect_availability()
    assert counts["coastal"] == 6
    assert fetched.count("/buildings/801") == 1               # started over


async def test_availability_walk_pauses_while_circuit_is_open(db):
    # An open circuit breaker must not mark the remaining academies
    # unreadable (a fast run of failures would finish a junk walk).
    import time as _time

    import fra_bot.services.trainings as tr
    from fra_bot.core.pacing import CircuitOpenError

    svc, _ = _service(db, dry_run=False)
    _three_coastal_academies(svc)
    orig = svc.client.fetch_page
    state = {"open": True}

    async def breaker(path, *, referer=None):
        if path == "/buildings/802" and state["open"]:
            raise CircuitOpenError(_time.time() + 60)
        return await orig(path, referer=referer)

    svc.client.fetch_page = breaker
    assert await svc._collect_availability() is None
    state["open"] = False
    counts = await svc._collect_availability()
    assert counts["coastal"] == 6
    assert (await svc.cached_availability())["complete"]["coastal"] is True
    assert await svc.state.get(tr.AVAILABILITY_WALK_STATE_KEY) is None


# -- "all classrooms full" memo ----------------------------------------------

def _full_coastal_service(db, pages):
    import json

    svc, _ = _service(db, dry_run=True)
    svc._auto.preferred_academies = {}
    api = json.dumps([{"id": i, "building_type": 24} for i in pages])
    svc.client = FakeClient({"/api/alliance_buildings": api, **{
        f"/buildings/{i}": page for i, page in pages.items()
    }})
    fetched = []
    orig = svc.client.fetch_page

    async def counting(path, *, referer=None):
        fetched.append(path)
        return await orig(path, referer=referer)

    svc.client.fetch_page = counting
    return svc, fetched


_FULL = "<p>The classrooms are all full.</p>"


async def test_full_discipline_is_searched_once_then_remembered(db):
    from fra_bot.mc.trainings_catalog import TrainingMatch

    svc, fetched = _full_coastal_service(db, {700: _FULL, 701: _FULL})
    match = TrainingMatch(discipline="coastal", name="Ocean Navigation",
                          duration_days=5, count=1)
    first = await svc._open_training(match)
    assert first["status"] == "busy"
    assert "all 2 coastal academies had no free classroom" in first["reason"]
    pages_after_first = [p for p in fetched if p.startswith("/buildings/")]
    assert len(pages_after_first) == 2

    # A second request (another course, same discipline) skips the search.
    other = TrainingMatch(discipline="coastal", name="Other", duration_days=1, count=1)
    second = await svc._open_training(other)
    assert second["status"] == "busy"
    assert second["reason"] == first["reason"]
    assert [p for p in fetched if p.startswith("/buildings/")] == pages_after_first


async def test_full_memo_expires(db, monkeypatch):
    import fra_bot.services.trainings as tr
    from fra_bot.mc.trainings_catalog import TrainingMatch

    svc, fetched = _full_coastal_service(db, {700: _FULL})
    clock = {"t": 1000.0}
    monkeypatch.setattr(tr.time, "monotonic", lambda: clock["t"])
    match = TrainingMatch(discipline="coastal", name="Ocean Navigation",
                          duration_days=5, count=1)
    await svc._open_training(match)
    clock["t"] += tr.FULL_MEMO_SECONDS + 1
    await svc._open_training(match)
    assert fetched.count("/buildings/700") == 2               # searched again


async def test_partly_unreadable_discipline_is_not_remembered(db):
    # One academy failed to load: "all full" is not proven, so the next
    # request must still search.
    from fra_bot.mc.trainings_catalog import TrainingMatch

    svc, fetched = _full_coastal_service(db, {700: _FULL, 701: "<p>odd page</p>"})
    match = TrainingMatch(discipline="coastal", name="Ocean Navigation",
                          duration_days=5, count=1)
    await svc._open_training(match)
    await svc._open_training(match)
    assert fetched.count("/buildings/700") == 2


async def test_full_memo_only_blocks_its_own_discipline(db):
    from fra_bot.mc.trainings_catalog import TrainingMatch

    svc, _ = _full_coastal_service(db, {700: _FULL})
    await svc._open_training(TrainingMatch(
        discipline="coastal", name="Ocean Navigation", duration_days=5, count=1))
    assert svc._full_memo_reason("coastal") is not None
    assert svc._full_memo_reason("fire") is None


async def test_availability_walk_clears_full_memo_on_a_free_room(db):
    svc, _ = _service(db, dry_run=False)
    _three_coastal_academies(svc)                             # rooms 1/2/3 free
    svc._remember_full("coastal", 3)
    await svc._collect_availability()
    assert svc._full_memo_reason("coastal") is None


async def test_finished_walk_runs_the_classroom_model_check(db):
    import json

    from fra_bot.services import classroom_model as cm

    svc, _ = _service(db, dry_run=False)
    _three_coastal_academies(svc)
    await svc._collect_availability()
    history = json.loads(await svc.state.get(cm.CHECK_STATE_KEY))
    assert history[-1]["academies"] == 3
    assert history[-1]["by_discipline"]["coastal"]["walk"] == 6


# -- the classroom model steers the search ------------------------------------

_FREE = (
    "<form action='/buildings/{id}/education' method='post'>"
    "<input type='hidden' name='authenticity_token' value='tok'/>"
    "<select name='education_select'><option value='7'>Ocean Navigation</option></select>"
    "<select name='alliance[cost]'><option value='0'>Free</option></select>"
    "</form>"
)


async def _log_class(db, building_id, minutes_ago, course="Ocean Navigation"):
    from fra_bot.db.repos import LogsRepo

    when = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes_ago)
    await LogsRepo(db).insert_batch([{
        "raw_timestamp": when.isoformat(), "event_at": when.isoformat(timespec="seconds"),
        "action_key": "created_course", "description": f"Created a course ({course})",
        "executed_name": "Admin", "affected_name": f"[AA] Coastal #{building_id}",
        "affected_type": "building", "affected_mc_id": building_id,
        "signature": f"cls-{building_id}-{minutes_ago}",
    }], mark_posted=True)


async def test_model_predicted_free_academy_is_tried_first(db):
    from fra_bot.mc.trainings_catalog import TrainingMatch

    # 700 comes first in the normal order but the log shows a running class
    # in its only room; 701 has nothing running.
    await _log_class(db, 700, 30)
    svc, fetched = _full_coastal_service(
        db, {700: _FULL, 701: _FREE.format(id=701)}
    )
    outcome = await svc._open_training(TrainingMatch(
        discipline="coastal", name="Ocean Navigation", duration_days=5, count=1))
    assert outcome["status"] == "opened" and outcome["building_id"] == 701
    assert [p for p in fetched if p.startswith("/buildings/")] == ["/buildings/701"]


async def test_model_wrongly_full_still_finds_the_room(db):
    # A class bought off with coins without a log line: the model thinks the
    # room is taken, the page says free. The search must still find it.
    from fra_bot.mc.trainings_catalog import TrainingMatch

    await _log_class(db, 700, 30)
    svc, _ = _full_coastal_service(db, {700: _FREE.format(id=700)})
    outcome = await svc._open_training(TrainingMatch(
        discipline="coastal", name="Ocean Navigation", duration_days=5, count=1))
    assert outcome["status"] == "opened" and outcome["building_id"] == 700


async def test_all_full_reports_the_predicted_free_moment(db, monkeypatch):
    import fra_bot.services.trainings as tr
    from fra_bot.mc.trainings_catalog import TrainingMatch

    # A 1-day class that started 23h55m ago ends in 5 minutes.
    await _log_class(db, 700, 24 * 60 - 5, course="Short Course")
    svc, _ = _full_coastal_service(db, {700: _FULL})

    async def catalog(_state):
        return {"coastal": {"Short Course": 1, "Ocean Navigation": 5}}

    monkeypatch.setattr(tr, "merged_course_catalog", catalog)
    clock = {"t": 1000.0}
    monkeypatch.setattr(tr.time, "monotonic", lambda: clock["t"])
    match = TrainingMatch(discipline="coastal", name="Ocean Navigation",
                          duration_days=5, count=1)
    outcome = await svc._open_training(match)
    assert outcome["status"] == "busy"
    left = (outcome["free_at"] - dt.datetime.now(dt.timezone.utc)).total_seconds()
    assert 4 * 60 < left <= 5 * 60
    assert "next class predicted to end" in outcome["reason"]
    # The memo ends at the predicted moment (+slack), not after 14 minutes.
    clock["t"] += 7 * 60
    assert svc._full_memo_reason("coastal") is None


async def test_busy_retry_is_planned_at_the_predicted_end(db, monkeypatch):
    import fra_bot.services.trainings as tr

    svc, _ = _service(db, dry_run=True)
    soon = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=5)

    async def busy(match, *, duration=3600):
        return {"status": "busy", "reason": "full", "free_at": soon}

    monkeypatch.setattr(svc, "_open_training", busy)
    monkeypatch.setattr(svc._auto, "min_contribution_rate", 0)
    request_id = await svc.requests.create(
        kind="training", thread_id=5935, post_id=9001, requester_name="Alice",
        requester_mc_id=None,
        payload=json.dumps({"trainings": [{"discipline": "coastal",
                                           "name": "Ocean Navigation",
                                           "duration": 5, "count": 1}],
                            "ambiguous": []}),
    )
    await svc.requests.claim(request_id)
    await svc.execute_request(await svc.requests.get(request_id), announce=False)
    row = await svc.requests.get(request_id)
    assert row["status"] == "waiting"
    retry = dt.datetime.fromisoformat(row["next_attempt_at"])
    assert abs((retry - soon).total_seconds() - tr.MODEL_RETRY_SLACK_SECONDS) < 5


async def test_all_full_predicts_end_even_when_model_thought_a_room_free(db, monkeypatch):
    # 701 has no logged class, so the model calls it free — but its page is
    # full (an unlogged class). The search reads everything full; the retry
    # must still be planned on 700's logged class end, not fall back blind.
    import fra_bot.services.trainings as tr
    from fra_bot.mc.trainings_catalog import TrainingMatch

    await _log_class(db, 700, 24 * 60 - 5, course="Short Course")
    svc, _ = _full_coastal_service(db, {700: _FULL, 701: _FULL})

    async def catalog(_state):
        return {"coastal": {"Short Course": 1, "Ocean Navigation": 5}}

    monkeypatch.setattr(tr, "merged_course_catalog", catalog)
    outcome = await svc._open_training(TrainingMatch(
        discipline="coastal", name="Ocean Navigation", duration_days=5, count=1))
    assert outcome["status"] == "busy"
    left = (outcome["free_at"] - dt.datetime.now(dt.timezone.utc)).total_seconds()
    assert 4 * 60 < left <= 5 * 60


async def _waiting_request(svc, monkeypatch, *, free_at, created_at=None):
    async def busy(match, *, duration=3600):
        return {"status": "busy", "reason": "full", "free_at": free_at}

    monkeypatch.setattr(svc, "_open_training", busy)
    monkeypatch.setattr(svc._auto, "min_contribution_rate", 0)
    request_id = await svc.requests.create(
        kind="training", thread_id=5935, post_id=9002, requester_name="Bob",
        requester_mc_id=None,
        payload=json.dumps({"trainings": [{"discipline": "police",
                                           "name": "Detective Training",
                                           "duration": 5, "count": 1}],
                            "ambiguous": []}),
    )
    if created_at is not None:
        await svc.requests._db.execute(
            "UPDATE automation_requests SET created_at = ? WHERE id = ?",
            (created_at.isoformat(), request_id),
        )
    await svc.requests.claim(request_id)
    await svc.execute_request(await svc.requests.get(request_id), announce=False)
    return await svc.requests.get(request_id)


async def test_classroom_wait_does_not_spend_attempts(db, monkeypatch):
    svc, _ = _service(db, dry_run=True)
    later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)
    row = await _waiting_request(svc, monkeypatch, free_at=later)
    assert row["status"] == "waiting"
    assert (row["attempts"] or 0) == 0
    assert "expected to free up" in row["status_detail"]
    assert json.loads(row["payload"])["waited"] is True


async def test_unpredicted_busy_still_spends_attempts(db, monkeypatch):
    svc, _ = _service(db, dry_run=True)
    row = await _waiting_request(svc, monkeypatch, free_at=None)
    assert row["status"] == "waiting"
    assert row["attempts"] == 1


async def test_classroom_wait_is_bounded(db, monkeypatch):
    import fra_bot.services.trainings as tr

    svc, _ = _service(db, dry_run=True)
    now = dt.datetime.now(dt.timezone.utc)
    row = await _waiting_request(
        svc, monkeypatch, free_at=now + dt.timedelta(hours=1),
        created_at=now - tr.MAX_CLASSROOM_WAIT - dt.timedelta(hours=1),
    )
    assert row["attempts"] == 1


# -- wrong board requests: removed, PM'd, admin pointer --------------------

def _live_hint_service(db, monkeypatch, *, pm_ok=True):
    """A LIVE (not dry-run) board rig: wrong posts get deleted and PM'd."""
    svc, board = _hint_service(db)
    cfg = _cfg(False, reply_to_board=True)
    svc.cfg = cfg
    svc._auto = cfg.automation.training
    sent: list[tuple[str, str, str]] = []

    async def fake_send(client, recipient, subject, body):
        sent.append((recipient, subject, body))
        return pm_ok

    monkeypatch.setattr("fra_bot.mc.messages.send_ingame_message", fake_send)
    return svc, board, sent


async def _due_deletions(db):
    async with db.conn.execute(
        "SELECT post_id, due_at, reason FROM board_pending_deletions"
    ) as cur:
        return [dict(r) for r in await cur.fetchall()]


async def test_unmatched_post_is_removed_now_and_pmd_not_replied(db, monkeypatch):
    svc, board, sent = _live_hint_service(db, monkeypatch)
    await svc.poll()                                   # baseline
    await _post(board, svc, content="give me the fbi thing pls")

    assert board.replies == []                         # board stays clean
    assert len(sent) == 1
    who, subject, body = sent[0]
    assert who == "Bob" and subject == "Training request not processed"
    assert 'Your post: "give me the fbi thing pls"' in body
    assert "Post ONLY the course name or its code" in body
    assert "at least 5% FIRST" in body
    assert "/training" in body
    assert "Ask an admin" in body

    rows = await _due_deletions(db)
    assert [r["post_id"] for r in rows] == [101]
    due = dt.datetime.fromisoformat(rows[0]["due_at"])
    assert due <= dt.datetime.now(dt.timezone.utc)     # next sweep, not +12h


async def test_unmatched_post_falls_back_to_board_when_pm_fails(db, monkeypatch):
    svc, board, sent = _live_hint_service(db, monkeypatch, pm_ok=False)
    await svc.poll()
    await _post(board, svc, content="give me the fbi thing pls")
    assert len(sent) == 1                              # tried
    assert len(board.replies) == 1
    reply = board.replies[0]
    assert "not recognized" in reply
    assert "How to request a training" in reply
    assert "Ask an admin" in reply
    assert "alliance_threads" not in reply             # no link to the guide
    assert [r["post_id"] for r in await _due_deletions(db)] == [101]


async def test_unmatched_post_respects_pm_opt_out(db, monkeypatch):
    from fra_bot.db.repos import MemberPrefsRepo

    svc, board, sent = _live_hint_service(db, monkeypatch)
    await MemberPrefsRepo(db).set_ingame_pms(7, False)          # Bob
    await svc.poll()
    await _post(board, svc, content="give me the fbi thing pls")
    assert sent == []
    assert len(board.replies) == 1


async def test_unlimited_requester_posts_are_left_alone(db, monkeypatch):
    svc, board, sent = _live_hint_service(db, monkeypatch)
    svc._auto.unlimited_requesters = [7]
    await svc.poll()
    await _post(board, svc, content="Please follow the instructions in the first post!")
    assert sent == [] and board.replies == []
    assert await _due_deletions(db) == []


async def test_dry_run_never_deletes_or_pms(db, monkeypatch):
    svc, board = _hint_service(db)                     # dry-run rig
    sent = []

    async def fake_send(*a):
        sent.append(a)
        return True

    monkeypatch.setattr("fra_bot.mc.messages.send_ingame_message", fake_send)
    await svc.poll()
    await _post(board, svc, content="give me the fbi thing pls")
    assert sent == []
    assert await _due_deletions(db) == []
    assert len(board.replies) == 1


async def test_sentence_requests_are_recognised(db):
    """Real board posts that used to be 'not recognized'."""
    svc, board = _hint_service(db)
    await svc.poll()
    for pid, text in enumerate((
        "Can we get sheriff class please",
        "sherrif",
        "i need a warden training",
        "Can you do aarf training for fire department please",
    ), start=200):
        await _post(board, svc, content=text, post_id=pid)
    assert not any("not recognized" in r for r in board.replies)
    names = sorted(
        json.loads(r["payload"])["trainings"][0]["name"]
        for r in await svc.requests.recent()
    )
    assert names == [
        "ARFF-Training", "Environmental Game Warden",
        "Police Supervisor / Sheriff", "Police Supervisor / Sheriff",
    ]


async def test_low_contribution_board_request_is_removed_and_pmd(db, monkeypatch):
    svc, board, sent = _live_hint_service(db, monkeypatch)
    await db.execute("UPDATE members SET contribution_rate = 0 WHERE mc_user_id = 7")
    await svc.poll()
    await _post(board, svc, content="HAZ")
    rows = await svc.requests.recent()
    assert rows[0]["status"] == "skipped"
    assert len(sent) == 1
    body = sent[0][2]
    assert "contribution is 0%" in body and "minimum is 5%" in body
    assert 'Your post: "HAZ"' in body and "Ask an admin" in body
    assert board.replies == []
    assert [r["post_id"] for r in await _due_deletions(db)] == [101]


async def test_ambiguous_only_board_request_is_removed_and_pmd(db, monkeypatch):
    svc, board, sent = _live_hint_service(db, monkeypatch)
    await svc.poll()
    await _post(board, svc, content="Lifeguard Training")
    rows = await svc.requests.recent()
    assert rows[0]["status"] == "skipped"
    assert len(sent) == 1
    assert "exists in multiple academy types" in sent[0][2]
    assert board.replies == []
    assert [r["post_id"] for r in await _due_deletions(db)] == [101]


async def test_board_reply_groups_copies_of_one_course():
    from fra_bot.services.trainings import _board_reply

    opened = [
        {"name": "HazMat", "building_id": 1, "dry_run": False},
        {"name": "HazMat", "building_id": 1, "dry_run": False},
        {"name": "SWAT", "building_id": 2, "dry_run": False},
    ]
    text = _board_reply("Ann", opened, [], [], pending=[])
    assert "- HazMat: opened 2 classes in academy 1" in text
    assert "- SWAT: opened 1 class in academy 2" in text
    assert text.count("buildings/1") == 1


async def test_success_pm_groups_copies(db, monkeypatch):
    sent = []

    async def fake_send(client, recipient, subject, body):
        sent.append(body)
        return True

    monkeypatch.setattr("fra_bot.mc.messages.send_ingame_message", fake_send)
    svc, _ = _service(db, dry_run=False)
    opened = [{"name": "HazMat", "building_id": 1, "dry_run": False}] * 3
    await svc._notify_ingame("Alice", opened)
    assert "HazMat (3 classes, free)" in sent[0]
    assert sent[0].count("buildings/1") == 1


async def test_guide_opens_with_the_three_rules():
    from fra_bot.services.trainings import _overview_guide

    guide = _overview_guide(5.0)
    rules = guide.index("HOW TO REQUEST (3 rules)")
    assert rules < guide.index("More details")
    assert "at least 5% FIRST" in guide
    assert "Post ONLY the course name or its code" in guide
    assert "/training" in guide
    assert "Ask an admin" in guide
