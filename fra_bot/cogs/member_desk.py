"""`/dossier <member>`: one private screen to see and act on a member.

Also opened by the button on the dossier panel. Runs NEXT TO `/member`
and the sanction commands, which keep working unchanged. Lookup, rules and actions live in
``services/member_desk.py``; this file is the Discord side: tabs, the
reason form, and the confirmation in front of every mute, kick and ban.
"""

from __future__ import annotations

import io
import logging
import re
from dataclasses import dataclass

import discord
from discord import app_commands
from discord.ext import commands

from ..services.member_desk import MemberDeskService, Outcome, Person, Standing
from ..services.sanction_rules import (
    COC_RULES,
    VERBAL_WARNING,
    advice_for,
    effective_status,
    ladder_advice,
)
from .admin import is_fra_admin_ctx
from .automation import _can_decide, _is_admin_interaction
from .dossier import _staff_check, dossier_embed
from .sanctions import SANCTION_TYPE_KEYS

log = logging.getLogger(__name__)

TIMEOUT = 900
WARNING_TYPES = [
    t for t in SANCTION_TYPE_KEYS.values() if t.startswith("Warning")
]
MUTE_TYPES = [t for t in SANCTION_TYPE_KEYS.values() if t.startswith("Mute")]
#: action -> the sanction types to choose from (one = nothing to choose).
ACTION_TYPES = {
    "warn": WARNING_TYPES, "mute": MUTE_TYPES,
    "kick": ["Kick"], "ban": ["Ban"],
}


@dataclass
class ActionDraft:
    action: str
    sanction_type: str | None = None
    rule_code: str | None = None
    reason: str | None = None
    notes: str | None = None
    #: Earlier warning/mute this may belong with, and whether it does.
    #: Until somebody chooses: yes when it is about the same rule.
    incident: int | None = None
    same_incident: bool = False
    incident_chosen: bool = False

    @property
    def same_as(self) -> int | None:
        if self.sanction_type == VERBAL_WARNING or not self.same_incident:
            return None
        return self.incident

    @property
    def ready(self) -> bool:
        return bool(self.sanction_type and self.reason)


# -- embeds ----------------------------------------------------------------

def standing_text(standing: Standing, threshold: int) -> str:
    lines = [f"⛔ **{standing.ban}**"] if standing.ban else []
    lines += [
        f"Counts towards removal: **{standing.counting} of {threshold}**",
        f"Verbal warnings: {standing.verbal} (on file, not counted)",
    ]
    if standing.donation:
        lines.append(f"Open donation warnings: {standing.donation} of 3")
    lines.append(f"Latest: {standing.latest or 'nothing on record'}")
    return "\n".join(lines)


def overview_embed(
    person: Person, dossier, standing: Standing, threshold: int,
) -> discord.Embed:
    if dossier is not None:
        embed = dossier_embed(dossier)
        for i, field in enumerate(embed.fields):
            if field.name == "⚖️ Sanctions":
                embed.remove_field(i)  # that line counts verbal warnings
                break
    else:
        embed = discord.Embed(
            title=f"📇 {person.name}"[:256],
            colour=discord.Colour.light_grey(),
            description=(
                f"<@{person.discord_id}>\n➖ No verified MissionChief "
                "account, so there is no game data."
            ),
        )
    embed.add_field(
        name="⚖️ Standing", value=standing_text(standing, threshold)[:1024],
        inline=False,
    )
    embed.set_footer(text="Only you can see this")
    return embed


def sanctions_embed(
    person: Person, rows, standing: Standing, threshold: int,
) -> discord.Embed:
    lines = [
        f"`#{r['id']}` {r['created_at'][:10]} · {r['sanction_type']} · "
        f"{r['reason'][:80]}"
        + (
            f" *({effective_status(r)})*"
            if effective_status(r) != "active" else ""
        )
        for r in rows[:25]
    ] or ["*Nothing on record.*"]
    return discord.Embed(
        title=f"⚖️ Sanctions — {person.name}"[:256],
        colour=discord.Colour.orange(),
        description=(
            standing_text(standing, threshold) + "\n\n" + "\n".join(lines)
        )[:4096],
    )


def sanction_embed(row, history) -> discord.Embed:
    embed = discord.Embed(
        title=f"⚖️ Sanction #{row['id']} — {row['sanction_type']}"[:256],
        colour=discord.Colour.orange(),
        description=(
            f"**Member:** {row['mc_username'] or '?'}\n"
            f"**Status:** {effective_status(row)}\n"
            f"**Reason:** {row['reason']}\n"
            f"**Notes:** {row['notes'] or '—'}\n"
            f"**Recorded by:** {row['admin_name']} on "
            f"{row['created_at'][:16]}"
        )[:4096],
    )
    if history:
        embed.add_field(name="Changes", value="\n".join(
            f"`{h['created_at'][:16]}` {h['action']} by {h['actor']}"
            for h in history[-8:]
        )[:1024], inline=False)
    return embed


# -- views -----------------------------------------------------------------

class _DeskView(discord.ui.View):
    """Every click re-checks staff rights."""

    def __init__(self, cog: "MemberDeskCog", person: Person) -> None:
        super().__init__(timeout=TIMEOUT)
        self.cog = cog
        self.person = person

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if _staff_check(interaction.client, interaction.user):
            return True
        await interaction.response.send_message(
            "You don't have permission to do this.", ephemeral=True
        )
        return False


async def _admin_only(interaction: discord.Interaction) -> bool:
    if _is_admin_interaction(interaction):
        return True
    await interaction.response.send_message(
        "Only admins can do this.", ephemeral=True
    )
    return False


async def _sanction_admin_only(interaction: discord.Interaction) -> bool:
    """Editing and revoking sanctions: admins plus the decision roles."""
    if _can_decide(interaction):
        return True
    return await _admin_only(interaction)


class PickView(_DeskView):
    """Several people match: pick one."""

    def __init__(self, cog, people: list[Person]) -> None:
        super().__init__(cog, people[0])
        self.people = people
        select = discord.ui.Select(
            placeholder="Pick the member…",
            options=[
                discord.SelectOption(
                    label=p.name[:100], value=str(i),
                    description=" · ".join(filter(None, (
                        "in the alliance" if p.is_active else
                        "left the alliance" if p.mc_user_id else
                        "Discord only",
                        f"game id {p.mc_user_id}" if p.mc_user_id else None,
                        f"Discord {p.discord_id}" if p.discord_id else None,
                    )))[:100],
                )
                for i, p in enumerate(people)
            ],
        )

        async def picked(interaction: discord.Interaction) -> None:
            await cog.show(interaction, people[int(select.values[0])])

        select.callback = picked
        self.add_item(select)


class DeskView(_DeskView):
    """The dossier: tabs on top, actions below."""

    def __init__(self, cog, person: Person) -> None:
        super().__init__(cog, person)
        for button, action in (
            (self.mute, "mute"), (self.kick, "kick"), (self.ban, "ban"),
        ):
            button.disabled = cog.desk.blocked(person, action) is not None
        if person.mc_user_id is None or person.discord_id is None:
            self.remove_item(self.unlink)

    @discord.ui.button(label="Overview", emoji="📇", row=0)
    async def overview(self, interaction, button) -> None:
        await self.cog.show(interaction, self.person)

    @discord.ui.button(label="History", emoji="📜", row=0)
    async def history(self, interaction, button) -> None:
        await self.cog.show(interaction, self.person, tab="history")

    @discord.ui.button(label="Full history", emoji="📄", row=2)
    async def export(self, interaction, button) -> None:
        await self.cog.send_history(interaction, self.person)

    @discord.ui.button(label="Sanctions", emoji="⚖️", row=0)
    async def sanctions(self, interaction, button) -> None:
        await self.cog.show(interaction, self.person, tab="sanctions")

    @discord.ui.button(label="Profile", emoji="👤", row=0)
    async def profile(self, interaction, button) -> None:
        await self.cog.show(interaction, self.person, tab="profile")

    @discord.ui.button(label="Warn", style=discord.ButtonStyle.primary, row=1)
    async def warn(self, interaction, button) -> None:
        await self.cog.compose(interaction, self.person, ActionDraft("warn"))

    @discord.ui.button(label="Mute", style=discord.ButtonStyle.primary, row=1)
    async def mute(self, interaction, button) -> None:
        await self.cog.compose(interaction, self.person, ActionDraft("mute"))

    @discord.ui.button(label="Kick", style=discord.ButtonStyle.danger, row=1)
    async def kick(self, interaction, button) -> None:
        await self.cog.compose(
            interaction, self.person, ActionDraft("kick", "Kick"))

    @discord.ui.button(label="Ban", style=discord.ButtonStyle.danger, row=1)
    async def ban(self, interaction, button) -> None:
        await self.cog.compose(
            interaction, self.person, ActionDraft("ban", "Ban"))

    @discord.ui.button(label="Manage sanction (admin)", emoji="✏️", row=2)
    async def manage(self, interaction, button) -> None:
        if await _sanction_admin_only(interaction):
            await self.cog.pick_sanction(interaction, self.person)

    @discord.ui.button(label="Unlink Discord (admin)", emoji="🔗", row=2)
    async def unlink(self, interaction, button) -> None:
        if await _admin_only(interaction):
            await self.cog.confirm_unlink(interaction, self.person)


class ReasonModal(discord.ui.Modal, title="Reason and notes"):
    reason = discord.ui.TextInput(
        label="Reason (the member sees this)",
        style=discord.TextStyle.paragraph, max_length=300,
    )
    notes = discord.ui.TextInput(
        label="Internal notes (staff only)",
        style=discord.TextStyle.paragraph, max_length=500, required=False,
    )

    def __init__(self, on_save, reason: str | None, notes: str | None) -> None:
        super().__init__()
        self._on_save = on_save
        self.reason.default = (reason or "")[:300]
        self.notes.default = (notes or "")[:500]

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self._on_save(
            interaction, str(self.reason).strip(), str(self.notes).strip(),
        )


class ComposeView(_DeskView):
    """Type (when there is a choice), rule or own reason, then on."""

    def __init__(self, cog, person: Person, draft: ActionDraft) -> None:
        super().__init__(cog, person)
        self.draft = draft
        types = ACTION_TYPES[draft.action]
        if len(types) > 1:
            self._add_select("Pick the type…", [
                discord.SelectOption(
                    label=t, value=t, default=t == draft.sanction_type)
                for t in types
            ], self._type_picked)
        self._add_select("Pick the Code of Conduct rule…", [
            discord.SelectOption(
                label=f"{r.code} — {r.title}"[:100], value=r.code,
                default=r.code == draft.rule_code,
            )
            for r in list(COC_RULES.values())[:25]
        ], self._rule_picked)
        self.go.label = (
            "Record warning" if draft.action == "warn" else "Continue"
        )
        if draft.incident is None or draft.sanction_type == VERBAL_WARNING:
            self.remove_item(self.incident)
        else:
            self.incident.label = (
                f"Same incident as #{draft.incident}: "
                f"{'yes' if draft.same_incident else 'no'}"
            )
        self.go.disabled = not draft.ready

    def _add_select(self, placeholder, options, handler) -> None:
        select = discord.ui.Select(placeholder=placeholder, options=options)

        async def callback(interaction: discord.Interaction) -> None:
            handler(select.values[0])
            await self.cog.compose(interaction, self.person, self.draft)

        select.callback = callback
        self.add_item(select)

    def _type_picked(self, value: str) -> None:
        self.draft.sanction_type = value

    def _rule_picked(self, value: str) -> None:
        rule = COC_RULES[value]
        self.draft.rule_code = value
        self.draft.reason = f"{rule.code}. {rule.title}"

    @discord.ui.button(label="Own reason / notes", emoji="📝", row=2)
    async def text(self, interaction, button) -> None:
        draft = self.draft

        async def save(inter, reason: str, notes: str) -> None:
            if reason and reason != draft.reason:
                draft.reason = reason
                # Text added after "1.4. No drama" keeps the rule.
                if draft.rule_code and not reason.startswith(
                    f"{draft.rule_code}. "
                ):
                    draft.rule_code = None
            draft.notes = notes or None
            await self.cog.compose(inter, self.person, draft)

        await interaction.response.send_modal(
            ReasonModal(save, draft.reason, draft.notes)
        )

    @discord.ui.button(label="Same incident", emoji="🔁", row=3)
    async def incident(self, interaction, button) -> None:
        self.draft.same_incident = not self.draft.same_incident
        self.draft.incident_chosen = True
        await self.cog.compose(interaction, self.person, self.draft)

    @discord.ui.button(label="Continue", style=discord.ButtonStyle.primary, row=2)
    async def go(self, interaction, button) -> None:
        if not self.draft.ready or self.is_finished():
            return
        if self.draft.action == "warn":
            self.stop()  # a double click must not warn twice
            await self.cog.execute(interaction, self.person, self.draft)
        else:
            await self.cog.confirm(interaction, self.person, self.draft)

    @discord.ui.button(label="Back", row=2)
    async def back(self, interaction, button) -> None:
        await self.cog.show(interaction, self.person)


class ConfirmView(_DeskView):
    """The question in front of anything that hits the member."""

    def __init__(self, cog, person, label: str, on_yes, on_no) -> None:
        super().__init__(cog, person)
        self.yes.label = label[:80]
        self._on_yes = on_yes
        self._on_no = on_no

    @discord.ui.button(label="Yes", style=discord.ButtonStyle.danger)
    async def yes(self, interaction, button) -> None:
        if self.is_finished():
            return
        self.stop()  # one confirmation, one action
        await self._on_yes(interaction)

    @discord.ui.button(label="No, go back")
    async def no(self, interaction, button) -> None:
        await self._on_no(interaction)


class SanctionPickView(_DeskView):
    def __init__(self, cog, person: Person, rows) -> None:
        super().__init__(cog, person)
        select = discord.ui.Select(
            placeholder="Pick the sanction…",
            options=[
                discord.SelectOption(
                    label=f"#{r['id']} {r['sanction_type']}"[:100],
                    value=str(r["id"]),
                    description=(
                        f"{r['created_at'][:10]} · {effective_status(r)} · "
                        f"{r['reason']}"
                    )[:100],
                )
                for r in rows[:25]
            ],
        )

        async def picked(interaction: discord.Interaction) -> None:
            if await _sanction_admin_only(interaction):
                await cog.show_sanction(
                    interaction, person, int(select.values[0]))

        select.callback = picked
        self.add_item(select)

    @discord.ui.button(label="Back", row=1)
    async def back(self, interaction, button) -> None:
        await self.cog.show(interaction, self.person)


class SanctionView(_DeskView):
    """One sanction: edit or revoke. Admins only."""

    def __init__(self, cog, person: Person, row) -> None:
        super().__init__(cog, person)
        self.row = row
        self.revoke.disabled = effective_status(row) != "active"
        # Only between warnings: retyping a record to "Kick" would claim
        # a removal that never happened.
        if row["sanction_type"] in WARNING_TYPES:
            select = discord.ui.Select(
                placeholder="Change the warning type…",
                options=[
                    discord.SelectOption(
                        label=t, value=t, default=t == row["sanction_type"])
                    for t in WARNING_TYPES
                ],
            )

            async def retype(interaction: discord.Interaction) -> None:
                await cog.edit_sanction(
                    interaction, person, row["id"],
                    sanction_type=select.values[0],
                )

            select.callback = retype
            self.add_item(select)

    async def interaction_check(self, interaction) -> bool:
        return await _sanction_admin_only(interaction)

    @discord.ui.button(label="Edit reason / notes", emoji="📝", row=1)
    async def edit(self, interaction, button) -> None:
        async def save(inter, reason: str, notes: str) -> None:
            if await _sanction_admin_only(inter):
                await self.cog.edit_sanction(
                    inter, self.person, self.row["id"],
                    reason=reason or None, notes=notes,
                )

        await interaction.response.send_modal(
            ReasonModal(save, self.row["reason"], self.row["notes"])
        )

    @discord.ui.button(label="Revoke", style=discord.ButtonStyle.danger, row=1)
    async def revoke(self, interaction, button) -> None:
        await self.cog.confirm_revoke(interaction, self.person, self.row)

    @discord.ui.button(label="Back", row=1)
    async def back(self, interaction, button) -> None:
        await self.cog.show(interaction, self.person, tab="sanctions")


# -- the panel -------------------------------------------------------------

class DossierSearchModal(discord.ui.Modal, title="Find a member"):
    query = discord.ui.TextInput(
        label="Discord id or name, in-game id or name",
        placeholder="e.g. DutchFireFighter or 123456", max_length=100,
    )

    def __init__(self, cog: "MemberDeskCog") -> None:
        super().__init__()
        self._cog = cog

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self._cog.open(interaction, str(self.query))


class DossierPanelView(discord.ui.View):
    """The public button; everything behind it is staff-only and private."""

    def __init__(self, cog: "MemberDeskCog") -> None:
        super().__init__(timeout=None)
        self._cog = cog

    # The old member panel's custom_id: a copy of it that could not be
    # deleted opens the new dossier instead of a dead button.
    @discord.ui.button(
        label="Open dossier", style=discord.ButtonStyle.primary,
        custom_id="fra:dossier:open", emoji="📇",
    )
    async def open_panel(self, interaction, button) -> None:
        if not _staff_check(interaction.client, interaction.user):
            await interaction.response.send_message(
                "You don't have permission to do this.", ephemeral=True
            )
            return
        await interaction.response.send_modal(DossierSearchModal(self._cog))


# -- the cog ---------------------------------------------------------------

class MemberDeskCog(commands.Cog):
    def __init__(self, bot) -> None:
        self.bot = bot

    @property
    def desk(self) -> MemberDeskService:
        return self.bot.member_desk

    @property
    def _threshold(self) -> int:
        return int(
            self.bot.cfg.automation.sanctions.escalation_offense_threshold
        )

    @staticmethod
    async def _render(interaction, *, embed=None, view=None, content=None) -> None:
        """Update the one private message everything happens in."""
        if interaction.response.is_done():
            await interaction.edit_original_response(
                content=content, embed=embed, view=view)
        else:
            await interaction.response.edit_message(
                content=content, embed=embed, view=view)

    @app_commands.command(
        name="dossier", description="Find a member and act on them (staff)")
    @app_commands.describe(
        member="Discord id or name, in-game id or name")
    @app_commands.guild_only()
    async def dossier(
        self, interaction: discord.Interaction, member: str,
    ) -> None:
        await self.open(interaction, member)

    async def open(self, interaction: discord.Interaction, member: str) -> None:
        """Find *member* and show them; shared by command and panel."""
        if not _staff_check(self.bot, interaction.user):
            await interaction.response.send_message(
                "You don't have permission to do this.", ephemeral=True
            )
            return
        # thinking: from the panel's form a plain defer would point every
        # later edit at the PUBLIC panel message instead of a private one.
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        people = await self.desk.find(
            member, guild.members if guild is not None else ())
        if not people:
            await interaction.edit_original_response(content=(
                f"Nobody found for `{member[:100]}`. Try a Discord id, "
                "Discord name, in-game id or in-game name."
            ))
        elif len(people) == 1:
            await self.show(interaction, people[0])
        else:
            await interaction.edit_original_response(
                content=f"{len(people)} matches. Who do you mean?",
                view=PickView(self, people),
            )

    # -- panel (placed and kept current by the panel keeper) ---------------

    def panel_embed(self) -> discord.Embed:
        return discord.Embed(
            title="📇 Member Dossier",
            colour=discord.Colour.blurple(),
            description=(
                "Find a member and see everything on record: requests, "
                "contribution, history and sanctions. Warn, mute, kick or "
                "ban from the same screen.\n\n"
                "Search by Discord id, Discord name, in-game id or in-game "
                "name.\n\n"
                "Staff only. What you open is visible only to you."
            ),
        )

    def panel_view(self) -> discord.ui.View:
        return DossierPanelView(self)

    @commands.command(name="dossierpanel", aliases=["memberpanel"])
    async def dossier_panel(self, ctx: commands.Context) -> None:
        """(Re)post the dossier panel in its channel."""
        if not is_fra_admin_ctx(ctx):
            await ctx.send("⛔ You don't have permission to use that command.")
            return
        keeper = self.bot.get_cog("PanelKeeperCog")
        if keeper is None:
            await ctx.send("Panel keeper not loaded.")
            return
        channel_id = self.bot.cfg.discord.channels.dossier_panel
        channel = self.bot.get_channel(channel_id) if channel_id else None
        if channel is None:
            await ctx.send(
                "⚠️ I can't see the panel channel. Set it with "
                "`!fra set dossier_panel <id>`."
            )
            return
        outcome = await keeper.ensure("member", channel=channel, force=True)
        await ctx.send(f"✅ Dossier panel {outcome} in {channel.mention}.")

    # -- looking -----------------------------------------------------------

    async def show(
        self, interaction, person: Person, *, tab: str = "overview",
        notice: str | None = None,
    ) -> None:
        if tab == "profile" and not interaction.response.is_done():
            await interaction.response.defer()  # may need a REST lookup
        person = await self.desk.refresh(person)
        embed = await self._tab(person, tab)
        await self._render(
            interaction, content=notice, embed=embed,
            view=DeskView(self, person),
        )

    async def _tab(self, person: Person, tab: str) -> discord.Embed:
        if tab == "history":
            from ..services.timeline import build_timeline, render_timeline

            events = await build_timeline(
                self.bot.db, mc_user_id=person.mc_user_id,
                name=person.name if person.mc_user_id is not None else None,
                discord_user_id=person.discord_id,
            )
            return discord.Embed(
                description=render_timeline(person.name, events)[:4096],
                colour=discord.Colour.dark_gold(),
            )
        if tab == "profile":
            return await self._profile(person)
        standing = await self.desk.standing(person)
        if tab == "sanctions":
            return sanctions_embed(
                person, await self.desk.records(person, limit=25), standing,
                self._threshold,
            )
        return overview_embed(
            person, await self.desk.dossier(person), standing,
            self._threshold,
        )

    async def send_history(self, interaction, person: Person) -> None:
        """Everything on file as a text file, next to the dossier."""
        from ..services.member_history import build_history_text

        await interaction.response.defer(ephemeral=True, thinking=True)
        person = await self.desk.refresh(person)
        text = await build_history_text(self.bot.db, self.desk, person)
        slug = re.sub(r"[^A-Za-z0-9_-]+", "_", person.name).strip("_")
        await interaction.followup.send(
            f"📄 Full history of **{discord.utils.escape_markdown(person.name)}**."
            " It includes internal notes, so keep it within the staff.",
            file=discord.File(
                io.BytesIO(text.encode("utf-8-sig")),
                filename=f"history-{slug or person.mc_user_id or 'member'}.txt",
            ),
            ephemeral=True,
        )

    async def _profile(self, person: Person) -> discord.Embed:
        cog = self.bot.get_cog("ProfileCog")
        user = None
        if cog is not None and person.discord_id is not None:
            user = self.bot.get_user(person.discord_id)
            if user is None:
                try:
                    user = await self.bot.fetch_user(person.discord_id)
                except discord.HTTPException:
                    user = None
        if user is None:
            return discord.Embed(
                title=f"👤 {person.name}"[:256],
                description="No Discord account to show a profile for.",
                colour=discord.Colour.light_grey(),
            )
        return await cog.profile_embed(user)

    # -- acting ------------------------------------------------------------

    async def compose(self, interaction, person: Person, draft: ActionDraft) -> None:
        standing = await self.desk.standing(person)
        earlier = await self.desk.incident_candidate(person, draft.action)
        earlier_id = earlier["id"] if earlier is not None else None
        if earlier_id != draft.incident:
            draft.incident, draft.incident_chosen = earlier_id, False
        if not draft.incident_chosen:
            draft.same_incident = bool(
                earlier is not None and draft.rule_code
                and earlier["reason_category"] == draft.rule_code
            )
        lines = [
            f"**Type:** {draft.sanction_type or '—'}",
            f"**Reason:** {draft.reason or '—'}",
        ]
        if draft.notes:
            lines.append(f"**Notes:** {draft.notes}")
        advice = advice_for(draft.rule_code)
        if advice:
            lines.append(f"\n💡 Advised for this rule: {advice[0]}. {advice[1]}")
        if draft.action in ("warn", "mute"):
            lines.append(
                "\nVerbal warnings go on file and do not count."
                if draft.sanction_type == VERBAL_WARNING else
                f"\nCounts as one offense together with #{draft.same_as}."
                if draft.same_as is not None else
                f"\nThis would be: "
                f"{ladder_advice(standing.counting + 1, self._threshold)}"
            )
        await self._render(interaction, embed=discord.Embed(
            title=f"{draft.action.capitalize()} — {person.name}"[:256],
            description="\n".join(lines)[:4096],
            colour=discord.Colour.orange(),
        ), view=ComposeView(self, person, draft))

    def _consequence(self, person: Person, draft: ActionDraft) -> str:
        if self.desk.dry_run:
            return "📝 Dry-run is on, so nothing will happen or be recorded."
        if draft.action == "mute":
            if not self.desk.mutes_are_real:
                return (
                    "⚠️ In-game mutes are switched off on this bot. This "
                    "only goes on record; mute the member in the game "
                    "yourself."
                )
            if draft.sanction_type == "Mute":
                return "The member is muted in the game until you revoke it."
            return "The member is muted in the game and told why."
        if not person.is_active:
            return (
                "They already left the alliance. The ban keeps the bot from "
                "accepting them automatically until an admin revokes it."
            )
        text = "The member is told why and removed from the alliance."
        if draft.action == "ban":
            text += (
                " The bot won't accept them back automatically until an "
                "admin revokes the ban."
            )
        return text

    async def confirm(self, interaction, person: Person, draft: ActionDraft) -> None:
        async def yes(inter) -> None:
            await self.execute(inter, person, draft)

        async def no(inter) -> None:
            await self.compose(inter, person, draft)

        await self._render(interaction, embed=discord.Embed(
            title=f"{draft.sanction_type} {person.name}?"[:256],
            description=(
                f"**Reason:** {draft.reason}\n"
                + (f"**Notes:** {draft.notes}\n" if draft.notes else "")
                + (f"**Same incident as:** #{draft.same_as}\n"
                   if draft.same_as is not None else "")
                + f"\n{self._consequence(person, draft)}"
            )[:4096],
            colour=discord.Colour.red(),
        ), view=ConfirmView(
            self, person, f"Yes, {draft.action} {person.name}", yes, no,
        ))

    async def execute(self, interaction, person: Person, draft: ActionDraft) -> None:
        # The game answers slowly: acknowledge and take the buttons away.
        await interaction.response.edit_message(
            content="⏳ Working on it…", embed=None, view=None)
        action = {
            "warn": self.desk.warn, "mute": self.desk.mute,
        }.get(draft.action, self.desk.remove)
        admin = interaction.user
        extra = (
            {"same_incident_as": draft.same_as}
            if draft.action in ("warn", "mute") else {}
        )
        try:
            outcome: Outcome = await action(
                person, draft.sanction_type, draft.reason,
                rule_code=draft.rule_code, notes=draft.notes,
                admin_id=admin.id, admin_name=admin.display_name, **extra,
            )
        except Exception:  # noqa: BLE001 — never leave "Working on it…" up
            log.exception("dossier %s on %s failed", draft.action, person.name)
            outcome = Outcome(False, (
                "⚠️ Something went wrong. Check the Sanctions tab and the "
                "game before trying again."
            ))
        if outcome.sanction_id is not None:
            await self._announce(person, draft, outcome, admin)
        await self.show(interaction, person, notice=outcome.message)

    async def _announce(self, person, draft, outcome: Outcome, admin) -> None:
        """The same public trail as a sanction given any other way."""
        await self.bot.log_member_action(
            action="sanction_received",
            detail=f"#{outcome.sanction_id} {draft.sanction_type} — "
                   f"{draft.reason[:120]} (by {admin.display_name})",
            discord_user_id=person.discord_id, mc_user_id=person.mc_user_id,
            actor_name=person.name,
        )
        cog = self.bot.get_cog("SanctionsCog")
        if cog is None:
            return
        try:
            counts = (
                draft.action in ("warn", "mute")
                and draft.sanction_type != VERBAL_WARNING
            )
            standing = await self.desk.standing(person)
            await cog._announce(
                outcome.sanction_id, draft.sanction_type, person.name,
                draft.reason, admin.display_name,
                standing.counting if counts else 0,
                expires_at=outcome.expires_at, mute_note=outcome.mute_note,
            )
        except Exception:  # noqa: BLE001 — the action itself already happened
            log.exception("dossier: announcement failed")

    # -- managing sanctions (admins) -----------------------------------------

    async def pick_sanction(self, interaction, person: Person) -> None:
        rows = await self.desk.records(person, limit=25)
        if not rows:
            await self.show(
                interaction, person, tab="sanctions",
                notice="There are no sanctions to manage.",
            )
            return
        await self._render(
            interaction, content="Which sanction?",
            view=SanctionPickView(self, person, rows),
        )

    async def show_sanction(
        self, interaction, person: Person, sanction_id: int, *,
        notice: str | None = None,
    ) -> None:
        row = await self.desk.repo.get(sanction_id)
        if row is None:
            await self.show(interaction, person, tab="sanctions",
                            notice="That sanction no longer exists.")
            return
        await self._render(
            interaction, content=notice,
            embed=sanction_embed(row, await self.desk.repo.history(sanction_id)),
            view=SanctionView(self, person, row),
        )

    async def edit_sanction(
        self, interaction, person: Person, sanction_id: int, **changes,
    ) -> None:
        ok = await self.desk.repo.edit(
            sanction_id, actor=interaction.user.display_name, **changes)
        await self.show_sanction(
            interaction, person, sanction_id,
            notice="✅ Saved." if ok else "⚠️ Nothing was changed.",
        )

    async def confirm_revoke(self, interaction, person: Person, row) -> None:
        async def yes(inter) -> None:
            if await _sanction_admin_only(inter):
                await self.revoke(inter, person, row)

        async def no(inter) -> None:
            await self.show_sanction(inter, person, row["id"])

        removed = row["sanction_type"] in ("Kick", "Ban")
        await self._render(interaction, embed=discord.Embed(
            title=f"Revoke sanction #{row['id']}?",
            description=(
                f"{row['sanction_type']} — {row['reason']}"
                + ("\n\nThis does not bring the member back; it lets them "
                   "be accepted again." if removed else "")
            )[:4096],
            colour=discord.Colour.red(),
        ), view=ConfirmView(self, person, "Yes, revoke", yes, no))

    async def revoke(self, interaction, person: Person, row) -> None:
        await interaction.response.edit_message(
            content="⏳ Working on it…", embed=None, view=None)
        by = interaction.user.display_name
        try:
            ok, note = await self.bot.sanction_service.revoke(
                row["id"], revoked_by=by)
        except Exception:  # noqa: BLE001 — never leave "Working on it…" up
            log.exception("dossier: revoking #%s failed", row["id"])
            ok, note = False, "something went wrong, check the logs"
        if ok:
            await self.bot.notify_admin(
                f"↩️ Sanction #{row['id']} ({row['sanction_type']} for "
                f"**{row['mc_username']}**) revoked by {by}.{note}"
            )
            await self.bot.log_member_action(
                action="sanction_revoked",
                detail=f"#{row['id']} {row['sanction_type']} (by {by})",
                discord_user_id=row["discord_user_id"],
                mc_user_id=row["mc_user_id"], actor_name=row["mc_username"],
            )
        await self.show_sanction(
            interaction, person, row["id"],
            notice=f"↩️ Revoked.{note}" if ok else f"⚠️ Not revoked: {note}",
        )

    # -- the Discord link (admins) -------------------------------------------

    async def confirm_unlink(self, interaction, person: Person) -> None:
        async def yes(inter) -> None:
            if await _admin_only(inter):
                await self.unlink(inter, person)

        async def no(inter) -> None:
            await self.show(inter, person)

        await self._render(interaction, embed=discord.Embed(
            title=f"Unlink {person.name}?"[:256],
            description=(
                f"<@{person.discord_id}> is no longer linked to game id "
                f"`{person.mc_user_id}` and loses the verified role. "
                "Sanctions stay on record. They can verify again with "
                "`!verify`."
            ),
            colour=discord.Colour.red(),
        ), view=ConfirmView(self, person, "Yes, unlink", yes, no))

    async def unlink(self, interaction, person: Person) -> None:
        await interaction.response.edit_message(
            content="⏳ Working on it…", embed=None, view=None)
        by = interaction.user.display_name
        # The link may have changed while the question was open.
        current = await self.desk.refresh(person)
        if current.discord_id != person.discord_id:
            await self.show(interaction, current, notice=(
                "⚠️ The link changed in the meantime, nothing was unlinked."))
            return
        sync = self.bot.get_cog("MemberSyncCog")
        if sync is None:
            await self.show(interaction, current, notice=(
                "⚠️ Not unlinked: member verification is not running."))
            return
        removed, role_ok = await sync.remove_link(person.discord_id, by=by)
        notice = "⚠️ There was no link to remove."
        if removed:
            await self.bot.log_member_action(
                action="unlinked",
                detail=f"MC {person.mc_user_id} (by {by})",
                discord_user_id=person.discord_id,
                mc_user_id=person.mc_user_id, actor_name=person.name,
            )
            notice = f"✅ Unlinked from <@{person.discord_id}>."
        if not role_ok:
            notice += (
                "\n⚠️ The verified role could not be removed; take it off "
                "by hand.")
        await self.show(interaction, person, notice=notice)


async def setup(bot) -> None:
    await bot.add_cog(MemberDeskCog(bot))
