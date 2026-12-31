"""Intake-time checks for Discord requests: the contribution gate, the
building panel's immediate location/type verdict, the always-written log
rows, and the mission chooser's preset/previously-created options."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import discord
import pytest_asyncio

from fra_bot.cogs.missions import MissionChooserView, MissionsCog
from fra_bot.cogs.requests_panel import RequestsCog
from fra_bot.db.database import Database
from fra_bot.db.repos import AutomationRepo, MissionsRepo
from fra_bot.geo.geocoder import GeocodeError, GeocodeResult
from fra_bot.services.intake import INTAKE_REJECTED_FLAG, contribution_gate


# ---------------------------------------------------------------------------
# Rig
# ---------------------------------------------------------------------------

@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(tmp_path / "intake.sqlite3")
    await database.connect()
    yield database
    await database.close()


async def _all_requests(db):
    async with db.conn.execute(
        "SELECT * FROM automation_requests ORDER BY id"
    ) as cur:
        return list(await cur.fetchall())


async def _seed_member(db, mc_id, name, rate, *, discord_id=None, status="approved"):
    await db.execute(
        "INSERT INTO members (mc_user_id, name, contribution_rate, is_active, "
        "first_seen_at, last_seen_at) VALUES (?, ?, ?, 1, '2026-01-01', '2026-07-01')",
        (mc_id, name, rate),
    )
    if discord_id is not None:
        await db.execute(
            "INSERT INTO member_links (discord_id, mc_user_id, status, "
            "reviewer_id, created_at, updated_at) "
            "VALUES (?, ?, ?, 0, '2026-01-01', '2026-01-01')",
            (discord_id, mc_id, status),
        )


def _cfg():
    return SimpleNamespace(
        sync=SimpleNamespace(members_interval=60),
        automation=SimpleNamespace(
            dry_run=True,
            training=SimpleNamespace(enabled=True, min_contribution_rate=5.0),
            building=SimpleNamespace(enabled=True, min_contribution_rate=5.0),
            mission=SimpleNamespace(enabled=True, min_contribution_rate=5.0),
            events=SimpleNamespace(min_contribution_rate=7.0),
        ),
    )


class FakeGeocoder:
    def __init__(self):
        self.result = None
        self.error = None

    async def resolve_place(self, link):
        if self.error is not None:
            raise self.error
        return self.result


class FakeMissionService:
    def __init__(self):
        self.calls = []
        self.saved_names: list[str] = []

    async def enqueue_discord(self, spec, **kwargs):
        self.calls.append((spec, kwargs))
        return 40 + len(self.calls)

    async def saved_mission_names(self):
        return list(self.saved_names)


class FakeTrainingsService:
    """Captures the immediate-execution kick from the Discord intake."""

    def __init__(self):
        self.executed = asyncio.Event()

    async def execute_queue_now(self):
        self.executed.set()
        return 1


class FakeBuildingsService:
    """Intake-time type resolver: the real detect logic with a canned
    Overpass-fallback verdict instead of a network lookup."""

    def __init__(self, fallback=None):
        self.fallback = fallback
        self.fallback_calls = 0

    async def resolve_building_type(self, location):
        from fra_bot.services.buildings import detect_building_type

        detected = detect_building_type(
            location.address, location.place_text, location.place_type
        )
        if detected is not None:
            return detected
        self.fallback_calls += 1
        return self.fallback


class FakeBot(SimpleNamespace):
    async def wait_until_ready(self):
        await asyncio.Event().wait()  # park the task loops forever

    def job_lock(self, name):
        locks = self.__dict__.setdefault("_locks", {})
        return locks.setdefault(name, asyncio.Lock())

    async def log_member_action(self, **kwargs):
        self.__dict__.setdefault("logged_actions", []).append(kwargs)


class FakeResponse:
    def __init__(self, sink):
        self._sink = sink
        self._done = False

    def is_done(self):
        return self._done

    async def send_message(self, content=None, **kwargs):
        self._done = True
        self._sink.append(content)

    async def defer(self, **kwargs):
        self._done = True


class FakeFollowup:
    def __init__(self, sink):
        self._sink = sink

    async def send(self, content=None, **kwargs):
        self._sink.append(content)


class FakeInteraction:
    _next_id = 900000

    def __init__(self, user_id=100, name="Tester"):
        FakeInteraction._next_id += 1
        self.id = FakeInteraction._next_id
        self.user = SimpleNamespace(id=user_id, display_name=name)
        self.channel_id = 555
        self.sent: list[str] = []
        self.response = FakeResponse(self.sent)
        self.followup = FakeFollowup(self.sent)


def _requests_cog(db, geocoder=None, buildings=None):
    bot = FakeBot(
        db=db, cfg=_cfg(), geocoder=geocoder or FakeGeocoder(),
        trainings=FakeTrainingsService(),
        buildings=buildings or FakeBuildingsService(),
    )
    return RequestsCog(bot)


def _missions_cog(db, service):
    bot = FakeBot(db=db, cfg=_cfg(), missions_service=service)
    return MissionsCog(bot)


HOSPITAL = GeocodeResult(
    latitude=42.96, longitude=-85.67,
    address="St Mary Hospital, 200 Jefferson Ave, Grand Rapids",
    source="test", place_text="St Mary Hospital", place_type="hospital",
)
CAFE = GeocodeResult(
    latitude=42.96, longitude=-85.67,
    address="Corner Cafe, 1 Main St, Grand Rapids",
    source="test", place_text="Corner Cafe", place_type="cafe",
)
LINK = "https://maps.app.goo.gl/AbCdEf123"


# ---------------------------------------------------------------------------
# The gate itself
# ---------------------------------------------------------------------------

async def test_gate_rejects_unlinked_user(db):
    verdict = await contribution_gate(db, 100, 5.0)
    assert not verdict.ok and verdict.reason == "not_linked"
    assert "verify" in verdict.rejection_text
    assert "no verified" in verdict.log_detail


async def test_gate_rejects_pending_link(db):
    await _seed_member(db, 42, "Alice", 50.0, discord_id=100, status="pending")
    verdict = await contribution_gate(db, 100, 5.0)
    assert not verdict.ok and verdict.reason == "not_linked"


async def test_gate_rejects_low_contribution_with_numbers_and_retry_eta(db):
    import datetime as dt

    await _seed_member(db, 42, "Alice", 2.0, discord_id=100)
    verdict = await contribution_gate(db, 100, 5.0)
    assert not verdict.ok and verdict.reason == "low_contribution"
    assert verdict.mc_user_id == 42
    assert "2%" in verdict.rejection_text and "5%" in verdict.rejection_text
    assert "2%" in verdict.log_detail
    # A member who just fixed their alliance tax is told when the roster
    # refreshes and to retry after that (no live per-member check exists).
    now = int(dt.datetime.now(dt.timezone.utc).timestamp())
    assert verdict.retry_at is not None and verdict.retry_at > now
    assert f"<t:{verdict.retry_at}:R>" in verdict.rejection_text
    assert "try again" in verdict.rejection_text
    # Telling somebody the number is too low without saying where to change
    # it just moves the question to an admin.
    assert "Alliance Funds" in verdict.rejection_text


async def test_gate_treats_missing_rate_as_zero(db):
    # A member who never set a donation shows NO rate on the roster at
    # all — that IS 0%, not "unknown"; the gate used to wave those through.
    await _seed_member(db, 42, "Alice", None, discord_id=100)
    verdict = await contribution_gate(db, 100, 5.0)
    assert not verdict.ok and verdict.reason == "low_contribution"
    assert "0%" in verdict.rejection_text and "5%" in verdict.rejection_text


async def test_immediate_training_kick_is_bounded(db, monkeypatch):
    # The panel's instant kick holds the board-trainings job lock as a raw
    # task OUTSIDE the scheduler's tick cap — a hung queue execution must
    # be cut off so the lock is released and the polls keep running.
    import fra_bot.cogs.requests_panel as rp

    monkeypatch.setattr(rp, "EXECUTE_KICK_BUDGET_SECONDS", 0.05)

    class HangingTrainings:
        async def execute_queue_now(self):
            await asyncio.Event().wait()

    bot = FakeBot(
        db=db, cfg=_cfg(), geocoder=FakeGeocoder(),
        trainings=HangingTrainings(), buildings=FakeBuildingsService(),
    )
    cog = RequestsCog(bot)
    try:
        cog._kick_training_queue()
        await asyncio.wait_for(
            asyncio.gather(*list(cog._kick_tasks)), timeout=5.0
        )
        assert not bot.job_lock("board-trainings").locked()
    finally:
        cog.cog_unload()

async def test_gate_passes_good_contribution(db):
    await _seed_member(db, 42, "Alice", 5.0, discord_id=100)
    verdict = await contribution_gate(db, 100, 5.0)
    assert verdict.ok and verdict.mc_user_id == 42 and verdict.rate == 5.0


async def test_gate_passes_linked_member_missing_from_roster(db):
    # Link exists but the roster sweep hasn't picked the member up yet:
    # allowed with an unknown rate (execute-time gates re-check later).
    await db.execute(
        "INSERT INTO member_links (discord_id, mc_user_id, status, reviewer_id, "
        "created_at, updated_at) VALUES (100, 42, 'approved', 0, '2026-01-01', '2026-01-01')"
    )
    verdict = await contribution_gate(db, 100, 5.0)
    assert verdict.ok and verdict.mc_user_id == 42 and verdict.rate is None


# ---------------------------------------------------------------------------
# Training intake
# ---------------------------------------------------------------------------

async def test_training_intake_carries_mc_identity(db):
    await _seed_member(db, 42, "Alice", 10.0, discord_id=100)
    cog = _requests_cog(db)
    try:
        interaction = FakeInteraction()
        await cog.submit_training(interaction, "fire", "HazMat", remind=False)
        rows = await AutomationRepo(db).claimable("training")
        assert len(rows) == 1
        assert rows[0]["requester_mc_id"] == 42
        assert rows[0]["status"] == "pending"
        assert "✅" in interaction.sent[0]
    finally:
        cog.cog_unload()


async def test_training_intake_kicks_the_queue_immediately(db):
    # Opening a training is FIRST priority: the queue runs the moment the
    # request is created, not at the next scheduled pass.
    await _seed_member(db, 42, "Alice", 10.0, discord_id=100)
    cog = _requests_cog(db)
    try:
        interaction = FakeInteraction()
        await cog.submit_training(interaction, "fire", "HazMat", remind=False)
        await asyncio.wait_for(cog.bot.trainings.executed.wait(), timeout=2)
        assert "right now" in interaction.sent[0]
    finally:
        cog.cog_unload()


async def test_training_intake_does_not_kick_when_automation_off(db):
    await _seed_member(db, 42, "Alice", 10.0, discord_id=100)
    cog = _requests_cog(db)
    cog.bot.cfg.automation.training.enabled = False
    try:
        interaction = FakeInteraction()
        await cog.submit_training(interaction, "fire", "HazMat", remind=False)
        await asyncio.sleep(0)  # let any (wrong) kick task run
        assert not cog.bot.trainings.executed.is_set()
        assert "automation is currently OFF" in interaction.sent[0]
    finally:
        cog.cog_unload()


async def test_training_chooser_shows_cached_availability(db):
    from fra_bot.db.repos import StateRepo
    from fra_bot.services.trainings import AVAILABILITY_STATE_KEY

    cog = _requests_cog(db)
    try:
        assert await cog._availability_line() is None  # never collected yet
        await StateRepo(db).set(AVAILABILITY_STATE_KEY, json.dumps({
            "counts": {"fire": 3, "police": 1, "ems": 0, "coastal": 2},
            "at": 1_750_000_000,
        }))
        line = await cog._availability_line()
        assert "Fire" in line and "**3**" in line
        assert "<t:1750000000:R>" in line
    finally:
        cog.cog_unload()


async def test_training_intake_rejects_and_logs(db):
    await _seed_member(db, 42, "Alice", 1.0, discord_id=100)
    cog = _requests_cog(db)
    try:
        interaction = FakeInteraction()
        await cog.submit_training(interaction, "fire", "HazMat", remind=False)
        assert await AutomationRepo(db).claimable("training") == []  # nothing runnable
        row = (await _all_requests(db))[0]
        assert row["status"] == "skipped"
        assert "rejected at intake" in row["status_detail"]
        assert json.loads(row["payload"])[INTAKE_REJECTED_FLAG] is True
        assert "not submitted" in interaction.sent[0]
    finally:
        cog.cog_unload()


# ---------------------------------------------------------------------------
# Building intake: link, contribution, location, type
# ---------------------------------------------------------------------------

async def test_building_intake_accepts_hospital_with_resolved_pin(db):
    await _seed_member(db, 42, "Alice", 10.0, discord_id=100)
    geocoder = FakeGeocoder()
    geocoder.result = HOSPITAL
    cog = _requests_cog(db, geocoder)
    try:
        interaction = FakeInteraction()
        await cog.submit_building(interaction, LINK)
        rows = await AutomationRepo(db).claimable("building")
        assert len(rows) == 1
        payload = json.loads(rows[0]["payload"])
        assert payload["building_type"] == "hospital"
        assert payload["latitude"] == HOSPITAL.latitude  # executor skips re-geocode
        assert rows[0]["requester_mc_id"] == 42
        assert "accepted" in interaction.sent[0] and "hospital" in interaction.sent[0]
    finally:
        cog.cog_unload()


async def test_building_intake_rejects_non_hospital_pin(db):
    await _seed_member(db, 42, "Alice", 10.0, discord_id=100)
    geocoder = FakeGeocoder()
    geocoder.result = CAFE
    cog = _requests_cog(db, geocoder)
    try:
        interaction = FakeInteraction()
        await cog.submit_building(interaction, LINK)
        assert await AutomationRepo(db).claimable("building") == []
        row = (await _all_requests(db))[0]
        assert row["status"] == "skipped"
        assert "not a hospital or prison" in row["status_detail"]
        assert "Corner Cafe" in interaction.sent[0]
    finally:
        cog.cog_unload()


async def test_building_intake_rejects_unresolvable_location(db):
    await _seed_member(db, 42, "Alice", 10.0, discord_id=100)
    geocoder = FakeGeocoder()
    geocoder.error = GeocodeError("place not found")
    cog = _requests_cog(db, geocoder)
    try:
        interaction = FakeInteraction()
        await cog.submit_building(interaction, LINK)
        row = (await _all_requests(db))[0]
        assert row["status"] == "skipped"
        assert "geocoding failed" in row["status_detail"]
        assert "can't find a place in that link" in interaction.sent[0]
        assert "Copy link" in interaction.sent[0]  # says what to do next
    finally:
        cog.cog_unload()


async def test_building_intake_queues_on_transient_geocoder_failure(db):
    # A geocoder hiccup is not the member's fault: the request queues and
    # the poller performs the pin check at its next pass instead.
    await _seed_member(db, 42, "Alice", 10.0, discord_id=100)
    geocoder = FakeGeocoder()
    geocoder.error = GeocodeError("geocoder 503", transient=True)
    cog = _requests_cog(db, geocoder)
    try:
        interaction = FakeInteraction()
        await cog.submit_building(interaction, LINK)
        rows = await AutomationRepo(db).claimable("building")
        assert len(rows) == 1
        assert "latitude" not in json.loads(rows[0]["payload"])
        assert "queued" in interaction.sent[0]
    finally:
        cog.cog_unload()


async def test_building_intake_rejects_low_contribution_before_geocoding(db):
    await _seed_member(db, 42, "Alice", 1.0, discord_id=100)
    geocoder = FakeGeocoder()  # would blow up if called (result None)
    geocoder.error = AssertionError("geocoder must not be called")
    cog = _requests_cog(db, geocoder)
    try:
        interaction = FakeInteraction()
        await cog.submit_building(interaction, LINK)
        row = (await _all_requests(db))[0]
        assert row["status"] == "skipped"
        assert "contribution" in row["status_detail"]
    finally:
        cog.cog_unload()


async def test_building_intake_rejects_non_maps_link_and_logs(db):
    await _seed_member(db, 42, "Alice", 10.0, discord_id=100)
    cog = _requests_cog(db)
    try:
        interaction = FakeInteraction()
        await cog.submit_building(interaction, "https://www.bing.com/maps?cp=40.7~-74.0")
        row = (await _all_requests(db))[0]
        assert row["status"] == "skipped"
        assert "no map link" in row["status_detail"]
        assert "can't read that" in interaction.sent[0]
    finally:
        cog.cog_unload()


async def test_building_guess_waits_for_the_members_yes(db):
    await _seed_member(db, 42, "Alice", 10.0, discord_id=100)
    geocoder = FakeGeocoder()
    geocoder.result = replace(HOSPITAL, exact=False, place_text=None)
    cog = _requests_cog(db, geocoder)
    views = []
    try:
        interaction = FakeInteraction()

        async def send(content=None, **kwargs):
            interaction.sent.append(content)
            views.append(kwargs.get("view"))

        interaction.response._done = True
        interaction.followup.send = send
        await cog.submit_building(interaction, "St Mary Hospital, Grand Rapids")
        assert "I found **St Mary Hospital, 200 Jefferson" in interaction.sent[0]
        assert await _all_requests(db) == []  # nothing filed yet

        first, second = FakeInteraction(), FakeInteraction()
        await views[0].yes.callback(first)
        await views[0].yes.callback(second)  # double tap
        rows = await _all_requests(db)
        assert len(rows) == 1 and rows[0]["status"] == "pending"
        assert json.loads(rows[0]["payload"])["latitude"] == 42.96
        assert "accepted" in first.sent[0]
        assert "already answered" in second.sent[0]
    finally:
        cog.cog_unload()


async def test_typed_name_is_not_queued_when_lookup_is_down(db):
    await _seed_member(db, 42, "Alice", 10.0, discord_id=100)
    geocoder = FakeGeocoder()
    geocoder.error = GeocodeError("503", transient=True)
    cog = _requests_cog(db, geocoder)
    try:
        interaction = FakeInteraction()
        await cog.submit_building(interaction, "Mercy Hospital, Chicago")
        assert await _all_requests(db) == []
        assert "try again" in interaction.sent[0]
    finally:
        cog.cog_unload()


async def test_building_intake_enforces_member_limit(db):
    # 4 accepted requests fill the 24h quota; the 5th is rejected. An
    # earlier REJECTED request (the cafe pin) must not consume quota.
    await _seed_member(db, 42, "Alice", 10.0, discord_id=100)
    geocoder = FakeGeocoder()
    cog = _requests_cog(db, geocoder)
    try:
        geocoder.result = CAFE
        await cog.submit_building(FakeInteraction(), LINK)  # rejected, free
        geocoder.result = HOSPITAL
        for _ in range(4):
            interaction = FakeInteraction()
            await cog.submit_building(interaction, LINK)
            assert "accepted" in interaction.sent[0]
        interaction = FakeInteraction()
        await cog.submit_building(interaction, LINK)
        assert "limit" in interaction.sent[0]
        row = (await _all_requests(db))[-1]
        assert row["status"] == "skipped"
        assert "request limit reached (4" in row["status_detail"]
        assert json.loads(row["payload"])[INTAKE_REJECTED_FLAG] is True
        # The rejection itself doesn't consume quota either: still 4 counted.
        assert len(await AutomationRepo(db).claimable("building")) == 4
    finally:
        cog.cog_unload()


async def test_building_intake_uses_overpass_fallback(db):
    # A pin whose reverse geocode is a bare street address (no place name,
    # no OSM type) — the mental-health/children's-hospital case. The
    # Overpass proximity fallback settles the type instead of refusing.
    await _seed_member(db, 42, "Alice", 10.0, discord_id=100)
    geocoder = FakeGeocoder()
    geocoder.result = GeocodeResult(
        latitude=42.96, longitude=-85.67,
        address="200 Jefferson Ave, Grand Rapids", source="test",
    )
    buildings = FakeBuildingsService(fallback="hospital")
    cog = _requests_cog(db, geocoder, buildings)
    try:
        interaction = FakeInteraction()
        await cog.submit_building(interaction, LINK)
        assert buildings.fallback_calls == 1
        rows = await AutomationRepo(db).claimable("building")
        assert len(rows) == 1
        assert json.loads(rows[0]["payload"])["building_type"] == "hospital"
        assert "hospital" in interaction.sent[0]
    finally:
        cog.cog_unload()


# ---------------------------------------------------------------------------
# Mission / event intake
# ---------------------------------------------------------------------------

async def test_mission_intake_rejects_and_logs_cancelled_row(db):
    await _seed_member(db, 42, "Alice", 1.0, discord_id=100)
    service = FakeMissionService()
    cog = _missions_cog(db, service)
    try:
        interaction = FakeInteraction()
        await cog.submit_request(
            interaction, location="Grand Rapids", kind="large",
            schedule="once", source="preset",
        )
        assert len(service.calls) == 1
        _, kwargs = service.calls[0]
        assert kwargs["status"] == "cancelled"
        assert "rejected at intake" in kwargs["status_detail"]
        assert kwargs["channel_id"] is None  # admin log only, no public shaming
        assert "not submitted" in interaction.sent[0]
    finally:
        cog.cog_unload()


async def test_event_intake_uses_the_events_minimum(db):
    # 6% passes the mission gate (5%) but fails the events gate (7%).
    await _seed_member(db, 42, "Alice", 6.0, discord_id=100)
    service = FakeMissionService()
    cog = _missions_cog(db, service)
    try:
        interaction = FakeInteraction()
        await cog.submit_request(
            interaction, location="Grand Rapids", kind="large",
            schedule="once", source="preset",
        )
        _, kwargs = service.calls[-1]
        assert "status" not in kwargs and kwargs["requester_mc_id"] == 42

        interaction = FakeInteraction()
        await cog.submit_request(
            interaction, location="Grand Rapids", kind="event",
            schedule="once", source="preset", event_type="Storm",
        )
        _, kwargs = service.calls[-1]
        assert kwargs.get("status") == "cancelled"
    finally:
        cog.cog_unload()


async def test_mission_intake_passes_preset_through(db):
    await _seed_member(db, 42, "Alice", 10.0, discord_id=100)
    service = FakeMissionService()
    cog = _missions_cog(db, service)
    try:
        interaction = FakeInteraction()
        await cog.submit_request(
            interaction, location="Grand Rapids", kind="large",
            schedule="once", source="preset", preset="Major fire",
        )
        spec, kwargs = service.calls[0]
        assert spec.preset_type_id is not None
        assert kwargs["requester_mc_id"] == 42
        assert "queued" in interaction.sent[0]
    finally:
        cog.cog_unload()


# ---------------------------------------------------------------------------
# Previously created missions: repo + chooser
# ---------------------------------------------------------------------------

async def test_previous_saved_names_dedupe_and_exclusions(db):
    repo = MissionsRepo(db)
    await repo.create(source="discord", kind="large", mission_source="saved",
                      saved_name="Big Fire Drill", shape="rectangle")
    await repo.create(source="discord", kind="large", mission_source="saved",
                      saved_name="Big Fire Drill", shape="rectangle")  # dupe
    await repo.create(source="discord", kind="large", mission_source="custom",
                      caption="Dock Blaze", custom_values='{"need_lf": 25}',
                      shape="rectangle")  # customs are board-only, never listed
    await repo.create(source="discord", kind="large", mission_source="saved",
                      saved_name="Bad Name", shape="rectangle",
                      status="failed", status_detail="not in dropdown")
    await repo.create(source="discord", kind="event", mission_source="preset",
                      shape="rectangle")  # events never listed
    names = await repo.previous_saved_names()
    assert names == ["Big Fire Drill"]  # deduped; custom/failed/event excluded


async def test_terminal_at_intake_mission_row_is_not_claimable(db):
    repo = MissionsRepo(db)
    await repo.create(source="discord", kind="large", mission_source="preset",
                      shape="rectangle", status="cancelled",
                      status_detail="rejected at intake: test")
    assert await repo.claimable() == []
    row = (await repo.recent())[0]
    assert row["status"] == "cancelled"


async def test_chooser_offers_presets_and_saved_missions_but_no_custom(db):
    service = FakeMissionService()
    cog = _missions_cog(db, service)
    try:
        view = MissionChooserView(cog, "large", ["Big Fire Drill", "Dock Blaze"])
        source_values = [o.value for o in view.source_select.options]
        assert "preset:Major fire" in source_values
        assert "saved" in source_values
        assert "custom" not in source_values  # customs are board-only
        assert view.saved_select is not None
        labels = [o.label for o in view.saved_select.options]
        assert labels == ["Big Fire Drill", "Dock Blaze"]
        # No cached list -> no saved select, the modal input still works.
        assert MissionChooserView(cog, "large", []).saved_select is None
    finally:
        cog.cog_unload()


async def test_saved_names_cleaning_dedupes_strips_and_drops_empties(db):
    # The game allows several saved missions under the SAME caption; a
    # Discord select 400s on duplicate/empty values, which used to kill
    # the chooser before it could acknowledge the button click.
    from fra_bot.services.missions import MissionScheduler

    assert MissionScheduler._clean_names(
        ["Alpha ", "Alpha", "", "   ", "Beta", 7]
    ) == ["Alpha", "Beta", "7"]


async def test_chooser_select_survives_duplicate_and_empty_saved_names(db):
    cog = _missions_cog(db, FakeMissionService())
    try:
        view = MissionChooserView(
            cog, "large", ["Dup", "Dup ", "", "   ", "Real"]
        )
        assert view.saved_select is not None
        assert [o.value for o in view.saved_select.options] == ["Dup", "Real"]
        # Nothing usable left -> no select at all (typing still works).
        assert MissionChooserView(cog, "large", ["", "  "]).saved_select is None
    finally:
        cog.cog_unload()


async def test_large_chooser_falls_back_when_discord_refuses_the_view(db):
    # Even if Discord refuses the chooser message (bad select data, API
    # hiccup), the button must answer something — bare chooser, no list.
    service = FakeMissionService()
    service.saved_names = ["Dup", "Dup"]
    cog = _missions_cog(db, service)
    try:
        interaction = FakeInteraction()
        attempts = []

        async def flaky_send(content=None, *, view=None, **kwargs):
            attempts.append(view)
            if len(attempts) == 1:
                raise discord.HTTPException(
                    SimpleNamespace(status=400, reason="Bad Request"),
                    "Invalid Form Body",
                )
            interaction.sent.append(content)

        interaction.response.send_message = flaky_send
        await cog.open_chooser(interaction, "large")
        assert len(attempts) == 2
        assert attempts[1].saved_select is None       # bare retry
        assert "couldn't be shown" in interaction.sent[0]
    finally:
        cog.cog_unload()


async def test_event_chooser_has_no_mission_data_selects(db):
    # The kind is chosen up front (panel buttons / two-way menu); the event
    # chooser only asks for a schedule — its options live in the modal.
    cog = _missions_cog(db, FakeMissionService())
    try:
        view = MissionChooserView(cog, "event")
        assert view.kind == "event"
        assert view.source_select is None and view.saved_select is None
    finally:
        cog.cog_unload()


async def test_kind_pick_menu_offers_event_and_large(db):
    from fra_bot.cogs.missions import MissionKindPickView

    cog = _missions_cog(db, FakeMissionService())
    try:
        labels = [item.label for item in MissionKindPickView(cog).children]
        assert "Alliance event" in labels
        assert "Large scale alliance mission" in labels
    finally:
        cog.cog_unload()


# ---------------------------------------------------------------------------
# Outcome notification: Discord DM -> in-game PM, never a channel mention
# ---------------------------------------------------------------------------

async def test_closed_dms_fall_back_to_ingame_pm(db):
    import discord

    from fra_bot.cogs.automation import AutomationCog

    await _seed_member(db, 42, "Alice", 10.0, discord_id=100)

    class ClosedDmUser:
        async def send(self, text):
            raise discord.Forbidden(
                SimpleNamespace(status=403, reason="Forbidden"), "DMs closed"
            )

    sent_pms = []
    channel_sends = []

    async def send_new(name, subject, body):
        sent_pms.append((name, subject, body))
        return {"ok": True, "detail": "sent", "thread": None}

    bot = FakeBot(
        db=db, cfg=_cfg(),
        dm_mirror=SimpleNamespace(send_new=send_new),
        add_dynamic_items=lambda *items: None,
        get_user=lambda uid: ClosedDmUser(),
        get_channel=lambda cid: SimpleNamespace(send=channel_sends.append),
    )
    cog = AutomationCog(bot)
    try:
        row = {
            "id": 9, "kind": "building", "status": "done",
            "status_detail": "built hospital #5",
            "requester_mc_id": 42, "requester_name": "Discord Nick",
            "payload": json.dumps({
                "discord_user_id": 100, "channel_id": 555,
                "building_type": "hospital",
                "address": "St Mary Hospital, Grand Rapids",
                "latitude": 42.96, "longitude": -85.67, "building_id": 5,
            }),
        }
        await cog._notify_requester(row)
        assert len(sent_pms) == 1
        name, subject, body = sent_pms[0]
        assert name == "Alice"          # resolved via mc_id, not the nickname
        assert subject == "Building request"
        assert "APPROVED" in body and "**" not in body
        assert channel_sends == []      # never a mention in the channel
    finally:
        cog.cog_unload()

# ---------------------------------------------------------------------------
# The game's saved-missions list: cache + refresh
# ---------------------------------------------------------------------------

_DROPDOWN_HTML = (
    "<div>"
    "<a class='mission_custom_saved_restore' "
    "params='{\"caption\": \"Big Fire Drill\", \"need_lf\": \"25\"}'>"
    "Big Fire Drill (Alice)</a>"
    "<a class='mission_custom_saved_restore' "
    "params='{\"caption\": \"Dock Blaze\", \"need_rw\": \"5\"}'>"
    "Dock Blaze (Bob)</a>"
    "</div>"
)


def _mission_scheduler(db, pages):
    from fra_bot.db.repos import StateRepo
    from fra_bot.services.missions import MissionScheduler

    class _Client:
        def __init__(self):
            self.fetches = 0

        async def fetch_page(self, path, *, referer=None):
            self.fetches += 1
            return pages.get(path, "<html></html>")

    svc = MissionScheduler.__new__(MissionScheduler)
    svc.state = StateRepo(db)
    svc.client = _Client()
    return svc


async def test_refresh_saved_missions_caches_the_dropdown(db):
    svc = _mission_scheduler(db, {"/missionAllianceNew": _DROPDOWN_HTML})
    names = await svc.refresh_saved_missions()
    assert names == ["Big Fire Drill", "Dock Blaze"]
    assert await svc.saved_mission_names() == ["Big Fire Drill", "Dock Blaze"]


async def test_empty_dropdown_never_clobbers_a_known_list(db):
    svc = _mission_scheduler(db, {"/missionAllianceNew": _DROPDOWN_HTML})
    await svc.refresh_saved_missions()
    # A glitchy/empty page later keeps the old names.
    svc2 = _mission_scheduler(db, {"/missionAllianceNew": "<html></html>"})
    names = await svc2.refresh_saved_missions()
    assert names == ["Big Fire Drill", "Dock Blaze"]


async def test_saved_mission_names_empty_without_cache(db):
    svc = _mission_scheduler(db, {})
    assert await svc.saved_mission_names() == []

# ---------------------------------------------------------------------------
# Training chooser: live course list + pagination past Discord's 25-option cap
# ---------------------------------------------------------------------------

async def test_courses_for_adds_the_live_harvest_to_the_catalogue(db):
    from fra_bot.db.repos import StateRepo
    from fra_bot.services.trainings import TRAINING_COURSES_STATE_KEY

    await StateRepo(db).set(TRAINING_COURSES_STATE_KEY, json.dumps({
        "courses": {"fire": {"Brand-New Course": 0, "HazMat": 3}},
        "at": 1,
    }))
    cog = _requests_cog(db)
    try:
        fire = dict(await cog.courses_for("fire"))
        assert "Brand-New Course" in fire
        # The harvest ADDS what the game introduced; it never removes a
        # built-in course. One academy's dropdown is what THAT academy
        # showed on ONE walk, not the alliance's whole course list.
        assert "Technical Rescue Training" in fire
        police = await cog.courses_for("police")
        assert police  # no harvest yet -> built-in catalog fallback
        assert await cog.course_days("fire", "HazMat") == 3
        # A live course with unknown (0) duration, absent from the built-in
        # catalog, stays 0 (no duration to fall back to).
        assert await cog.course_days("fire", "Brand-New Course") == 0
    finally:
        cog.cog_unload()


async def test_course_select_paginates_past_25_options(db):
    from fra_bot.cogs.requests_panel import TrainingChooserView

    cog = _requests_cog(db)
    try:
        view = TrainingChooserView(cog)
        view._courses = [(f"Course {i:02d}", 1) for i in range(30)]
        view._apply_course_page()
        assert len(view.t_select.options) == 25  # 24 courses + the page flip
        assert view.t_select.options[-1].value == "_page"
        assert "page 1/2" in view.t_select.placeholder
        view._page += 1
        view._apply_course_page()
        labels = [o.value for o in view.t_select.options]
        assert "Course 24" in labels and "Course 00" not in labels
        assert "page 2/2" in view.t_select.placeholder
    finally:
        cog.cog_unload()


async def test_course_select_stays_flat_under_25(db):
    from fra_bot.cogs.requests_panel import TrainingChooserView

    cog = _requests_cog(db)
    try:
        view = TrainingChooserView(cog)
        view._courses = [("HazMat", 3)]
        view._apply_course_page()
        assert [o.value for o in view.t_select.options] == ["HazMat"]
    finally:
        cog.cog_unload()


async def test_deny_answers_discord_before_the_slow_board_reply(db):
    # The board reply goes through the MissionChief pacer and can take far
    # longer than Discord's 3-second window: the interaction must already
    # be answered by then, or the admin sees "interaction failed".
    from fra_bot.cogs.automation import AutomationCog

    order = []

    class Response:
        async def send_message(self, text, **kwargs):
            order.append("response")

    async def reply(text):
        order.append("board")

    bot = FakeBot(
        db=db, cfg=_cfg(),
        trainings=SimpleNamespace(reply=reply),
        add_dynamic_items=lambda *items: None,
        get_user=lambda uid: None,
        get_channel=lambda cid: None,
    )
    cog = AutomationCog(bot)
    try:
        repo = AutomationRepo(db)
        rid = await repo.create(
            kind="training", thread_id=5935, post_id=1,
            requester_name="Alice", requester_mc_id=42,
            payload=json.dumps({"trainings": []}),
        )
        await repo.set_status(rid, "failed", "busy")
        interaction = SimpleNamespace(
            response=Response(), message=None, user="Admin",
        )
        await cog.handle_deny(interaction, rid, "no room")
        assert order == ["response", "board"]
        assert (await repo.get(rid))["status_detail"] == "denied by admin: no room"
    finally:
        cog.cog_unload()
