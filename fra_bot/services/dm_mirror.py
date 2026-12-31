"""In-game DM mirror: every MissionChief PM conversation ↔ one forum thread.

Both directions land in the forum:

* **incoming** — the inbox scan picks up conversations flagged "New";
* **outgoing** — a conversation the bot account started (tax warnings,
  requester DMs, or a manual PM from the game UI) shows up in the inbox
  list without a "New" badge; any conversation the mirror doesn't know yet
  is fetched and mirrored too, so those appear within one scan interval.

Replying happens in Discord: a staff message typed in a mirrored thread is
POSTed into the game conversation (see the DmMirrorCog listener, which
calls :meth:`DmMirrorService.reply_from_thread`).

Dedup: the game's conversation page carries an ISO timestamp per message
(``data-message-time``); the newest mirrored timestamp is persisted per
conversation and only strictly newer messages are posted on a rescan. A
reply sent via the forum thread is remembered in-memory as an "echo" so
the next scan does not mirror it back (it is already visible as the staff
member's own Discord message).

The scan itself is read-only on the game side (plus the implicit
mark-as-read of opening a conversation), so it runs in dry-run too;
replies are real actions and honour the global dry_run switch.
"""

from __future__ import annotations

import datetime as dt
import logging

import discord

from ..config import Config
from ..core.admin_alerts import ActionLine
from ..db.database import Database
from ..db.repos import DmMirrorRepo, DmSystemRepo, MemberPrefsRepo, MembersRepo
from ..mc import mailbox
from ..mc.pm_optout import confirmation_text, parse_pm_command
from ..mc.client import MissionChiefClient
from ..mc.errors import MissionChiefError

log = logging.getLogger(__name__)

# Discord message limit is 2000; keep headroom for the header line.
CHUNK_LIMIT = 1900


def _parse_ts(value: str | None) -> dt.datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


def _discord_ts(value: str | None) -> str:
    parsed = _parse_ts(value)
    if parsed is None:
        return str(value or "")
    return f"<t:{int(parsed.timestamp())}:f>"


def _norm_body(body: str) -> str:
    return " ".join(str(body or "").split()).casefold()


def split_chunks(text: str, limit: int = CHUNK_LIMIT) -> list[str]:
    """Discord-safe chunks, splitting at paragraph > line > space."""
    remaining = str(text or "").strip()
    if not remaining:
        return ["(empty message)"]
    chunks = []
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        window = remaining[:limit]
        split_at = max(window.rfind("\n\n"), window.rfind("\n"), window.rfind(" "))
        if split_at < max(1, limit // 2):
            split_at = limit
        chunk = remaining[:split_at].strip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[split_at:].strip()
    return chunks


def thread_title(username: str, subject: str, conversation_id: str) -> str:
    """``"{user} · {subject} · #{id}"`` within Discord's 100-char limit;
    the #id suffix is preserved when the subject is truncated."""
    suffix = f" · #{conversation_id}"
    head = f"{str(username or 'Unknown').strip()} · {str(subject or 'No subject').strip()}"
    head = " ".join(head.split())
    room = max(1, 100 - len(suffix))
    if len(head) > room:
        head = head[: room - 1].rstrip() + "…"
    return f"{head}{suffix}"


class DmMirrorService:
    def __init__(
        self, cfg: Config, mc: MissionChiefClient, db: Database, bot
    ) -> None:
        self._cfg = cfg
        self._mc = mc
        self._bot = bot
        self._repo = DmMirrorRepo(db)
        self._system = DmSystemRepo(db)
        self._members = MembersRepo(db)
        self._prefs = MemberPrefsRepo(db)
        # Bodies we just POSTed into the game from a forum thread: the next
        # scan skips mirroring them back (they are already in the thread as
        # the staff member's message). Memory-only — after a restart such a
        # reply may be mirrored once, which is harmless.
        self._echoes: dict[str, list[str]] = {}

    # ------------------------------------------------------------------
    # Channel plumbing
    # ------------------------------------------------------------------

    def forum(self) -> discord.ForumChannel | None:
        channel_id = self._cfg.discord.channels.dm_mirror
        if not channel_id:
            return None
        channel = self._bot.get_channel(channel_id)
        if channel is None or not hasattr(channel, "create_thread"):
            return None
        return channel

    def system_channel(self):
        """The system-message channel (0 = feature off; an unreachable
        configured channel also returns None — the pass then records
        nothing, so those messages retry next scan)."""
        channel_id = int(
            getattr(self._cfg.discord.channels, "system_messages", 0) or 0
        )
        if not channel_id:
            return None
        channel = self._bot.get_channel(channel_id)
        if channel is None or not hasattr(channel, "send"):
            return None
        return channel

    async def _get_thread(self, thread_id: int):
        thread = self._bot.get_channel(thread_id)
        if thread is not None:
            return thread
        try:
            return await self._bot.fetch_channel(thread_id)
        except discord.NotFound:
            return None
        except discord.HTTPException as exc:
            log.warning("Could not fetch DM-mirror thread %s: %s", thread_id, exc)
            return None

    # ------------------------------------------------------------------
    # Scan (game → Discord)
    # ------------------------------------------------------------------

    async def scan(self) -> dict:
        """One mirror pass over the inbox. Fetches a conversation page when
        the conversation is unknown (catches ones WE started), flagged
        "New", or known-but-threadless; mirrors only messages newer than
        the stored marker. System messages take their own path: an embed
        into the system-message channel, deduped by system id."""
        forum = self.forum()
        configured_system = int(
            getattr(self._cfg.discord.channels, "system_messages", 0) or 0
        )
        if forum is None and not configured_system:
            return self._summary(
                error="DM-mirror forum is not configured — set it with "
                      "`!fra set dm_mirror <forum channel id>`."
            )
        all_rows = await mailbox.fetch_inbox(self._mc)
        system_rows = [r for r in all_rows if r.is_system]
        rows = [r for r in all_rows if not r.is_system]
        system_counts: dict = {}
        system_warning = None
        if configured_system:
            system_channel = self.system_channel()
            if system_channel is None:
                # A configured-but-unresolvable channel used to fail in
                # total silence — exactly the wrong behaviour for a
                # feature whose whole point is visibility.
                system_warning = ActionLine(
                    f"⚠️ system-message channel {configured_system} is "
                    "configured but not reachable (wrong id, or the bot "
                    "lacks access) — nothing was posted",
                    key="system-message-channel",
                )
                system_posted, system_failed = 0, len(system_rows)
            else:
                system_posted, system_failed = await self._system_pass(
                    system_channel, system_rows
                )
            system_counts = {
                "system_configured": True,
                "system_seen": len(system_rows),
                "system_posted": system_posted,
                "system_failed": system_failed,
            }
        if forum is None:
            summary = self._summary(
                error="DM-mirror forum is not configured — set it with "
                      "`!fra set dm_mirror <forum channel id>`."
            )
            summary.update(system_counts)
            summary["system_warning"] = system_warning
            if system_warning:
                summary["lines"].append(system_warning)
            return summary
        threads_created = mirrored = skipped = failed = 0
        for row in rows:
            known = await self._repo.get(row.conversation_id)
            needs_fetch = (
                known is None
                or row.is_new
                or known["thread_id"] is None
            )
            if not needs_fetch:
                skipped += 1
                continue
            try:
                new_thread, posted = await self._mirror_conversation(forum, row, known)
            except discord.HTTPException as exc:
                failed += 1
                log.error(
                    "Mirroring conversation %s failed: %s", row.conversation_id, exc
                )
                continue
            threads_created += 1 if new_thread else 0
            mirrored += posted
        return self._summary(
            conversations=len(rows), threads_created=threads_created,
            mirrored=mirrored, skipped=skipped, failed=failed,
            system_warning=system_warning, **system_counts,
        )

    # ------------------------------------------------------------------
    # System messages (game → the system-message channel)
    # ------------------------------------------------------------------

    async def _system_pass(self, channel, rows) -> tuple[int, int]:
        """Post unseen system messages as embeds. No quiet bootstrap:
        whatever the first scan finds in the inbox is posted once (the
        admin explicitly wants the backlog), then the table dedupes.
        A failed fetch/post is not recorded, so it retries next scan."""
        if channel is None or not rows:
            return 0, 0
        posted = failed = 0
        for row in rows:
            try:
                if await self._system.seen(row.conversation_id):
                    continue
                body = await mailbox.fetch_system_message(
                    self._mc, row.conversation_id
                )
                if not body:
                    body = (
                        "*(body could not be parsed — open the message in "
                        "the game inbox)*"
                    )
                content, allowed = self._system_mention()
                await channel.send(
                    content=content,
                    embed=self._system_embed(row, body),
                    allowed_mentions=allowed,
                )
                await self._system.record(
                    row.conversation_id, subject=row.subject
                )
                posted += 1
                log.info(
                    "system message #%s (%s) posted to channel %s",
                    row.conversation_id, row.subject, channel.id,
                )
            except (MissionChiefError, discord.HTTPException, ValueError) as exc:
                failed += 1
                log.warning(
                    "system message %s could not be posted: %s",
                    row.conversation_id, exc,
                )
        return posted, failed

    async def repost_system(self, system_id: str) -> tuple[bool, str]:
        """Re-post one already-recorded system message (`!fra dmmirror
        repost <id>`) — e.g. after a body-parser fix rendered the first
        post with a placeholder. Unknown ids are not fetched: an UNSEEN
        message posts automatically on the next scan anyway."""
        system_id = str(system_id).strip()
        channel = self.system_channel()
        if channel is None:
            return False, (
                "the system-message channel is not configured or not "
                "reachable"
            )
        known = await self._system.get(system_id)
        if known is None:
            return False, (
                "not posted before — unseen messages post automatically, "
                "run `!fra dmmirror scan`"
            )
        row = mailbox.InboxRow(
            conversation_id=system_id, sender="",
            subject=known["subject"] or "No subject", is_system=True,
        )
        try:
            body = await mailbox.fetch_system_message(self._mc, system_id)
        except (MissionChiefError, ValueError) as exc:
            return False, f"could not fetch the message ({exc})"
        if not body:
            body = (
                "*(body could not be parsed — open the message in "
                "the game inbox)*"
            )
        content, allowed = self._system_mention()
        try:
            await channel.send(
                content=content, embed=self._system_embed(row, body),
                allowed_mentions=allowed,
            )
        except discord.HTTPException as exc:
            return False, f"Discord post failed ({exc})"
        await self._system.record(system_id, subject=known["subject"])
        return True, "re-posted"

    def _system_mention(self):
        """(content above the embed, allowed mentions): the configured
        role as a real ping, or nothing at all (role id 0 — the current
        default; enable later with `!fra set system_message_role_id`)."""
        role_id = int(
            getattr(self._cfg.discord, "system_message_role_id", 0) or 0
        )
        if not role_id:
            return None, discord.AllowedMentions.none()
        return (
            f"<@&{role_id}>",
            discord.AllowedMentions(roles=[discord.Object(id=role_id)]),
        )

    def _system_embed(self, row, body: str) -> discord.Embed:
        embed = discord.Embed(
            title=f"📢 System message — {row.subject or 'No subject'}"[:256],
            colour=discord.Colour.teal(),
            description=body[:4096],
            timestamp=dt.datetime.now(dt.timezone.utc),
        )
        footer = f"System message #{row.conversation_id}"
        if row.raw_date:
            footer += f" · {row.raw_date}"
        embed.set_footer(text=footer[:2048])
        return embed

    async def _mirror_conversation(self, forum, row, known) -> tuple[bool, int]:
        """Returns (created_new_thread, messages_posted)."""
        messages = await mailbox.fetch_conversation(self._mc, row.conversation_id)
        # Page order is newest-first; mirror chronologically.
        messages = list(reversed(messages))

        last_seen = _parse_ts(known["last_activity"]) if known is not None else None
        fresh: list[mailbox.ConversationMessage] = []
        for message in messages:
            ts = _parse_ts(message.timestamp)
            if last_seen is not None and (ts is None or ts <= last_seen):
                continue
            fresh.append(message)
        if known is not None and not fresh:
            # Nothing new (e.g. the "New" badge was our own mark-as-read
            # race); just refresh the marker bookkeeping.
            await self._record(row, known["thread_id"], messages)
            return False, 0

        # Only messages newer than the stored marker may carry a command —
        # a rebuilt thread replays the whole history below, and an old
        # "PM OFF" must not be re-applied (and re-confirmed) by that.
        new_messages = list(fresh)

        thread = None
        created = False
        if known is not None and known["thread_id"] is not None:
            thread = await self._get_thread(int(known["thread_id"]))
        if thread is None:
            thread = await self._create_thread(forum, row, messages)
            created = True
            # The starter already carries the conversation header; all
            # messages (both directions) follow below.
            fresh = messages

        posted = 0
        echoes = self._echoes.get(row.conversation_id, [])
        for message in fresh:
            body_norm = _norm_body(message.body)
            if body_norm in echoes:
                echoes.remove(body_norm)
                continue
            await self._post_message(thread, row, message)
            posted += 1
        if not echoes:
            self._echoes.pop(row.conversation_id, None)

        await self._record(row, thread.id, messages)
        await self._apply_pm_command(thread, row, new_messages)
        return created, posted

    async def _apply_pm_command(self, thread, row, messages) -> None:
        """A member's "PM OFF" / "PM ON" reply sets their in-game PM
        preference (for members without Discord). The last command in the
        batch wins; the member gets a confirmation in the same
        conversation and staff see a note in the thread. Never raises —
        a preference hiccup must not stall the mirror."""
        enabled = None
        for message in messages:
            if _norm_body(message.author) != _norm_body(row.sender):
                continue  # our own (outgoing) messages are never commands
            command = parse_pm_command(message.body)
            if command is not None:
                enabled = command
        if enabled is None:
            return
        try:
            mc_user_id = await self._mc_id_for(row.sender)
            if mc_user_id is None:
                log.info("PM command from %s ignored: not on the roster",
                         row.sender)
                return
            await self._prefs.set_ingame_pms(mc_user_id, enabled)
            state = "ON" if enabled else "OFF"
            log.info("in-game PMs %s for %s (PM command)", state, row.sender)
            ok, detail = await self.reply_to_conversation(
                row.conversation_id, confirmation_text(enabled)
            )
            note = f"⚙️ In-game PMs turned **{state}** by the member's PM command"
            if not ok:
                note += f" (confirmation not sent: {detail})"
            await thread.send(
                content=note, allowed_mentions=discord.AllowedMentions.none()
            )
            log_action = getattr(self._bot, "log_member_action", None)
            if log_action is not None:
                await log_action(
                    action="profile_updated",
                    detail=f"in-game PMs {state.lower()} (in-game PM command)",
                    mc_user_id=mc_user_id, actor_name=row.sender,
                )
        except Exception:  # noqa: BLE001 — see docstring
            log.exception("PM command from %s failed", row.sender)

    async def _mc_id_for(self, username: str) -> int | None:
        wanted = " ".join(str(username or "").split()).casefold()
        for mc_user_id, member in (await self._members.active_members()).items():
            if " ".join(str(member["name"]).split()).casefold() == wanted:
                return int(mc_user_id)
        return None

    async def _create_thread(self, forum, row, messages):
        embed = discord.Embed(
            title="📬 MissionChief conversation",
            colour=discord.Colour.blurple(),
            description=(
                f"**Member:** {discord.utils.escape_markdown(row.sender or '?')}\n"
                f"**Subject:** {discord.utils.escape_markdown(row.subject or '—')}\n"
                f"**Conversation:** #{row.conversation_id}\n\n"
                "Reply here to answer in the game."
            ),
        )
        result = await forum.create_thread(
            name=thread_title(row.sender, row.subject, row.conversation_id),
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
            reason="DM mirror",
        )
        return getattr(result, "thread", result)

    async def _post_message(self, thread, row, message) -> None:
        incoming = _norm_body(message.author) == _norm_body(row.sender)
        arrow = "📥" if incoming else "📤"
        header = f"{arrow} **{discord.utils.escape_markdown(message.author)}**"
        stamp = _discord_ts(message.timestamp)
        if stamp:
            header += f" · {stamp}"
        chunks = split_chunks(message.body)
        await thread.send(
            content=f"{header}\n{chunks[0]}",
            allowed_mentions=discord.AllowedMentions.none(),
        )
        for chunk in chunks[1:]:
            await thread.send(
                content=chunk, allowed_mentions=discord.AllowedMentions.none()
            )

    async def _record(self, row, thread_id, messages) -> None:
        newest = None
        for message in messages:
            ts = _parse_ts(message.timestamp)
            if ts is not None and (newest is None or ts > newest):
                newest = ts
        await self._repo.record(
            row.conversation_id,
            username=row.sender,
            subject=row.subject,
            thread_id=int(thread_id) if thread_id is not None else None,
            last_activity=newest.isoformat() if newest else None,
            mirrored_count=len(messages),
        )

    # ------------------------------------------------------------------
    # New conversation (Discord → game), the old bot's "Send Message"
    # ------------------------------------------------------------------

    async def resolve_member(self, query: str) -> tuple[str | None, str]:
        """(exact in-game name, detail) — case/whitespace-insensitive match
        against the synced roster; only alliance members can be messaged."""
        wanted = " ".join(str(query or "").split()).casefold()
        if not wanted:
            return None, "give me a username"
        roster = await self._members.active_members()
        matches = [
            str(m["name"]) for m in roster.values()
            if " ".join(str(m["name"]).split()).casefold() == wanted
        ]
        if len(matches) == 1:
            return matches[0], "ok"
        if matches:
            return None, f"`{query}` matches several members — be exact"
        import difflib

        names = [str(m["name"]) for m in roster.values()]
        suggestions = difflib.get_close_matches(str(query), names, n=3, cutoff=0.6)
        hint = (
            " Did you mean: " + ", ".join(f"`{n}`" for n in suggestions) + "?"
            if suggestions else ""
        )
        return None, f"`{query}` is not an alliance member.{hint}"

    async def send_new(self, recipient: str, subject: str, body: str) -> dict:
        """Start a new in-game conversation from Discord and mirror it
        into the forum right away. Returns {ok, detail, thread}."""
        name, detail = await self.resolve_member(recipient)
        if name is None:
            return {"ok": False, "detail": detail, "thread": None}
        if self._cfg.automation.dry_run:
            return {
                "ok": False,
                "detail": (
                    f"dry-run is on — PM to **{name}** NOT sent "
                    "(`!fra set dry_run off` to go live)"
                ),
                "thread": None,
            }
        from ..mc.messages import send_new_message

        ok, detail, conversation_id = await send_new_message(
            self._mc, name, subject, body
        )
        if not ok:
            return {"ok": False, "detail": detail, "thread": None}
        thread = None
        if conversation_id:
            thread = await self.mirror_now(conversation_id, name, subject)
        return {"ok": True, "detail": "sent", "thread": thread}

    async def mirror_now(
        self, conversation_id: str, username: str, subject: str
    ):
        """Mirror one conversation into the forum immediately — called at
        SEND time for every outgoing PM (the reference bot linked each
        sent message to its thread on the spot). Essential for outgoing:
        a conversation nobody replied to lives in the game's SENT box and
        may never show on the inbox page the scheduled scan reads."""
        forum = self.forum()
        if forum is None:
            return None
        row = mailbox.InboxRow(
            conversation_id=str(conversation_id),
            sender=username,
            subject=subject,
            is_new=False,
        )
        try:
            known = await self._repo.get(str(conversation_id))
            await self._mirror_conversation(forum, row, known)
            linked = await self._repo.get(str(conversation_id))
            if linked and linked["thread_id"]:
                return await self._get_thread(int(linked["thread_id"]))
        except Exception as exc:  # noqa: BLE001 — mirroring must never
            # break the send that triggered it.
            log.warning(
                "Could not mirror fresh conversation %s: %s", conversation_id, exc
            )
        return None

    # ------------------------------------------------------------------
    # Reply (Discord → game)
    # ------------------------------------------------------------------

    async def reply_from_thread(self, thread_id: int, body: str) -> tuple[bool, str]:
        """Send a staff reply typed in a mirrored thread into the game."""
        row = await self._repo.by_thread(thread_id)
        if row is None:
            return False, "this thread is not linked to a game conversation"
        return await self.reply_to_conversation(row["conversation_id"], body)

    async def reply_to_conversation(
        self, conversation_id: str, body: str
    ) -> tuple[bool, str]:
        """Reply inside a game conversation by id (thread route and the
        panel's Reply button both land here)."""
        if self._cfg.automation.dry_run:
            return False, (
                "dry-run is on — reply NOT sent to the game "
                "(`!fra set dry_run off` to go live)"
            )
        ok, detail = await mailbox.send_reply(self._mc, str(conversation_id), body)
        if ok:
            self._echoes.setdefault(str(conversation_id), []).append(
                _norm_body(body)
            )
        return ok, detail

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------

    async def status_lines(self) -> list[str]:
        auto = self._cfg.automation.dm_mirror
        channels = self._cfg.discord.channels
        forum = self.forum()
        return [
            "forum: "
            + (
                f"<#{channels.dm_mirror}>"
                + ("" if forum else " (⚠️ not reachable / not a forum)")
                if channels.dm_mirror else "not set (`!fra set dm_mirror <id>`)"
            ),
            f"conversations tracked: {await self._repo.count()}",
            "system messages: "
            + (
                f"<#{getattr(channels, 'system_messages', 0)}>"
                + ("" if self.system_channel() else " (⚠️ not reachable)")
                + f" · {await self._system.count()} posted so far"
                if int(getattr(channels, "system_messages", 0) or 0)
                else "off (`!fra set system_messages <channel id>`)"
            ),
            f"inbox scan: {'every ' + str(auto.interval) + ' min' if auto.enabled else 'OFF'}",
            "replies from threads: "
            + ("dry-run (NOT sent)" if self._cfg.automation.dry_run else "live"),
        ]

    @staticmethod
    def _summary(
        *, error: str | None = None, system_warning: str | None = None,
        **counts,
    ) -> dict:
        if error:
            return {"error": error, "lines": [error], "changed": False}
        line = (
            f"{counts.get('conversations', 0)} conversation(s) in the inbox — "
            f"{counts.get('threads_created', 0)} new thread(s), "
            f"{counts.get('mirrored', 0)} message(s) mirrored, "
            f"{counts.get('skipped', 0)} unchanged, {counts.get('failed', 0)} failed"
        )
        if counts.get("system_configured"):
            # Always spelled out when the feature is on — "0 seen" (no
            # system messages in the inbox) must be distinguishable from
            # a broken channel or a parser miss.
            line += (
                f"; system messages: {counts.get('system_seen', 0)} in the "
                f"inbox, {counts.get('system_posted', 0)} posted"
                + (
                    f", {counts.get('system_failed', 0)} failed"
                    if counts.get("system_failed") else ""
                )
            )
        lines = [line]
        if system_warning:
            lines.append(system_warning)
        changed = bool(
            counts.get("threads_created") or counts.get("mirrored")
            or counts.get("failed") or counts.get("system_posted")
            or counts.get("system_failed") or system_warning
        )
        return {
            **counts, "system_warning": system_warning, "error": None,
            "lines": lines, "changed": changed,
        }
