"""Discord bot wiring: services, scheduler and cogs."""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import logging

import discord
from discord.ext import commands

from .config import Config
from .core import admin_alerts
from .core.admin_alerts import NO_ALERT, ActionLine
from .core.pacing import HumanPacer
from .core.loop_watchdog import LoopStallWatchdog
from .core.scheduler import Scheduler
from .db.database import Database
from .db.repos import StateRepo
from .geo.geocoder import Geocoder
from .presence import PresenceManager
from .mc.client import MissionChiefClient
from .services.applications_sync import ApplicationsSyncService
from .services.board_cleanup import BoardCleanupService
from .services.building_upgrade import BuildingUpgradeService
from .services.buildings import BuildingsService
from .services.events import EventsService
from .services.logs_sync import LogsSyncService
from .services.members_sync import MembersSyncService
from .services.missions import MissionScheduler
from .services.trainings import TrainingsService
from .services.treasury_sync import TreasurySyncService

log = logging.getLogger(__name__)

# Periodic safety net for requests stranded in 'processing'. A request older
# than STALE_PROCESSING_MINUTES is considered stuck (browser builds finish well
# under this), and the sweep runs every STALE_SWEEP_INTERVAL_MINUTES.
STALE_PROCESSING_MINUTES = 15
STALE_SWEEP_INTERVAL_MINUTES = 5
# The 12h board tidy-up checks for due deletions this often (live mode only).
BOARD_CLEANUP_INTERVAL_MINUTES = 10
#: Last alliance-wide upgrade sweep (ISO). The job ticks every 30 min and
#: compares against ``upgrade_sweep_hours`` so the interval is live-settable
#: without rescheduling, and a restart can't replay the sweep.
UPGRADE_SWEEP_STATE_KEY = "building_upgrade:last_sweep"
#: A sync job that failed this many times in a row does not fix itself.
JOB_FAILURES_BEFORE_ALERT = 3


def _parse_hhmm(value: str, *, default: tuple[int, int] = (3, 0)) -> tuple[int, int]:
    """Parse a ``"HH:MM"`` string into (hour, minute); fall back on garbage."""
    try:
        hour_s, minute_s = str(value).split(":", 1)
        hour, minute = int(hour_s), int(minute_s)
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour, minute
    except (ValueError, AttributeError):
        pass
    return default


class FRABot(commands.Bot):
    def __init__(self, cfg: Config) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        super().__init__(command_prefix="!", intents=intents)

        self.cfg = cfg
        self.db = Database(cfg.database.path)
        self.pacer = HumanPacer(
            min_delay=cfg.missionchief.min_delay,
            max_delay=cfg.missionchief.max_delay,
            max_per_minute=cfg.missionchief.max_requests_per_minute,
            cooldown_seconds=cfg.missionchief.circuit_breaker_cooldown_minutes * 60.0,
        )
        self.mc = MissionChiefClient(cfg.missionchief, self.pacer)
        self.scheduler = Scheduler()
        self.loop_watchdog = LoopStallWatchdog()
        self.geocoder = Geocoder(
            StateRepo(self.db),
            base_url=cfg.geocoding.base_url,
            api_key=cfg.geocoding.api_key,
            api_key_param=cfg.geocoding.api_key_param,
            contact_email=cfg.geocoding.contact_email,
            min_interval=cfg.geocoding.min_interval,
        )
        self.presence = PresenceManager(self)

        from .reporting import ReportRegistry
        from .reporting.reports import register_builtin_reports

        self.reports = ReportRegistry()
        register_builtin_reports(self.reports, self.db)
        # Per-job locks so a manual !fra sync can't run a second copy of
        # a job that's already running on the scheduler (which would
        # duplicate ledger rows and repeat real MissionChief actions).
        self._job_locks: dict[str, asyncio.Lock] = {}
        #: Consecutive MissionChief failures per job (see _guarded).
        self._job_failures: dict[str, int] = {}
        # Collects ERROR log records for the admin-action channel; from
        # here on, so errors during startup are reported too.
        self.error_alerts = admin_alerts.ErrorAlertHandler()

        self.members_sync = MembersSyncService(cfg, self.mc, self.db)
        self.applications_sync = ApplicationsSyncService(self.mc, self.db)
        from .services.chat_sync import ChatSyncService

        self.chat_sync = ChatSyncService(self.mc, self.db)
        # New-member welcome: greet joins in the game chat (on by default).
        from .services.welcome import WelcomeService

        self.welcome = WelcomeService(cfg, self.db, self.chat_sync)
        # Answers "how do I start a training?" (game chat + Discord; both off
        # by default).
        from .services.training_help import TrainingHelpService

        self.training_help = TrainingHelpService(cfg, self.chat_sync)
        self.logs_sync = LogsSyncService(cfg, self.mc, self.db)
        self.treasury_sync = TreasurySyncService(cfg, self.mc, self.db)

        # Phase 2 board automation.
        self.trainings = TrainingsService(cfg, self.mc, self.db)
        self.buildings = BuildingsService(cfg, self.mc, self.db, self.geocoder)
        # On-command alliance hospital/prison level + extension upgrades, also
        # used to finish a freshly-built academy by buying its extensions.
        self.building_upgrade = BuildingUpgradeService(cfg, self.mc, self.db)
        # Academy build panel: fixed-address academy builds, reusing the
        # building service's browser builder + live-funds read + geocoder, and
        # the upgrade service to buy the new academy's extensions.
        from .services.academy import AcademyService

        self.academy = AcademyService(
            cfg, self.db, self.buildings, upgrader=self.building_upgrade
        )
        # Events and custom missions both start large alliance missions on the
        # same alliance-wide free cooldown; a shared lock serializes their
        # check-then-start so one free window is never double-spent.
        self._large_mission_lock = asyncio.Lock()
        self.events = EventsService(
            cfg, self.mc, self.db, self.geocoder, start_lock=self._large_mission_lock
        )
        # Custom "Own mission" scheduling (Discord panel/slash + board).
        self.missions_service = MissionScheduler(
            cfg, self.mc, self.db, self.geocoder, start_lock=self._large_mission_lock
        )
        # The 12h board tidy-up: removes handled request posts (live only).
        self.board_cleanup = BoardCleanupService(cfg, self.mc, self.db)
        # The automation watchdog: detects stuck training/building requests,
        # re-kicks the queue where safe and reports blocking reasons.
        from .services.watchdog import AutomationWatchdog

        self.watchdog = AutomationWatchdog(cfg, self.db, self)
        # Member tax (5% donation) warnings — the old bot's system, ported.
        from .services.tax_warnings import TaxWarningService

        self.tax_warnings = TaxWarningService(cfg, self.mc, self.db)
        # Game-log sanction review (reference: sanctionmanager's log scan):
        # kicks/chat bans in the alliance log import as unverified
        # sanctions for a human Confirm/Dismiss — except the bot's own
        # documented tax auto-kicks.
        from .services.sanction_review import SanctionReviewService

        self.sanction_review = SanctionReviewService(cfg, self.db)
        # Sanction manager v2: issuing (real in-game mutes), mute expiry
        # bookkeeping + log verification, and the CoC-5 escalation engine.
        from .services.sanctions import SanctionService

        self.sanction_service = SanctionService(cfg, self.mc, self.db)
        # /dossier: find anyone, act on them, prove removals on the roster.
        from .services.member_desk import MemberDeskService

        self.member_desk = MemberDeskService(
            cfg, self.mc, self.db, self.sanction_service,
        )
        # The missions-database forum: every einsaetze.json mission as a
        # tagged forum post, synced daily.
        from .services.missions_forum import MissionsForumService

        self.missions_forum = MissionsForumService(cfg, self.mc, self.db, self)
        # The vehicles-database forum: every LSSM vehicle as a tagged forum
        # post, synced daily (fetched from GitHub, so no MissionChief traffic).
        from .services.vehicles_forum import VehiclesForumService

        self.vehicles_forum = VehiclesForumService(cfg, self.db, self)
        # In-game DM mirror: every PM conversation ↔ one forum thread,
        # with staff replies routed back into the game.
        from .services.dm_mirror import DmMirrorService

        self.dm_mirror = DmMirrorService(cfg, self.mc, self.db, self)
        # Outage watcher: turns the traffic the bot already makes into the
        # two messages members care about — the game is down / it is back.
        from .services.mc_status import MissionChiefStatusService

        self.mc_status = MissionChiefStatusService(cfg, self.mc, self.db, self)
        # Sent tax warnings mirror into the DM forum at send time (like the
        # reference bot): outgoing-only conversations live in the game's
        # SENT box and may never show on the inbox page the scan reads.
        self.tax_warnings.mirror = self.dm_mirror.mirror_now
        # "Why did you leave?" PMs to members who left on their own.
        from .services.leave_feedback import LeaveFeedbackService

        self.leave_feedback = LeaveFeedbackService(cfg, self.mc, self.db)
        self.leave_feedback.mirror = self.dm_mirror.mirror_now
        # The in-game "Important Alliance Announcements" line, managed
        # from Discord (`!fra announce`), optionally auto-refreshed.
        from .services.announcements import AnnouncementsService

        self.announcements = AnnouncementsService(
            cfg, self.mc, self.db,
            availability=self.trainings.cached_availability,
        )
        # Board building overrides are admin-only; the service is
        # Discord-free, so the guild lookup is injected here.
        self.buildings.is_admin_mc_id = self._mc_id_is_admin
        # So the service can raise the alarm when it refuses a duplicate
        # build without depending on Discord itself.
        self.buildings.notify_action = self.notify_action
        # Same injection: the treasury sync must be able to say that a
        # period's final income snapshot was not stored.
        self.treasury_sync.notify_admin = self.notify_admin
        # Credit rank roles (the old bot's RoleBasedCredits, ported).
        from .services.rank_roles import RankRolesService

        self.rank_roles = RankRolesService(cfg, self.db, self)
        # Open requests of members who left the alliance — cleaned up right
        # after each successful roster sweep (see _members_sync_job).
        from .services.leaver_cleanup import LeaverCleanupService

        self.leaver_cleanup = LeaverCleanupService(self.db, self)

        self._jobs_started = False

    async def setup_hook(self) -> None:
        logging.getLogger().addHandler(self.error_alerts)
        self.loop_watchdog.start()
        await self.db.connect()
        from .db.repos import RunsRepo

        orphans = await RunsRepo(self.db).close_orphans()
        if orphans:
            log.info("Marked %d interrupted scrape run(s) as failed", orphans)
        # Re-apply the operator's `!fra set` overrides on top of config.yaml
        # BEFORE anything reads cfg — including the startup sweeps below:
        # their requeue-vs-flag decision keys off dry_run, and deciding it
        # from the YAML value while an override says otherwise mislabels
        # every interrupted request on every restart.
        from .core.settings import apply_stored_overrides
        from .db.repos import StateRepo

        for line in await apply_stored_overrides(self.cfg, StateRepo(self.db)):
            log.info("settings: %s", line)
        self.mc.reconfigure_pacing(self.cfg.missionchief)

        from .db.repos import AutomationRepo, MissionsRepo

        # In dry-run nothing real can have half-run, so re-queue an interrupted
        # request instead of failing it with a scary "verify on MissionChief".
        requeue = self.cfg.automation.dry_run
        stranded = await AutomationRepo(self.db).sweep_processing(requeue=requeue)
        if stranded:
            log.warning(
                "%s %d board request(s) interrupted mid-action",
                "Re-queued" if requeue else "Flagged", stranded,
            )
        stranded_missions = await MissionsRepo(self.db).sweep_processing(requeue=requeue)
        if stranded_missions:
            log.warning(
                "%s %d scheduled mission(s) interrupted mid-start",
                "Re-queued" if requeue else "Flagged", stranded_missions,
            )

        # Scheduled reports: keep the YAML list as the reset point, then
        # apply the operator's `!fra reports` override on top.
        from .core import scheduled_reports as sched_reports

        self.yaml_scheduled_reports = self.cfg.reports.scheduled
        if await sched_reports.apply_stored(self.cfg, StateRepo(self.db)):
            log.info(
                "settings: reports.scheduled overridden (%d entries via "
                "!fra reports)", len(self.cfg.reports.scheduled),
            )

        await self.mc.start()
        await self.geocoder.start()

        from .cogs.academy import AcademyCog, AcademyPanelView
        from .cogs.admin import AdminCog
        from .cogs.automation import AutomationCog
        from .cogs.chat_bridge import ChatBridgeCog
        from .cogs.sanctions import SanctionsCog
        from .cogs.training_help import TrainingHelpCog
        from .cogs.faq import FaqCog
        from .cogs.game_sync import GameSyncCog
        from .cogs.profile import ProfileCog
        from .cogs.timeline import TimelineCog
        from .cogs.dossier import DossierCog, DossierPanelView
        from .cogs.eventpinger import EventPingerCog
        from .cogs.member_desk import MemberDeskCog
        from .cogs.membersync import MemberSyncCog
        from .cogs.missions import MissionPanelView, MissionsCog
        from .cogs.notifications import NotificationsCog
        from .cogs.classes_panel import ClassesPanelCog
        from .cogs.dm_mirror import DmMirrorCog
        from .cogs.panels import PanelKeeperCog
        from .cogs.reporting import ReportingCog
        from .cogs.reports import ReportsCog
        from .cogs.requests_panel import RequestPanelView, RequestsCog

        await self.add_cog(AdminCog(self))
        await self.add_cog(NotificationsCog(self))
        await self.add_cog(ReportsCog(self))
        await self.add_cog(AutomationCog(self))
        await self.add_cog(ReportingCog(self))
        await self.add_cog(MissionsCog(self))
        await self.add_cog(RequestsCog(self))
        await self.add_cog(MemberSyncCog(self))
        await self.add_cog(DossierCog(self))
        await self.add_cog(EventPingerCog(self))
        await self.add_cog(PanelKeeperCog(self))
        await self.add_cog(DmMirrorCog(self))
        await self.add_cog(ClassesPanelCog(self))
        await self.add_cog(AcademyCog(self))
        await self.add_cog(ChatBridgeCog(self))
        await self.add_cog(TrainingHelpCog(self))
        await self.add_cog(SanctionsCog(self))
        await self.add_cog(TimelineCog(self))
        await self.add_cog(MemberDeskCog(self))
        await self.add_cog(FaqCog(self))
        await self.add_cog(ProfileCog(self))
        await self.add_cog(GameSyncCog(self))

        # Persistent panels survive restarts; register their views.
        missions_cog = self.get_cog("MissionsCog")
        if missions_cog is not None:
            self.add_view(MissionPanelView(missions_cog))
        dossier_cog = self.get_cog("DossierCog")
        if dossier_cog is not None:
            self.add_view(DossierPanelView(dossier_cog))
        requests_cog = self.get_cog("RequestsCog")
        if requests_cog is not None:
            self.add_view(RequestPanelView(requests_cog))
        academy_cog = self.get_cog("AcademyCog")
        if academy_cog is not None:
            self.add_view(AcademyPanelView(academy_cog))
        game_sync_cog = self.get_cog("GameSyncCog")
        if game_sync_cog is not None:
            from .cogs.game_sync import GameSyncPanelView

            self.add_view(GameSyncPanelView(game_sync_cog))
        dm_cog = self.get_cog("DmMirrorCog")
        if dm_cog is not None:
            from .cogs.dm_mirror import DmPanelView

            self.add_view(DmPanelView(dm_cog))

        # Register the /mission slash command with the guild for fast
        # propagation (global sync can take up to an hour).
        if self.cfg.discord.guild_id:
            guild = discord.Object(id=self.cfg.discord.guild_id)
            self.tree.copy_global_to(guild=guild)
            try:
                await self.tree.sync(guild=guild)
            except discord.HTTPException as exc:
                log.error("Slash-command sync failed: %s", exc)

        # The local web console shares this process's DB handle and paced
        # MC client — never run it as a second process against the DB.
        if self.cfg.web.enabled:
            from .web.server import WebConsole

            self.web = WebConsole(self)
            try:
                await self.web.start()
            except OSError as exc:  # port in use: the bot must still boot
                log.error("web console failed to start: %s", exc)
                self.web = None

    async def on_command_error(self, ctx, error) -> None:
        from discord.ext import commands as _commands

        if isinstance(error, _commands.CommandNotFound):
            return
        if isinstance(error, _commands.CheckFailure):
            try:
                await ctx.send("⛔ You don't have permission to use that command.")
            except discord.HTTPException:
                pass
            return
        if isinstance(error, _commands.UserInputError):
            try:
                await ctx.send(f"⚠️ {error}")
            except discord.HTTPException:
                pass
            return
        if isinstance(error, _commands.CommandOnCooldown):
            try:
                await ctx.send(
                    f"⏳ That command is on cooldown — try again in "
                    f"{error.retry_after:.0f}s."
                )
            except discord.HTTPException:
                pass
            return
        log.exception("Command error in %s", getattr(ctx, "command", None), exc_info=error)
        try:
            await ctx.send("❌ Something went wrong running that command.")
        except discord.HTTPException:
            pass

    async def on_ready(self) -> None:
        log.info("Logged in to Discord as %s (%s)", self.user, self.user.id)
        if not self._jobs_started:
            self._jobs_started = True
            self.presence.start()
            self._start_jobs()
            await self._announce_restart_if_updated()

    async def _announce_restart_if_updated(self) -> None:
        """If we just restarted from !fra update / !fra restart, confirm."""
        from .selfupdate import read_and_clear_restart_marker

        marker = read_and_clear_restart_marker(self.cfg.database.path)
        if not marker:
            return
        channel = self.get_channel(int(marker.get("channel_id", 0)))
        if channel is None:
            return
        old_rev, new_rev = marker.get("old_rev", "?"), marker.get("new_rev", "?")
        reason = marker.get("reason", "update")
        if reason == "restart":
            description = f"Restarted (config reloaded) — running `{new_rev}`."
        elif old_rev != new_rev:
            description = f"Update applied — now running `{new_rev}` (was `{old_rev}`)."
        else:
            description = f"Restarted — running `{new_rev}`."
        embed = discord.Embed(
            title="✅ Bot restarted",
            colour=discord.Colour.green(),
            description=description,
        )
        try:
            await channel.send(embed=embed)
        except discord.HTTPException as exc:
            log.warning("Could not post restart confirmation: %s", exc)

    def _start_jobs(self) -> None:
        sync = self.cfg.sync
        sched = self.scheduler
        sched.add_interval_job(
            self._flush_error_alerts, minutes=1, name="error-alerts",
            initial_delay_seconds=15.0,
        )

        sched.add_interval_job(
            self._guarded(self.applications_sync.run, "applications"),
            minutes=sync.applications_interval,
            name="applications",
            initial_delay_seconds=20.0,
        )
        sched.add_interval_job(
            self._guarded(self._members_sync_job, "members"),
            minutes=sync.members_interval,
            name="members",
            initial_delay_seconds=90.0,
        )
        # Greet freshly joined members in the game chat. ALWAYS registered;
        # the automation.welcome.enabled switch is read live (a no-op tick
        # while off), so `!fra set welcome.enabled on` needs no restart.
        sched.add_interval_job(
            self._guarded(self.welcome.run, "welcome"),
            minutes=5,
            name="welcome",
            initial_delay_seconds=180.0,
        )
        # Ask members who left (not kicked) why. ALWAYS registered; the
        # automation.leave_feedback.enabled switch is read live.
        sched.add_interval_job(
            self._guarded(self._leave_feedback_pass, "leave-feedback"),
            minutes=10,
            name="leave-feedback",
            initial_delay_seconds=420.0,
        )
        # Re-render + save the announcements line. ALWAYS registered; the
        # automation.announcements.{enabled,interval_minutes} settings are
        # read live — the 5-minute tick only acts once the interval passed.
        sched.add_interval_job(
            self._guarded(self._announcements_pass, "announcements"),
            minutes=5,
            name="announcements",
            initial_delay_seconds=480.0,
        )
        sched.add_interval_job(
            self._guarded(self.logs_sync.run, "logs"),
            minutes=sync.logs_interval,
            name="logs",
            initial_delay_seconds=45.0,
        )
        sched.add_interval_job(
            self._guarded(self.treasury_sync.sync_balance_and_income, "treasury"),
            minutes=sync.treasury_interval,
            name="treasury",
            initial_delay_seconds=300.0,
        )
        sched.add_interval_job(
            self._guarded(self.buildings.finish_pending, "building-finisher"),
            minutes=30,
            name="building-finisher",
            initial_delay_seconds=420.0,
        )
        sched.add_interval_job(
            self._guarded(self.treasury_sync.backfill_step, "expenses-backfill"),
            minutes=sync.expenses_backfill_interval,
            name="expenses-backfill",
            initial_delay_seconds=600.0,
        )
        # Full alliance-log history walk (no-ops once complete). Marks old
        # rows already-posted so history never floods the feed.
        sched.add_interval_job(
            self._guarded(self.logs_sync.backfill_step, "logs-backfill"),
            minutes=sync.logs_backfill_interval,
            name="logs-backfill",
            initial_delay_seconds=660.0,
        )
        sched.add_interval_job(
            self._guarded(
                self.treasury_sync.sync_expenses_incremental, "expenses"
            ),
            minutes=sync.expenses_interval,
            name="expenses",
            initial_delay_seconds=420.0,
        )
        # Final pre-reset capture of the daily/monthly income standings.
        # Close to the game's midnight-UTC reset so the snapshot reflects the
        # full day, but with a safety margin for the fetch to finish first.
        # Pinned to the GAME's reset clock (GAME_TZ) — never the display
        # timezone — and not New York either: the game resets at 00:00 UTC
        # (20:00 NY in summer), so a 23:55-NY capture landed four hours
        # into the NEXT day and filed its near-empty list under the
        # finished day. This one shot IS the day's final
        # standings, so a transient fetch error retries within the margin
        # instead of silently leaving the day without its capture.
        async def _pre_reset_capture() -> None:
            from .mc.errors import MissionChiefError

            for attempt in range(3):
                try:
                    await self.treasury_sync.sync_balance_and_income()
                    return
                except MissionChiefError as exc:
                    if attempt == 2:
                        raise
                    log.warning(
                        "pre-reset capture attempt %d failed (%s); retrying",
                        attempt + 1, exc,
                    )
                    await asyncio.sleep(45.0)

        sched.add_daily_job(
            self._guarded(_pre_reset_capture, "pre-reset"),
            at=dt.time(23, 55),
            timezone="UTC",
            name="treasury-pre-reset",
        )

        # Phase 2 board automation pollers. ALWAYS registered; each poll
        # checks its own switch LIVE (services' poll_enabled) and returns
        # instantly when off. Gating registration on the switch instead
        # made `!fra set training.enabled on` a trap: the flag flipped in
        # memory (intake accepted requests, the one-shot kick ran) but the
        # retry poll didn't exist until restart, stranding any request
        # whose first attempt hit a transient 'busy'.
        automation = self.cfg.automation
        sched.add_interval_job(
            self._guarded(self.trainings.poll, "board-trainings"),
            minutes=automation.training.interval,
            name="board-trainings",
            initial_delay_seconds=150.0,
        )
        sched.add_interval_job(
            self._guarded(self.buildings.poll, "board-buildings"),
            minutes=automation.building.interval,
            name="board-buildings",
            initial_delay_seconds=210.0,
        )
        # The watchdog is ALWAYS registered, whatever the switches say —
        # its whole point is to speak up when the pipeline is silently
        # blocked (switch off, dead job, wedged lock, rotten login).
        sched.add_interval_job(
            self._guarded(self.watchdog.run, "automation-watchdog"),
            minutes=5,
            name="automation-watchdog",
            initial_delay_seconds=240.0,
        )
        # Game-log sanction review: always registered, the switch is read
        # live per pass (`!fra set sanctions.game_log_review_enabled`).
        sched.add_interval_job(
            self._guarded(self._sanction_review_pass, "sanction-review"),
            minutes=5,
            name="sanction-review",
            initial_delay_seconds=330.0,
        )
        # Academy panel builds queued because funds were low: drain + retry.
        # The buttons themselves work regardless of this switch (they build on
        # click); this only auto-resumes builds that had to wait for funds.
        # Run the drain whenever the panel is live (channel set), even if the
        # `enabled` flag is off, otherwise a low-funds click is orphaned: the
        # panel promises auto-retry but nothing would ever drain the queue.
        # (Draining only ever retries builds a member/admin/autoscale
        # explicitly queued — it starts nothing on its own.) Always
        # registered, switches read live: autoscale/enabled can be flipped
        # on at runtime, and a queued build must never sit undrained just
        # because every switch was off at startup.
        async def _drain_academy_queue_if_on() -> None:
            enabled = self.cfg.automation.academy.enabled
            autoscale = self.cfg.automation.academy.autoscale
            panel = int(getattr(self.cfg.discord.channels, "academy_panel", 0) or 0)
            if not (enabled or panel or autoscale):
                return
            await self.academy.process_queue()

        sched.add_interval_job(
            self._guarded(_drain_academy_queue_if_on, "academy-builds"),
            minutes=automation.academy.interval,
            name="academy-builds",
            initial_delay_seconds=200.0,
        )

        # The jobs below spend alliance funds AUTONOMOUSLY (no member click
        # behind them), so each requires its own explicit switch — a live
        # panel channel must not be enough. Always registered, switch read
        # live each pass, so `!fra set` applies without a restart.
        async def _sweep_extensions_if_enabled() -> None:
            # Academy extensions unlock one at a time (~7 days each); a slow
            # sweep buys the next available one on each of our academies so
            # they max out over the following weeks without hammering.
            if not self.cfg.automation.academy.enabled:
                # The sweep used to ride on the panel channel alone; after
                # the switch became required it must not stop SILENTLY on a
                # deployment that relied on that — say so, every pass (4x/day).
                if int(getattr(self.cfg.discord.channels, "academy_panel", 0) or 0):
                    log.info(
                        "academy extension sweep is OFF (automation.academy."
                        "enabled=false) — run `!fra set academy.enabled on` "
                        "to resume buying extensions"
                    )
                return
            await self.academy.sweep_extensions()

        sched.add_interval_job(
            self._guarded(_sweep_extensions_if_enabled, "academy-extensions"),
            minutes=360,
            name="academy-extensions",
            initial_delay_seconds=900.0,
        )

        # Auto-scale: build a new academy when a discipline runs out of free
        # classrooms (own switch, off by default — it spends alliance funds).
        # Hourly, matching the training availability refresh, with a debounce
        # + 24h cooldown so one transient reading can't spawn a fleet.
        async def _autoscale_if_enabled() -> None:
            if not self.cfg.automation.academy.autoscale:
                return
            await self.academy.autoscale()

        sched.add_interval_job(
            self._guarded(_autoscale_if_enabled, "academy-autoscale"),
            minutes=60,
            name="academy-autoscale",
            initial_delay_seconds=1200.0,
        )
        # Alliance-wide level/extension catch-up. The per-build finisher
        # only follows a FRESH build for a while; anything left half-done
        # during a low-treasury spell used to stay that way forever. This
        # sweep re-walks every alliance hospital/prison and buys what has
        # become affordable, bounded per run and gated on the funds floor.
        # Registered unconditionally with the interval read LIVE, so
        # `!fra set automation.building.upgrade_sweep_hours` needs no
        # restart; 0 turns it off.
        async def _upgrade_sweep_if_due() -> None:
            hours = int(
                getattr(self.cfg.automation.building, "upgrade_sweep_hours", 0) or 0
            )
            if hours <= 0 or not self.cfg.automation.building.enabled:
                return
            state = StateRepo(self.db)
            now = dt.datetime.now(dt.timezone.utc)
            last_raw = await state.get(UPGRADE_SWEEP_STATE_KEY)
            if last_raw:
                try:
                    if now - dt.datetime.fromisoformat(last_raw) < dt.timedelta(
                        hours=hours
                    ):
                        return
                except ValueError:
                    pass
            await state.set(UPGRADE_SWEEP_STATE_KEY, now.isoformat())
            report = await self.building_upgrade.upgrade_all(
                execute=not self.cfg.automation.dry_run
            )
            if report.actions or report.errors or report.funds_blocked:
                await self.notify_admin(
                    "🏗️ **Building upgrade sweep**\n"
                    + report.summary(floor=self.cfg.automation.building.min_alliance_funds)[:1800]
                )
                await self.notify_report(
                    "🏗️ **Building upgrade sweep**",
                    [ln for ln in report.lines if isinstance(ln, ActionLine)],
                )

        sched.add_interval_job(
            self._guarded(_upgrade_sweep_if_due, "building-upgrade-sweep"),
            minutes=30,
            name="building-upgrade-sweep",
            initial_delay_seconds=900.0,
        )
        # Daily worldwide auto-build: one hospital + one prison at a real OSM
        # location. Scheduled even in dry-run (it reports what it would build);
        # the build itself honours dry_run and the funds floor.
        # Registered UNCONDITIONALLY — daily_build() reads the enabled
        # switch itself, so `!fra set …daily_build_enabled on` takes effect
        # without a restart. (Conditional registration silently made that
        # setting a no-op until the next reboot.) The run reports to the
        # admin channel: a build that is skipped for funds, a missing
        # browser or an exhausted Overpass search must be VISIBLE, not
        # buried in the log file.
        hour, minute = _parse_hhmm(automation.building.daily_build_time)

        async def _daily_build_and_report() -> None:
            summary = await self.buildings.daily_build()
            if summary:
                await self.notify_report(
                    "🏗️ **Daily worldwide auto-build**", summary
                )

        sched.add_daily_job(
            self._guarded(_daily_build_and_report, "daily-build"),
            at=dt.time(hour, minute),
            timezone=self.cfg.reports.timezone,
            name="daily-build",
        )
        # The unified mission scheduler handles BOTH request boards — the
        # events board (kind=event) and the mission board (kind=large) — plus
        # the Discord queue and the rotation. Always registered; the poll
        # reads the three switches live and no-ops when all are off.
        sched.add_interval_job(
            self._guarded(self.missions_service.poll, "missions"),
            minutes=automation.mission.interval,
            name="missions",
            initial_delay_seconds=270.0,
        )
        # Safety net: release requests/missions stranded in 'processing' (an
        # action interrupted while the bot kept running). The startup sweep
        # only catches ones stranded across a restart; this catches the rest
        # without needing a restart. DB-only, so always on.
        sched.add_interval_job(
            self._sweep_stale_processing,
            minutes=STALE_SWEEP_INTERVAL_MINUTES,
            name="stale-sweep",
            initial_delay_seconds=120.0,
        )
        # The 12h board tidy-up: delete handled request posts. Destructive and
        # board-facing, so live mode only — in dry-run the other bot owns the
        # board and nothing is ever scheduled for deletion anyway.
        if not automation.dry_run:
            sched.add_interval_job(
                self._guarded(self.board_cleanup.sweep, "board-cleanup"),
                minutes=BOARD_CLEANUP_INTERVAL_MINUTES,
                name="board-cleanup",
                initial_delay_seconds=330.0,
            )
        # Daily missions-forum sync: post new einsaetze.json missions,
        # refresh changed ones. Discord-only writes; the JSON fetch is a
        # paced read, so this is safe regardless of dry_run.
        if automation.missions_forum.enabled:
            hour, minute = _parse_hhmm(
                automation.missions_forum.sync_time, default=(4, 0)
            )
            sched.add_daily_job(
                self._guarded(self._missions_forum_pass, "missions-forum"),
                at=dt.time(hour, minute),
                timezone=self.cfg.reports.timezone,
                name="missions-forum",
            )
            # Hourly catch-up while the initial backfill is incomplete: an
            # interrupted run (restart, crash) otherwise stalls the forum
            # until the next day's sync. A DB-only no-op once complete.
            sched.add_interval_job(
                self._guarded(self._missions_forum_catchup, "missions-forum"),
                minutes=60,
                name="missions-forum-catchup",
                initial_delay_seconds=480.0,
            )
        # The vehicles-database forum: same shape as the missions forum, but
        # the catalog is fetched from GitHub, so it never touches the game.
        if automation.vehicles_forum.enabled:
            hour, minute = _parse_hhmm(
                automation.vehicles_forum.sync_time, default=(4, 30)
            )
            sched.add_daily_job(
                self._guarded(self._vehicles_forum_pass, "vehicles-forum"),
                at=dt.time(hour, minute),
                timezone=self.cfg.reports.timezone,
                name="vehicles-forum",
            )
            sched.add_interval_job(
                self._guarded(self._vehicles_forum_catchup, "vehicles-forum"),
                minutes=60,
                name="vehicles-forum-catchup",
                initial_delay_seconds=540.0,
            )
        # Credit rank roles: hourly sync of Discord rank roles against
        # MissionChief earned credits (Discord-only writes; role changes
        # mirror the roster, like the verified role).
        if automation.rank_roles.enabled:
            sched.add_interval_job(
                self._guarded(self._rank_roles_pass, "rank-roles"),
                minutes=automation.rank_roles.interval,
                name="rank-roles",
                initial_delay_seconds=540.0,
            )
        # In-game DM mirror: scan the PM inbox and mirror conversations to
        # the forum. Read-only on the game side, so it runs in dry-run too
        # (thread replies into the game DO honour dry_run).
        if automation.dm_mirror.enabled:
            sched.add_interval_job(
                self._guarded(self._dm_mirror_pass, "dm-mirror"),
                minutes=automation.dm_mirror.interval,
                name="dm-mirror",
                initial_delay_seconds=240.0,
            )
        # MissionChief outage watcher: ALWAYS registered — the switch is
        # read live per pass, and a watcher you have to restart the bot to
        # enable is useless exactly when the game is already down. Makes no
        # MissionChief request itself; it only reads what the other jobs'
        # traffic recorded.
        sched.add_interval_job(
            self._guarded(self._mc_status_pass, "mc-status"),
            minutes=2,
            name="mc-status",
            initial_delay_seconds=150.0,
        )
        # Member tax (5% donation) warnings: escalating in-game PMs, reset
        # the moment a member fixes their donation. Every action lands in
        # the admin channel.
        if automation.tax_warnings.enabled:
            sched.add_interval_job(
                self._guarded(self._tax_warning_pass, "tax-warnings"),
                minutes=max(1, automation.tax_warnings.interval_hours) * 60,
                name="tax-warnings",
                initial_delay_seconds=900.0,
            )
        # Hourly free-classroom walk. ALWAYS registered: this job is the
        # ONLY place the availability cache and the live course catalog
        # get refreshed — the board guide and the Discord chooser render
        # from that cache, so the board-trainings poll tick never walks
        # the academies itself (a walk inside the tick held the job lock
        # for its whole bulk-paced duration and starved the poll). The
        # Discord panel render part is skipped when no channel is set.
        sched.add_interval_job(
            self._guarded(self._class_availability_pass, "class-availability"),
            minutes=60,
            name="class-availability",
            initial_delay_seconds=180.0,
        )
        # Saved-missions list for the Discord mission chooser: one form
        # fetch per pass (also refreshed opportunistically on every large
        # mission start).
        sched.add_interval_job(
            self._guarded(self.missions_service.refresh_saved_missions,
                          "saved-missions"),
            minutes=360,
            name="saved-missions",
            initial_delay_seconds=600.0,
        )
        log.info(
            "Background jobs scheduled (automation: dry_run=%s, training=%s, "
            "building=%s, events=%s, mission=%s)",
            automation.dry_run, automation.training.enabled,
            automation.building.enabled, automation.events.enabled,
            automation.mission.enabled,
        )

    async def _members_sync_job(self) -> None:
        """The roster sweep, plus the clean-up that depends on its result.

        Chained rather than scheduled on its own so the clean-up always
        reads a FRESH roster: a scrape that raised (or was blocked by the
        retention guard) never reaches the removals, which is exactly what
        should happen — a half-read members page must not look like half
        the alliance walked out.
        """
        await self.members_sync.run()
        try:
            await self.leaver_cleanup.run()
        except Exception:
            log.exception("leaver request cleanup failed")
        # Lowering the donation below the minimum is answered right away.
        # Same lock as the 6-hourly scan (sends aren't idempotent); when
        # that one is running, the drop waits for it or the next sync.
        lock = self.job_lock("tax-warnings")
        if not lock.locked():
            try:
                async with lock:
                    lines = await self.tax_warnings.warn_dropped()
                if lines:
                    await self.notify_report("💰 **Tax warnings**", lines)
            except Exception:
                log.exception("donation drop warnings failed")

    async def _missions_forum_pass(self) -> None:
        """One missions-forum sync, with anything noteworthy (new posts,
        edits, new tags, failures) mirrored to the admin channel. The
        watchdog timeout guarantees a hung run can never hold the job
        lock forever (which would silently stop all future syncs)."""
        try:
            summary = await asyncio.wait_for(
                self.missions_forum.sync(), timeout=45 * 60
            )
        except asyncio.TimeoutError:
            # Continues by itself next run, so not an admin alert.
            log.error("Missions-forum sync timed out after 45 min", extra=NO_ALERT)
            await self.notify_admin(
                "📚 **Missions forum**\n⏱️ sync timed out after 45 min — "
                "aborted; the next run continues where it left off"
            )
            return
        if summary.get("error") or summary.get("changed"):
            await self.notify_report(
                "📚 **Missions forum**", self._summary_lines(summary)
            )

    async def _missions_forum_catchup(self) -> None:
        """Continue the missions-forum backfill between daily syncs. Free
        (one DB read, no MissionChief traffic) once the backfill is done."""
        from .db.repos import StateRepo
        from .services.missions_forum import STATE_BACKFILL_DONE

        if await StateRepo(self.db).get(STATE_BACKFILL_DONE) is not None:
            return
        await self._missions_forum_pass()

    async def _vehicles_forum_pass(self) -> None:
        """One vehicles-forum sync, with anything noteworthy mirrored to the
        admin channel. The watchdog guarantees a hung run can never hold the
        job lock forever."""
        try:
            summary = await asyncio.wait_for(
                self.vehicles_forum.sync(), timeout=45 * 60
            )
        except asyncio.TimeoutError:
            log.error("Vehicles-forum sync timed out after 45 min", extra=NO_ALERT)
            await self.notify_admin(
                "🚒 **Vehicles forum**\n⏱️ sync timed out after 45 min — "
                "aborted; the next run continues where it left off"
            )
            return
        if summary.get("error") or summary.get("changed"):
            await self.notify_report(
                "🚒 **Vehicles forum**", self._summary_lines(summary)
            )

    async def _vehicles_forum_catchup(self) -> None:
        """Continue the vehicles-forum backfill between daily syncs. Free (one
        DB read, no traffic) once the backfill is done."""
        from .db.repos import StateRepo
        from .services.vehicles_forum import STATE_BACKFILL_DONE

        if await StateRepo(self.db).get(STATE_BACKFILL_DONE) is not None:
            return
        await self._vehicles_forum_pass()

    async def _rank_roles_pass(self) -> None:
        """One rank-role sync; noteworthy outcomes go to the admin channel."""
        summary = await self.rank_roles.sync()
        if summary.get("error") or summary.get("changed"):
            await self.notify_report(
                "🎖️ **Rank roles**", self._summary_lines(summary)
            )

    async def _class_availability_pass(self) -> None:
        """Hourly: refresh the free-classroom cache (reusing a fresh guide
        walk when there is one) and re-render the class-availability panel."""
        await self.trainings.refresh_availability()
        cog = self.get_cog("ClassesPanelCog")
        if cog is not None:
            await cog.reload_snapshot()
        keeper = self.get_cog("PanelKeeperCog")
        if keeper is not None:
            await keeper.ensure("classes")

    async def _mc_status_pass(self) -> None:
        """Announce a MissionChief outage / recovery to members, and mirror
        the transition into the admin log. Local-state only: no game
        request, so it keeps working while the circuit breaker holds all
        traffic — which is precisely when an outage is running."""
        line = await self.mc_status.check()
        if line:
            await self.notify_admin(line)

    async def _dm_mirror_pass(self) -> None:
        """One DM inbox scan; only errors are surfaced to the admin channel
        (new mirrored messages are visible in the forum itself — and a
        broken system-message channel or failed system post counts as an
        error, not something to swallow)."""
        summary = await self.dm_mirror.scan()
        if (
            summary.get("error") or summary.get("failed")
            or summary.get("system_failed") or summary.get("system_warning")
        ):
            await self.notify_report(
                "📬 **DM mirror**", self._summary_lines(summary)
            )

    async def _leave_feedback_pass(self) -> None:
        lines = await self.leave_feedback.run()
        if lines:
            await self.notify_admin(
                "👋 **Leave feedback**\n" + "\n".join(lines)[:1800]
            )

    async def _announcements_pass(self) -> None:
        lines = await self.announcements.run()
        if lines:
            await self.notify_report("📢 **Alliance announcements**", lines)

    async def _tax_warning_pass(self) -> None:
        """One warning scan, with every action mirrored to Discord: what
        an admin must do to admin_actions, the rest to the admin log."""
        lines = await self.tax_warnings.scan()
        if lines:
            await self.notify_report("💰 **Tax warnings**", lines)

    async def _sanction_review_pass(self) -> None:
        """Import new game-log moderation entries and post their review
        notices (the sanctions cog owns the Discord side). The same tick
        runs the sanction service's sweep: mute expiry bookkeeping,
        chat-ban log verification, and the auto escalation pass."""
        result = await self.sanction_review.scan()
        if result["created"]:
            cog = self.get_cog("SanctionsCog")
            if cog is not None:
                await cog.post_reviews(result["created"])
        lines = await self.sanction_service.sweep()
        lines += await self.member_desk.sweep()
        if lines:
            await self.notify_report("⚖️ **Sanctions**", lines)

    @staticmethod
    def _summary_lines(summary: dict) -> list[str]:
        """A sync summary's lines; an ``error`` stopped the whole sync and
        needs an admin."""
        error = summary.get("error")
        return [
            ActionLine(line, key=f"summary:{line}") if line == error else line
            for line in summary["lines"]
        ]

    def _guarded(self, func, name: str):
        """Wrap a sync job so scheduler jobs log-and-continue on errors,
        and pause quietly while the circuit breaker is open."""

        async def runner() -> None:
            from .core.pacing import CircuitOpenError
            from .mc.errors import MissionChiefError

            # Fired-stamp BEFORE the lock check: the watchdog uses it to
            # tell "scheduler stopped firing" apart from "the job fires
            # but its lock has been held for ages" — the poll-side
            # heartbeat alone can't distinguish those.
            try:
                await StateRepo(self.db).set(
                    f"heartbeat:fired:{name}",
                    dt.datetime.now(dt.timezone.utc).isoformat(),
                )
            except Exception:  # noqa: BLE001 — a stamp must never kill a job
                pass
            lock = self.job_lock(name)
            if lock.locked():
                log.info("Job %s already running; skipping this tick", name)
                return
            async with lock:
                self.presence.mark_running(name)
                try:
                    await func()
                    self._job_failures.pop(name, None)
                except CircuitOpenError as exc:
                    log.warning("Job %s skipped: %s", name, exc)
                except MissionChiefError as exc:
                    log.error("Job %s failed: %s", name, exc, extra=NO_ALERT)
                    await self._report_job_failure(name, exc)
                finally:
                    self.presence.mark_done(name)

        return runner

    async def _report_job_failure(self, name: str, exc: Exception) -> None:
        """One failed run is retried by itself and only goes to the admin
        log. A job that keeps failing needs an admin — unless MissionChief
        itself is down, which has its own notice."""
        from .mc.errors import LoginError

        failures = self._job_failures.get(name, 0) + 1
        self._job_failures[name] = failures
        text = f"⚠️ Sync job **{name}** failed: {exc}"
        if (
            failures < JOB_FAILURES_BEFORE_ALERT
            or self.mc.health.outage_seconds() > 0
        ):
            await self.notify_admin(text)
            return
        # A broken login fails every job: that is one problem, not twenty.
        key = "job:login" if isinstance(exc, LoginError) else f"job:{name}"
        await self.notify_action(f"{text} ({failures}x in a row)", key=key)

    async def _flush_error_alerts(self) -> None:
        """Post the collected ERROR log records (discord.error_alerts)."""
        found = self.error_alerts.drain()
        if not getattr(self.cfg.discord, "error_alerts", True):
            return
        await self.notify_report(
            "🛠️ **Something went wrong in the bot** (details in the log file)",
            [ActionLine(f"• {text}", key=key) for key, text in found],
        )

    def job_lock(self, name: str) -> asyncio.Lock:
        """The shared lock for a job, so scheduled and manual runs of the
        same job never overlap."""
        lock = self._job_locks.get(name)
        if lock is None:
            lock = asyncio.Lock()
            self._job_locks[name] = lock
        return lock

    async def _sweep_stale_processing(self) -> None:
        """Release board requests / missions stuck in 'processing' for longer
        than STALE_PROCESSING_MINUTES, so a stranded one self-heals without a
        restart. DB-only; the scheduler already isolates failures."""
        from .db.repos import AutomationRepo, MissionsRepo

        cutoff = (
            dt.datetime.now(dt.timezone.utc)
            - dt.timedelta(minutes=STALE_PROCESSING_MINUTES)
        ).isoformat(timespec="seconds")
        # Dry-run: re-queue rather than fail (nothing real can have half-run).
        requeue = self.cfg.automation.dry_run
        requests = await AutomationRepo(self.db).sweep_stale_processing(cutoff, requeue=requeue)
        missions = await MissionsRepo(self.db).sweep_stale_processing(cutoff, requeue=requeue)
        if requests or missions:
            n = requests + missions
            if requeue:
                log.info("Stale-sweep re-queued %d dry-run request(s) stuck in processing", n)
            else:
                log.warning(
                    "Stale-sweep released %d request(s) stuck in processing (>%dm)",
                    n, STALE_PROCESSING_MINUTES,
                )
                await self.notify_action(
                    f"🧹 Released {n} request(s) stuck in processing for over "
                    f"{STALE_PROCESSING_MINUTES} min — please verify nothing "
                    "half-ran on MissionChief."
                )

    # ------------------------------------------------------------------
    # Discord helpers
    # ------------------------------------------------------------------

    def channel_for(self, key: str) -> discord.abc.Messageable | None:
        channel_id = getattr(self.cfg.discord.channels, key, 0)
        if not channel_id:
            return None
        return self.get_channel(channel_id)

    async def notify_admin(self, message: str) -> None:
        channel = self.channel_for("admin_log")
        if channel is None:
            return
        try:
            await channel.send(message[:1900])
        except discord.HTTPException as exc:
            log.warning("Could not post to admin channel: %s", exc)

    async def notify_action(
        self, message: str, *, key: str | None = None
    ) -> bool:
        """Tell the admins about something THEY have to do.

        With *key*, the same problem is repeated at most once per
        ``REPEAT_HOURS``. Falls back to the admin log when the channel is
        missing or refuses the message; returns whether it was posted."""
        return await self.notify_report(None, [ActionLine(message, key=key)])

    async def notify_report(self, title: str | None, lines: list[str]) -> bool:
        """Post report lines: every :class:`ActionLine` to the admin-action
        channel, the rest to the admin log. Returns False when an action
        line could not be posted anywhere."""
        head = f"{title}\n" if title else ""
        rest = [ln for ln in lines if not isinstance(ln, ActionLine)]
        if rest:
            await self.notify_admin(head + "\n".join(rest)[:1800])
        due = [
            ln for ln in lines
            if isinstance(ln, ActionLine) and await self._action_due(ln.key)
        ]
        if not due:
            return True
        # Never cut off: a dropped line is an action nobody takes.
        for text in admin_alerts.chunks(due):
            if not await self._send_action(head + text):
                return False
        for line in due:
            await self._action_sent(line.key)
        return True

    async def _send_action(self, text: str) -> bool:
        channels = [
            self.channel_for("admin_actions"), self.channel_for("admin_log"),
        ]
        for channel in channels:
            if channel is None:
                continue
            try:
                await channel.send(
                    text[:2000],
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return True
            except discord.HTTPException as exc:
                log.warning("Could not post an admin action: %s", exc)
        log.error("Admin action not posted anywhere: %s", text, extra=NO_ALERT)
        return False

    @staticmethod
    def _action_key(key: str) -> str:
        return "action_notice:" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]

    async def _action_due(self, key: str | None) -> bool:
        if key is None:
            return True
        last = await StateRepo(self.db).get(self._action_key(key))
        if not last:
            return True
        age = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(last)
        return age >= dt.timedelta(hours=admin_alerts.REPEAT_HOURS)

    async def _action_sent(self, key: str | None) -> None:
        if key is not None:
            await StateRepo(self.db).set(
                self._action_key(key),
                dt.datetime.now(dt.timezone.utc).isoformat(),
            )

    async def _mc_id_is_admin(self, mc_user_id: int | None) -> bool:
        """Is this MissionChief account an alliance admin on Discord?

        Resolves MC id → APPROVED verification link → guild member → the
        administrator permission or a role in ``discord.admin_role_ids``.
        Used by the board building override, which spends alliance credits
        on an unverified location and must therefore be admin-only.
        """
        if not mc_user_id:
            return False
        from .db.repos import LinksRepo

        link = await LinksRepo(self.db).get_by_mc(int(mc_user_id))
        if link is None or link["status"] != "approved":
            return False
        guild = self.get_guild(self.cfg.discord.guild_id)
        if guild is None:
            return False
        member = guild.get_member(int(link["discord_id"]))
        if member is None:
            return False
        if member.guild_permissions.administrator:
            return True
        allowed = set(self.cfg.discord.admin_role_ids)
        return any(role.id in allowed for role in member.roles)

    async def log_member_action(
        self, *, action: str, detail: str | None = None,
        discord_user_id: int | None = None, mc_user_id: int | None = None,
        actor_name: str | None = None,
    ) -> None:
        """Record a member's bot-side action in the central member-action
        log (per-member history + the admin feed). MUST never break the
        action it accompanies — failures are logged and swallowed."""
        from .db.repos import MemberActionsRepo

        try:
            await MemberActionsRepo(self.db).log(
                discord_user_id=discord_user_id, mc_user_id=mc_user_id,
                actor_name=actor_name, action=action, detail=detail,
            )
        except Exception:  # noqa: BLE001 — bookkeeping must not break actions
            log.exception("member action log failed (%s)", action)

    async def close(self) -> None:
        log.info("Shutting down…")
        logging.getLogger().removeHandler(self.error_alerts)
        self.loop_watchdog.stop()
        if getattr(self, "web", None) is not None:
            await self.web.stop()
        await self.presence.stop()
        await self.scheduler.stop()
        await self.geocoder.close()
        await self.mc.close()
        await self.db.close()
        await super().close()
