"""Discord layer for MemberSync: ``!verify``, the retry queue and role
upkeep. All texts mirror the reference bot verbatim.

The verified role is granted when a member proves alliance membership
(nickname matches the roster, or a supplied MC id) and removed by the
hourly prune once a linked member leaves the alliance.

A linked member who rejoins the server under a nickname that no longer
matches their MissionChief name is held (DM + admin note) until the
nickname matches again; the rename re-verifies them automatically.
"""

from __future__ import annotations

import datetime as dt
import logging

import discord
from discord.ext import commands, tasks

from ..services.membersync import QUEUE_MAX_ATTEMPTS, MemberSyncService
from .admin import is_fra_admin

log = logging.getLogger(__name__)

#: One alert covers all members: the cause is nearly always the bot's place
#: in the role list, not the member.
_ROLE_ERROR = (
    "membersync: could not %s the Verified role for %s (%s) — the bot's own "
    "role must be above Verified and have Manage Roles"
)

QUEUE_INTERVAL_SECONDS = 120
PRUNE_INTERVAL_HOURS = 1

_EXPIRED_DM = (
    "❌ **Verification Failed**\n\n"
    "We couldn't find your account in the alliance roster after 1.5 hours "
    "of attempts.\n\n"
    "**To fix this:**\n"
    "1. Make sure your **Discord server nickname** matches your "
    "**MissionChief name exactly** (including capitalization)\n"
    "2. If you just joined the alliance, wait a few minutes for the roster "
    "to update\n"
    "3. Run the command `!verify` again to restart the verification process\n\n"
    "**Need help?** Contact an administrator — they can link your account "
    "manually."
)


def _queued_reply(name: str, eta: dt.datetime | None) -> str:
    expected = eta or (
        dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1, minutes=45)
    )
    return (
        "⏳ **Not found in the roster yet.**\n\n"
        "You've been added to the verification queue.\n"
        "The system will automatically check every 2 minutes.\n\n"
        "**Expected completion (next roster update):** "
        f"<t:{int(expected.timestamp())}:R>\n\n"
        "**JUST WAIT** - you don't need to do anything else.\n"
        "Once found, you'll be automatically verified.\n\n"
        "**Tips:**\n"
        f"• Your current display name is: **{name}**\n"
        "• Make sure this matches your MissionChief name exactly "
        "(including capitalization)"
    )


_NAME_MISMATCH = (
    "❌ **We couldn't verify you.**\n\n"
    "Your name is not in the alliance roster **and** the alliance logs show "
    "no recent join under **{name}** — so your Discord nickname almost "
    "certainly doesn't match your MissionChief name.\n\n"
    "**To fix this:**\n"
    "1. Set your **Discord server nickname** to your **MissionChief name "
    "exactly** (including capitalization)\n"
    "2. Run `!verify` again\n\n"
    "**Need help?** Contact an administrator — they can link your account "
    "manually."
)

_REJOIN_RENAME = (
    "👋 **Welcome back to Fire & Rescue Academy!**\n\n"
    "Your Discord account is linked to the MissionChief account "
    "{account}, but your server nickname is now **{name}**.\n\n"
    "**Before you can be verified again:**\n"
    "1. Set your **Discord server nickname** to your **MissionChief name "
    "exactly** (including capitalization)\n"
    "2. That's it — you're re-verified automatically as soon as it "
    "matches (or run `!verify`)\n\n"
    "**Need help?** Contact an administrator."
)


def _rejoin_account(expected_name: str | None, mc_user_id: int | None) -> str:
    if expected_name:
        return f"**{expected_name}**"
    return f"`{mc_user_id}`" if mc_user_id else "on record"


_CONTRIBUTION_REMINDER = (
    "💰 **One more thing:** your alliance donation is currently below the "
    "required minimum of 5% (Code of Conduct rule 4.1).\n\n"
    "**How to set it:**\n"
    "1. Open the menu → **Show Alliance**\n"
    "2. Go to **Alliance Funds**\n"
    "3. Set your donation to at least **5%**\n\n"
    "These funds build the hospitals, prisons and academies everyone uses. "
    "Thank you! 🚒"
)


class MemberSyncCog(commands.Cog):
    def __init__(self, bot) -> None:
        self.bot = bot
        self.service = MemberSyncService(bot.db, mc=bot.mc, cfg=bot.cfg)
        self.queue_loop.start()
        self.prune_loop.start()

    def cog_unload(self) -> None:
        self.queue_loop.cancel()
        self.prune_loop.cancel()

    # -- helpers -----------------------------------------------------------

    def _guild(self) -> discord.Guild | None:
        guild_id = self.bot.cfg.discord.guild_id
        if guild_id:
            return self.bot.get_guild(guild_id)
        return self.bot.guilds[0] if self.bot.guilds else None

    def _role(self, guild: discord.Guild | None) -> discord.Role | None:
        role_id = getattr(self.bot.cfg.discord, "verified_role_id", 0)
        if guild is None or not role_id:
            return None
        return guild.get_role(role_id)

    async def _grant_role(self, member: discord.Member, *, reason: str) -> None:
        role = self._role(member.guild)
        if role is not None and role not in member.roles:
            try:
                await member.add_roles(role, reason=reason)
            except discord.HTTPException as exc:
                log.error(_ROLE_ERROR, "add", member, exc,
                          extra={"alert_key": "verified-role"})

    async def _dm(self, user: discord.abc.User, text: str) -> None:
        try:
            await user.send(text[:1900])
        except (discord.Forbidden, discord.HTTPException):
            pass

    # -- member-facing command ----------------------------------------------

    @commands.hybrid_command(name="verify")
    @commands.cooldown(1, 30, commands.BucketType.user)
    async def verify(self, ctx: commands.Context) -> None:
        """Link your Discord account to your MissionChief account.

        Your server nickname must match your MissionChief name exactly —
        that match IS the proof of ownership (a self-supplied MC id would
        let anyone claim any account). Admins can link exceptions with
        `!link`.
        """
        if ctx.guild is None:
            await ctx.send("❌ This can only be used in a server.")
            return
        outcome = await self.service.request_verification(
            ctx.author.id, ctx.author.display_name, None, ctx.guild.id
        )
        if outcome.outcome == "already_verified":
            role = self._role(ctx.guild)
            if role is not None and role not in ctx.author.roles:
                # Missing the role = possibly a rejoin the bot never saw
                # (it was offline): the nickname check applies first.
                held = await self._hold_if_renamed(ctx.author)
                if held is not None:
                    await ctx.send(
                        "❌ You rejoined the server under a different name — "
                        "set your server nickname to your MissionChief name "
                        "first, then you'll be verified again. Check your DMs."
                    )
                    return
            await self._grant_role(ctx.author, reason="MemberSync: ensure verified role")
            await ctx.send("✅ You are already verified.")
            return
        if outcome.outcome == "already_queued":
            await ctx.send(
                "⏳ **You're already in the verification queue!**\n\n"
                f"Attempts so far: {outcome.attempts}/{QUEUE_MAX_ATTEMPTS}\n\n"
                "**PLEASE BE PATIENT** - the system is working automatically.\n"
                "You don't need to run this command again. Just wait."
            )
            return
        if outcome.outcome in ("approved", "approved_from_logs"):
            await self.bot.log_member_action(
                action="verified",
                detail=f"linked to MC {outcome.mc_user_id}",
                discord_user_id=ctx.author.id,
                mc_user_id=outcome.mc_user_id,
                actor_name=ctx.author.display_name,
            )
            await self._grant_role(ctx.author, reason="MemberSync auto verified")
            await ctx.send(
                "✅ **Verified!** Your account has been linked and you've "
                "been granted the Verified role."
            )
            dm = (
                f"✅ Your MissionChief account `{outcome.mc_user_id}` has been "
                "verified and linked to your Discord account!"
            )
            # Fresh joins (verified straight from the join logs) always
            # start at 0% donation; roster members below the minimum get
            # the same friendly nudge.
            rate = outcome.contribution_rate
            min_rate = self.bot.cfg.automation.tax_warnings.min_rate
            if outcome.outcome == "approved_from_logs" or (
                rate is not None and rate < min_rate
            ):
                dm += "\n\n" + _CONTRIBUTION_REMINDER
            await self._dm(ctx.author, dm)
            return
        if outcome.outcome == "rename_required":
            await self._dm(
                ctx.author,
                _REJOIN_RENAME.format(
                    account=_rejoin_account(outcome.expected_name, outcome.mc_user_id),
                    name=ctx.author.display_name,
                ),
            )
            await ctx.send(
                "❌ You rejoined the server under a different name — set your "
                "server nickname to your MissionChief name first, then you'll "
                "be verified again. Check your DMs."
            )
            return
        if outcome.outcome == "name_mismatch":
            await self._dm(
                ctx.author,
                _NAME_MISMATCH.format(name=ctx.author.display_name),
            )
            await ctx.send(
                "❌ Not found in the roster **or** the recent join logs — "
                "your nickname probably doesn't match your MissionChief "
                "name. Check your DMs for how to fix it."
            )
            return
        # queued (logs unreachable, or an unknown MC id was supplied)
        await self._dm(
            ctx.author,
            _queued_reply(ctx.author.display_name, outcome.roster_eta),
        )
        await ctx.send(
            "🔍 Not found in the roster yet — you've been added to the "
            "verification queue. Check your DMs for details."
        )

    @verify.error
    async def verify_error(self, ctx: commands.Context, error) -> None:
        if isinstance(error, commands.CommandOnCooldown):
            await ctx.send(
                f"⏳ Please wait {error.retry_after:.0f}s before trying again."
            )
        else:
            raise error

    # -- server rejoin ----------------------------------------------------------

    def _is_our_guild(self, guild: discord.Guild) -> bool:
        ours = self._guild()
        return ours is not None and guild.id == ours.id

    async def _hold_if_renamed(self, member: discord.Member):
        """Run the rejoin nickname check for a linked member. On a mismatch
        the link is held, the Verified role (if any) removed, the member
        DMed and the admins told — returns that ``rename_required`` outcome.
        Returns ``None`` when there is nothing to hold (no link, or the
        nickname still matches)."""
        outcome = await self.service.check_rejoin(member.id, member.display_name)
        if outcome is None or outcome.outcome != "rename_required":
            return None
        role = self._role(member.guild)
        if role is not None and role in member.roles:
            try:
                await member.remove_roles(
                    role, reason="MemberSync: rejoined under another name"
                )
            except discord.HTTPException as exc:
                log.error(_ROLE_ERROR, "remove", member, exc,
                          extra={"alert_key": "verified-role"})
        account = _rejoin_account(outcome.expected_name, outcome.mc_user_id)
        await self._dm(
            member, _REJOIN_RENAME.format(account=account, name=member.display_name)
        )
        await self.bot.notify_admin(
            f"🔁 {member.mention} rejoined as **{member.display_name}** — "
            f"linked to MC {account} (`{outcome.mc_user_id}`). Verified is "
            "held until the nickname matches."
        )
        return outcome

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        """A linked member rejoining under a mismatching nickname is held
        until they rename — before this, leaving and rejoining under any
        name got the Verified role straight back."""
        if member.bot or not self._is_our_guild(member.guild):
            return
        try:
            if await self._hold_if_renamed(member) is not None:
                return
            link = await self.service.links.get_by_discord(member.id)
            if link is None or link["status"] != "approved":
                return
            # Same name as before: entitled again if still in the alliance
            # (the hourly restore would get there too).
            active = await self.service.members.active_members()
            if link["mc_user_id"] in active:
                await self._grant_role(
                    member, reason="MemberSync: rejoined, nickname matches"
                )
        except Exception:
            log.exception("membersync: rejoin check failed for %s", member)

    async def _release_hold(self, member: discord.Member) -> None:
        """A held member's name changed: verify them on the spot if it now
        matches."""
        outcome = await self.service.resolve_rejoin_hold(
            member.id, member.display_name
        )
        if outcome is None:
            return
        await self.bot.log_member_action(
            action="verified",
            detail=f"re-verified after rejoin, linked to MC {outcome.mc_user_id}",
            discord_user_id=member.id,
            mc_user_id=outcome.mc_user_id,
            actor_name=member.display_name,
        )
        await self._grant_role(member, reason="MemberSync: rejoin nickname fixed")
        await self._dm(
            member,
            f"✅ Thanks! Your nickname matches your MissionChief account "
            f"`{outcome.mc_user_id}` again — you're verified.",
        )

    @commands.Cog.listener()
    async def on_member_update(
        self, before: discord.Member, after: discord.Member
    ) -> None:
        """Server nickname changed."""
        if (
            after.bot or before.display_name == after.display_name
            or not self._is_our_guild(after.guild)
        ):
            return
        try:
            await self._release_hold(after)
        except Exception:
            log.exception("membersync: rejoin re-verify failed for %s", after)

    @commands.Cog.listener()
    async def on_user_update(self, before: discord.User, after: discord.User) -> None:
        """Account-wide display name changed — that IS the display name of a
        member without a server nickname (no member update is sent)."""
        if after.bot:
            return
        guild = self._guild()
        member = guild.get_member(after.id) if guild is not None else None
        if member is None:
            return
        try:
            await self._release_hold(member)
        except Exception:
            log.exception("membersync: rejoin re-verify failed for %s", member)

    # -- staff commands -------------------------------------------------------

    @commands.command(name="link")
    @is_fra_admin()
    async def link(
        self, ctx: commands.Context, member: discord.Member, mc_id: int
    ) -> None:
        """Manually link a Discord member to an MC account and verify them."""
        await self.service.approve_manual(member.id, mc_id, ctx.author.id)
        await self.bot.log_member_action(
            action="verified",
            detail=f"manually linked to MC {mc_id} by {ctx.author.display_name}",
            discord_user_id=member.id, mc_user_id=mc_id,
            actor_name=member.display_name,
        )
        await self._grant_role(member, reason=f"MemberSync manual link by {ctx.author}")
        await self._dm(
            member,
            f"✅ Your MissionChief account `{mc_id}` has been verified and "
            "linked to your Discord account!",
        )
        await ctx.send(f"✅ Linked {member.mention} to MC `{mc_id}` and granted the role.")

    @commands.command(name="membersync")
    @is_fra_admin()
    async def membersync_status(self, ctx: commands.Context) -> None:
        """MemberSync health: link counts, the retry queue, role config."""
        links = await self.service.links.all_approved()
        queued = await self.service.links.queue_all()
        role = self._role(self._guild())
        lines = [
            f"verified role: {role.mention if role else '⚠️ not set (`!fra set verified_role @role`)'}",
            f"approved links: {len(links)}",
            f"retry queue: {len(queued)} member(s)",
        ]
        for row in queued[:10]:
            lines.append(
                f"• <@{row['discord_id']}> — attempt "
                f"{row['attempts']}/{QUEUE_MAX_ATTEMPTS}"
            )
        if len(queued) > 10:
            lines.append(f"… and {len(queued) - 10} more")
        await ctx.send(
            "🔗 **MemberSync**\n" + "\n".join(lines)[:1900],
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @commands.command(name="verifyall")
    @is_fra_admin()
    async def verify_all(self, ctx: commands.Context) -> None:
        """Backfill verification for the whole server: every Discord member
        whose nickname matches an active roster name is linked and gets the
        Verified role — nobody has to run `!verify` themselves. No DMs are
        sent (a server-wide sweep must not spam hundreds of inboxes)."""
        import asyncio

        if ctx.guild is None:
            await ctx.send("❌ This can only be used in a server.")
            return
        role = self._role(ctx.guild)
        if role is None:
            await ctx.send(
                "⚠️ No verified role configured — "
                "`!fra set verified_role @role` first."
            )
            return
        names = {
            m.id: m.display_name for m in ctx.guild.members if not m.bot
        }
        message = await ctx.send(
            f"⏳ Matching {len(names)} server members against the roster…"
        )
        matches = await self.service.backfill_matches(names)
        linked = 0
        for discord_id, roster_row in matches:
            member = ctx.guild.get_member(discord_id)
            if member is None:
                continue
            await self.service.approve_manual(
                discord_id, roster_row["mc_user_id"], reviewer_id=ctx.author.id
            )
            await self.bot.log_member_action(
                action="verified",
                detail=f"backfill link to MC {roster_row['mc_user_id']} (!verifyall)",
                discord_user_id=discord_id, mc_user_id=roster_row["mc_user_id"],
                actor_name=member.display_name,
            )
            await self._grant_role(member, reason="MemberSync backfill (!verifyall)")
            linked += 1
            if linked % 25 == 0:
                await message.edit(
                    content=f"⏳ Backfill running… {linked}/{len(matches)} linked"
                )
            await asyncio.sleep(1.0)  # be gentle with the role-add rate limit
        unmatched = len(names) - len(matches)
        await message.edit(
            content=(
                f"✅ Backfill done: **{linked}** member(s) linked and verified, "
                f"{unmatched} had no roster match or were already linked. "
                "The rest can still use `!verify` (e.g. after fixing their "
                "nickname)."
            )
        )

    async def remove_link(self, discord_id: int, *, by: str) -> tuple[bool, bool]:
        """Delete the link and take the verified role off. Returns
        (there was a link, the role is gone). Shared by `!unlink` and
        `/dossier`."""
        removed = await self.service.links.delete(discord_id)
        guild = self._guild()
        member = guild.get_member(discord_id) if guild is not None else None
        role = self._role(guild)
        if member is None or role is None or role not in member.roles:
            return removed, True
        try:
            await member.remove_roles(role, reason=f"MemberSync unlink by {by}")
        except discord.HTTPException as exc:
            log.error(_ROLE_ERROR, "remove", member, exc,
                      extra={"alert_key": "verified-role"})
            return removed, False
        return removed, True

    @commands.command(name="unlink")
    @is_fra_admin()
    async def unlink(self, ctx: commands.Context, member: discord.Member) -> None:
        """Remove a member's MC link and the verified role."""
        removed, _ = await self.remove_link(member.id, by=str(ctx.author))
        await ctx.send(
            f"{'✅ Unlinked' if removed else 'ℹ️ No link found for'} {member.mention}."
        )

    # -- background loops -------------------------------------------------------

    @tasks.loop(seconds=QUEUE_INTERVAL_SECONDS)
    async def queue_loop(self) -> None:
        try:
            guild = self._guild()
            if guild is None:
                return
            queued = await self.service.links.queue_all()
            if not queued:
                return
            names: dict[int, str | None] = {}
            for row in queued:
                member = guild.get_member(row["discord_id"])
                names[row["discord_id"]] = member.display_name if member else None
            for discord_id, outcome, mc_user_id in await self.service.process_queue(names):
                member = guild.get_member(discord_id)
                if member is None:
                    continue
                if outcome == "approved":
                    await self._grant_role(member, reason="MemberSync auto verified")
                    await self._dm(
                        member,
                        f"✅ Your MissionChief account `{mc_user_id}` has been "
                        "verified and linked to your Discord account!",
                    )
                elif outcome == "expired":
                    await self._dm(member, _EXPIRED_DM)
        except Exception:
            log.exception("membersync queue loop failed")

    @tasks.loop(hours=PRUNE_INTERVAL_HOURS)
    async def prune_loop(self) -> None:
        try:
            guild = self._guild()
            role = self._role(guild)
            if guild is None or role is None:
                return
            for discord_id, mc_user_id in await self.service.prune_candidates():
                member = guild.get_member(discord_id)
                if member is None or role not in member.roles:
                    continue
                try:
                    await member.remove_roles(
                        role, reason="MemberSync: left the alliance"
                    )
                except discord.HTTPException as exc:
                    log.error(_ROLE_ERROR, "remove", member, exc,
                              extra={"alert_key": "verified-role"})
                    continue
                log.info("membersync: removed verified role from %s (MC %s)",
                         member, mc_user_id)
                await self.bot.notify_admin(
                    f"👋 Removed Verified from {member.mention} — "
                    f"MC `{mc_user_id}` left the alliance."
                )
            # The old bot's auto-restore, ported: everyone with a valid
            # link who is still in the alliance carries the role — an
            # accidentally removed role heals within the hour, and a
            # member who REJOINS the alliance gets it back automatically.
            for discord_id, mc_user_id in await self.service.restore_candidates():
                member = guild.get_member(discord_id)
                if member is None or role in member.roles:
                    continue
                # Missing the role: possibly a rejoin under another name the
                # bot never saw (offline at the time). Checked at grant time,
                # not from the candidate snapshot, so a hold set meanwhile
                # by on_member_join is honoured too.
                if await self._hold_if_renamed(member) is not None:
                    continue
                try:
                    await member.add_roles(
                        role,
                        reason="MemberSync auto-restore: approved link, "
                               "still in the alliance",
                    )
                except discord.HTTPException as exc:
                    log.error(_ROLE_ERROR, "restore", member, exc,
                              extra={"alert_key": "verified-role"})
                    continue
                log.info("membersync: restored verified role for %s (MC %s)",
                         member, mc_user_id)
                await self.bot.notify_admin(
                    f"♻️ Restored Verified for {member.mention} — approved "
                    f"link, MC `{mc_user_id}` is (still) in the alliance."
                )
        except Exception:
            log.exception("membersync prune loop failed")

    @queue_loop.before_loop
    @prune_loop.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()
