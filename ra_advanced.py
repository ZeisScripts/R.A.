from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import os
import re
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import discord
from discord.ext import commands, tasks

OWNER_ID = int(os.getenv("OWNER_ID", "0") or "0")
LOG_CHANNEL_ID = int(os.getenv("LOG_CHANNEL_ID", "0") or "0")
STAFF_ROLE_ID = int(os.getenv("RA_STAFF_ROLE_ID", "0") or "0")
TICKET_CATEGORY_ID = int(os.getenv("RA_TICKET_CATEGORY_ID", "0") or "0")
STORE_PATH = Path(os.getenv("RA_ADVANCED_DATA_FILE", "ra_advanced.json"))
PURPLE = discord.Color.from_rgb(139, 92, 246)
LAVENDER = discord.Color.from_rgb(196, 181, 253)
AMBER = discord.Color.from_rgb(251, 191, 36)
GREEN = discord.Color.from_rgb(74, 222, 128)
log = logging.getLogger("ra-advanced")

DANGEROUS_PERMISSIONS = (
    "administrator", "manage_guild", "manage_roles", "manage_channels",
    "manage_webhooks", "ban_members", "kick_members", "mention_everyone",
)
DANGEROUS_EXTENSIONS = {
    ".exe", ".scr", ".bat", ".cmd", ".ps1", ".vbs", ".js", ".jse",
    ".msi", ".msp", ".com", ".hta", ".dll", ".jar", ".lnk", ".reg",
}
POLL_EMOJIS = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣"]
NUKE_ACTIONS = {
    "channel_delete", "role_delete", "member_ban_add", "member_kick",
    "webhook_delete", "webhook_create", "webhook_update", "role_update",
    "channel_update", "overwrite_create", "overwrite_update", "overwrite_delete",
    "bot_add", "guild_update",
}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_duration(value: str) -> timedelta | None:
    value = value.strip().lower()
    matches = list(re.finditer(r"(\d+)([smhdw])", value))
    if not matches or "".join(m.group(0) for m in matches) != value:
        return None
    seconds = 0
    scale = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
    for match in matches:
        seconds += int(match.group(1)) * scale[match.group(2)]
    return timedelta(seconds=seconds) if seconds > 0 else None


def make_embed(title: str, description: str = "", color: discord.Color = PURPLE) -> discord.Embed:
    embed = discord.Embed(title=f"✦ {title} ✦", description=description[:4000], color=color)
    embed.set_footer(text="R.A. • security and server control")
    return embed


class AdvancedStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = asyncio.Lock()
        self.data: dict[str, Any] = {
            "events": [], "exemptions": {}, "auto_lockdown": {}, "trusted_bots": {},
            "known_webhooks": {}, "staff_notes": {}, "staff_submissions": [],
            "tickets": {}, "autoreplies": {}, "scheduled_messages": [], "polls": [],
            "decoy_invites": {}, "staff_duty": {}, "case_reviews": {},
        }
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(saved, dict):
                raise ValueError("The advanced state root must be a JSON object.")
            for key, default in self.data.items():
                value = saved.get(key, default)
                self.data[key] = value if isinstance(value, type(default)) else default
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
            log.exception("Could not load advanced state file %s", self.path)
            raise RuntimeError("R.A. advanced state could not be loaded; fix the JSON file before starting.") from exc

    async def save(self) -> None:
        async with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_suffix(self.path.suffix + ".tmp")
            temp.write_text(json.dumps(self.data, indent=2, ensure_ascii=False), encoding="utf-8")
            temp.replace(self.path)


class StaffSubmissionModal(discord.ui.Modal):
    def __init__(self, cog: "RAAdvanced", submission_type: str) -> None:
        super().__init__(title="Staff application" if submission_type == "application" else "Private staff report")
        self.cog = cog
        self.submission_type = submission_type
        self.subject = discord.ui.TextInput(label="Subject", placeholder="A short summary", max_length=100, required=True)
        self.details = discord.ui.TextInput(
            label="Details", placeholder="Please include the relevant context.",
            style=discord.TextStyle.paragraph, max_length=1800, required=True,
        )
        self.add_item(self.subject)
        self.add_item(self.details)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message("Please use this in the server.", ephemeral=True)
            return
        record = {
            "type": self.submission_type, "guild_id": guild.id,
            "user_id": interaction.user.id, "subject": str(self.subject.value),
            "details": str(self.details.value), "created_at": utcnow().isoformat(),
        }
        self.cog.store.data["staff_submissions"].append(record)
        self.cog.store.data["staff_submissions"] = self.cog.store.data["staff_submissions"][-200:]
        await self.cog.store.save()
        await self.cog.log_event(
            guild, "Staff submission received",
            f"Type: {self.submission_type}\nFrom: {interaction.user} ({interaction.user.id})\n"
            f"Subject: {record['subject']}\nDetails: {record['details']}", AMBER,
        )
        await interaction.response.send_message("Your submission was sent privately to the server team.", ephemeral=True)


class StaffSubmissionView(discord.ui.View):
    def __init__(self, cog: "RAAdvanced", submission_type: str) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.submission_type = submission_type
        label = "Apply to join staff" if submission_type == "application" else "Submit a private report"
        button = discord.ui.Button(label=label, style=discord.ButtonStyle.primary, custom_id=f"ra:{submission_type}:open")
        button.callback = self.open_modal  # type: ignore[assignment]
        self.add_item(button)

    async def open_modal(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(StaffSubmissionModal(self.cog, self.submission_type))


class TicketPanelView(discord.ui.View):
    def __init__(self, cog: "RAAdvanced") -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Create a private ticket", style=discord.ButtonStyle.success, emoji="🎫", custom_id="ra:ticket:create")
    async def create_ticket(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("Tickets can only be opened in a server.", ephemeral=True)
            return
        key = f"{guild.id}:{interaction.user.id}"
        existing_id = self.cog.store.data["tickets"].get(key)
        existing = guild.get_channel(int(existing_id)) if existing_id else None
        if existing is not None:
            await interaction.response.send_message(f"You already have an open ticket: {existing.mention}", ephemeral=True)
            return
        me = guild.me
        if me is None or not me.guild_permissions.manage_channels:
            await interaction.response.send_message("R.A. needs Manage Channels to create private tickets.", ephemeral=True)
            return
        overwrites: dict[Any, discord.PermissionOverwrite] = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True,
                                                          attach_files=True, embed_links=True),
            me: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True,
                                            manage_channels=True),
        }
        staff_role = guild.get_role(STAFF_ROLE_ID) if STAFF_ROLE_ID else None
        if staff_role:
            overwrites[staff_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
        category = guild.get_channel(TICKET_CATEGORY_ID) if TICKET_CATEGORY_ID else None
        if not isinstance(category, discord.CategoryChannel):
            category = None
        safe_name = re.sub(r"[^a-z0-9-]", "-", interaction.user.name.lower())[:30].strip("-") or "member"
        try:
            channel = await guild.create_text_channel(
                name=f"ticket-{safe_name}", category=category, overwrites=overwrites,
                topic=f"R.A. support ticket | opener={interaction.user.id}",
                reason=f"Support ticket opened by {interaction.user} ({interaction.user.id})",
            )
        except discord.Forbidden:
            await interaction.response.send_message("I could not create the ticket. Check my channel permissions and role order.", ephemeral=True)
            return
        except discord.HTTPException:
            await interaction.response.send_message("Discord could not create that ticket. Please try again.", ephemeral=True)
            return
        self.cog.store.data["tickets"][key] = channel.id
        await self.cog.store.save()
        await channel.send(
            f"Welcome {interaction.user.mention}! Please describe what you need help with.\n"
            "A staff member will reply here. Do not share passwords or private authentication codes.",
            view=TicketCloseView(self.cog),
        )
        await interaction.response.send_message(f"Your private ticket is ready: {channel.mention}", ephemeral=True)


class TicketCloseView(discord.ui.View):
    def __init__(self, cog: "RAAdvanced") -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Close ticket", style=discord.ButtonStyle.danger, emoji="🔒", custom_id="ra:ticket:close")
    async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not isinstance(interaction.channel, discord.TextChannel) or interaction.guild is None:
            await interaction.response.send_message("This is not a ticket channel.", ephemeral=True)
            return
        opener_id = None
        for key, channel_id in self.cog.store.data["tickets"].items():
            if int(channel_id) == interaction.channel.id:
                opener_id = int(key.split(":", 1)[1])
                break
        member = interaction.guild.get_member(interaction.user.id)
        allowed = interaction.user.id == opener_id or interaction.user.id == OWNER_ID
        if member and STAFF_ROLE_ID and any(role.id == STAFF_ROLE_ID for role in member.roles):
            allowed = True
        if not allowed or opener_id is None:
            await interaction.response.send_message("Only the ticket opener or configured staff can close this ticket.", ephemeral=True)
            return
        await interaction.response.send_message("Ticket closed. This channel will be deleted in 5 seconds.", ephemeral=True)
        for key, channel_id in list(self.cog.store.data["tickets"].items()):
            if int(channel_id) == interaction.channel.id:
                self.cog.store.data["tickets"].pop(key, None)
        await self.cog.store.save()
        await asyncio.sleep(5)
        try:
            await interaction.channel.delete(reason=f"Ticket closed by {interaction.user} ({interaction.user.id})")
        except discord.HTTPException:
            log.exception("Could not delete closed ticket channel %s", interaction.channel.id)


class StaffDutyView(discord.ui.View):
    def __init__(self, cog: "RAAdvanced") -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Toggle on-duty status", style=discord.ButtonStyle.primary, emoji="🟢", custom_id="ra:staff:duty:toggle")
    async def toggle_duty(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            await interaction.response.send_message("Use this in the server.", ephemeral=True)
            return
        staff_role = guild.get_role(STAFF_ROLE_ID) if STAFF_ROLE_ID else None
        authorized = member.id == OWNER_ID or member.guild_permissions.manage_guild
        if staff_role and staff_role in member.roles:
            authorized = True
        if not authorized:
            await interaction.response.send_message("This panel is only for configured staff members.", ephemeral=True)
            return
        key = f"{guild.id}:{member.id}"
        duty = self.cog.store.data["staff_duty"]
        if key in duty:
            duty.pop(key, None)
            status = "off duty"
        else:
            duty[key] = utcnow().isoformat()
            status = "on duty"
        await self.cog.store.save()
        await interaction.response.send_message(f"You are now **{status}**.", ephemeral=True)


class ControlPanelView(discord.ui.View):
    def __init__(self, cog: "RAAdvanced") -> None:
        super().__init__(timeout=180)
        self.cog = cog

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != OWNER_ID:
            await interaction.response.send_message("This control panel is owner-only.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Overview", style=discord.ButtonStyle.primary, emoji="🛡️")
    async def overview(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(embed=self.cog.dashboard_embed(interaction.guild), view=self)

    @discord.ui.button(label="Permission audit", style=discord.ButtonStyle.secondary, emoji="🔎")
    async def audit(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        description = self.cog.permission_audit_text(interaction.guild)
        await interaction.response.edit_message(embed=make_embed("Read-only Permission Audit", description, AMBER), view=self)

    @discord.ui.button(label="Event archive", style=discord.ButtonStyle.secondary, emoji="📜")
    async def events(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        events = self.cog.guild_events(interaction.guild.id if interaction.guild else 0, 8)
        body = "\n".join(f"• {e['kind']}: {e['description'][:130]}" for e in reversed(events))
        await interaction.response.edit_message(embed=make_embed("Security Event Archive", body or "No advanced events recorded yet.", LAVENDER), view=self)

    @discord.ui.button(label="Honeypots", style=discord.ButtonStyle.secondary, emoji="🍯")
    async def honeypots(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        feature_cog = self.cog.bot.get_cog("RAFeatures")
        events = []
        if feature_cog is not None:
            events = [e for e in feature_cog.store.data.get("security_events", [])
                      if e.get("guild_id") == (interaction.guild.id if interaction.guild else 0)
                      and e.get("kind") == "honeypot"]
        await interaction.response.edit_message(
            embed=make_embed("Honeypot Analytics", f"Recorded triggers: **{len(events)}**\n"
                "Manage channels with !honeypot, !honeypot_edit delete|softkick|softban, and !unhoneypot."),
            view=self,
        )


class RAAdvanced(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.store = AdvancedStore(STORE_PATH)
        self.nuke_windows: dict[tuple[int, int], deque[float]] = defaultdict(deque)
        self.voice_windows: dict[int, deque[float]] = defaultdict(deque)
        self.voice_alert_at: dict[int, float] = {}
        self.invite_uses: dict[int, dict[str, int]] = {}

    async def cog_load(self) -> None:
        self.bot.add_view(TicketPanelView(self))
        self.bot.add_view(TicketCloseView(self))
        self.bot.add_view(StaffSubmissionView(self, "report"))
        self.bot.add_view(StaffSubmissionView(self, "application"))
        self.bot.add_view(StaffDutyView(self))
        self.maintenance.start()

    def cog_unload(self) -> None:
        self.maintenance.cancel()

    async def log_event(self, guild: discord.Guild, title: str, description: str,
                        color: discord.Color = PURPLE, *, actor_id: int | None = None) -> None:
        record = {"guild_id": guild.id, "kind": title[:80], "description": description[:1200],
                  "actor_id": actor_id, "created_at": utcnow().isoformat()}
        events = self.store.data["events"]
        events.append(record)
        self.store.data["events"] = events[-500:]
        await self.store.save()
        if not LOG_CHANNEL_ID:
            log.warning("LOG_CHANNEL_ID is not set; R.A. event: %s — %s", title, description[:300])
            return
        channel = self.bot.get_channel(LOG_CHANNEL_ID)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(LOG_CHANNEL_ID)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                log.warning("Cannot access configured log channel %s", LOG_CHANNEL_ID)
                return
        if not hasattr(channel, "send"):
            return
        embed = make_embed(title, description, color)
        embed.add_field(name="Server", value=f"{guild.name} ({guild.id})", inline=False)
        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            log.exception("Could not send an R.A. alert to the log channel")

    def guild_events(self, guild_id: int, count: int = 10) -> list[dict[str, Any]]:
        return [e for e in self.store.data["events"] if int(e.get("guild_id", 0)) == guild_id][-count:]

    def dashboard_embed(self, guild: discord.Guild | None) -> discord.Embed:
        if guild is None:
            return make_embed("R.A. Control Panel", "Use this panel inside a server.")
        gid = str(guild.id)
        events = self.guild_events(guild.id, 5)
        exemptions = self.store.data["exemptions"].get(gid, [])
        trusted = self.store.data["trusted_bots"].get(gid, [])
        auto_lock = bool(self.store.data["auto_lockdown"].get(gid, False))
        on_duty = [key for key in self.store.data["staff_duty"] if key.startswith(gid + ":")]
        recent = "\n".join(f"• {e['kind']}: {e['description'][:90]}" for e in reversed(events)) or "No advanced alerts yet."
        embed = make_embed("R.A. Control Panel", "**Security:** Anti-Nuke • Webhook Guard • Role/Channel Tamper Monitor • Bot Watch\n"
            "**Protection:** Mention/Attachment Signals • Voice Raid Signals • Invite Audit\n"
            "**Management:** Tickets • Staff Reports • Staff Applications • Staff Notes\n"
            "**Utilities:** Polls • Scheduled Messages • Auto-Replies • Server Snapshot • Evidence Export", LAVENDER)
        embed.add_field(name="Server status", value=f"Auto-lockdown: **{'ON' if auto_lock else 'OFF'}**\n"
            f"Nuke exemptions: **{len(exemptions)}** • Trusted bots: **{len(trusted)}**\n"
            f"Open tickets tracked: **{sum(1 for k in self.store.data['tickets'] if k.startswith(gid + ':'))}**\n"
            f"Staff on duty: **{len(on_duty)}**", inline=False)
        embed.add_field(name="Recent advanced alerts", value=recent, inline=False)
        embed.add_field(name="Quick commands", value="!ra_audit • !ra_nuke_exempt add/remove @user • !ra_nuke_autolockdown on/off\n"
            "!ra_webhooks • !ra_invites • !ra_bots • !ra_export • !server_snapshot", inline=False)
        return embed

    def permission_audit_text(self, guild: discord.Guild | None) -> str:
        if guild is None:
            return "Use this inside a server."
        findings: list[str] = []
        for role in guild.roles:
            if role.is_default():
                continue
            enabled = [name for name in DANGEROUS_PERMISSIONS if getattr(role.permissions, name, False)]
            if enabled:
                findings.append(f"ROLE {role.name} ({role.id}): {', '.join(enabled)}")
        everyone = guild.default_role
        for channel in guild.channels:
            overwrite = channel.overwrites_for(everyone)
            risky = [name for name in ("send_messages", "manage_channels", "manage_roles", "mention_everyone")
                     if getattr(overwrite, name, None) is True]
            if risky:
                findings.append(f"PUBLIC OVERWRITE {channel.name} ({channel.id}): {', '.join(risky)}")
        if not findings:
            return "No obvious high-risk role permissions or public channel overwrites were found.\n\nThis is a heuristic review, not a complete security certification."
        return "\n".join(f"• {line}" for line in findings[:32]) + (f"\n… plus {len(findings) - 32} more finding(s)." if len(findings) > 32 else "")

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry) -> None:
        guild = entry.guild
        if guild is None:
            return
        action = getattr(entry.action, "name", str(entry.action).split(".")[-1]).lower()
        if action not in NUKE_ACTIONS:
            return
        actor_id = getattr(entry, "user_id", None)
        actor = entry.user
        actor_text = f"{actor} ({actor_id})" if actor else f"Unknown actor ({actor_id})"
        target = getattr(entry.target, "name", None) or str(getattr(entry.target, "id", "unknown target"))
        description = f"Audit action: {action}\nActor: {actor_text}\nTarget: {target}\nReason: {(entry.reason or 'No audit reason')[:250]}"
        await self.log_event(guild, "Admin/Audit Activity", description, AMBER, actor_id=actor_id)
        if actor_id is None or actor_id == OWNER_ID or actor_id in self.store.data["exemptions"].get(str(guild.id), []):
            return
        now = asyncio.get_running_loop().time()
        window = self.nuke_windows[(guild.id, int(actor_id))]
        window.append(now)
        while window and now - window[0] > 25:
            window.popleft()
        if len(window) < 3:
            return
        window.clear()
        await self.log_event(
            guild, "ANTI-NUKE WARNING",
            f"Actor {actor_text} performed at least 3 sensitive server changes within 25 seconds.\n"
            "R.A. did not ban, kick, or strip any roles. Review the audit log and verify the actor.",
            discord.Color.red(), actor_id=actor_id,
        )
        if self.store.data["auto_lockdown"].get(str(guild.id), False) and actor_id != OWNER_ID:
            features = self.bot.get_cog("RAFeatures")
            lock_method = getattr(features, "lock_guild", None) if features else None
            if lock_method is not None:
                try:
                    count = await lock_method(guild)
                    await self.log_event(guild, "ANTI-NUKE CONTAINMENT",
                        f"Optional auto-lockdown enabled: restricted sending in {count} text channel(s). Review and use !lockdown off after the incident.",
                        AMBER, actor_id=actor_id)
                except Exception:
                    log.exception("Anti-nuke auto-lockdown failed for guild %s", guild.id)

    @commands.Cog.listener()
    async def on_webhooks_update(self, channel: discord.abc.GuildChannel) -> None:
        guild = channel.guild
        if not isinstance(channel, (discord.TextChannel, discord.ForumChannel)):
            return
        try:
            hooks = await channel.webhooks()
        except (discord.Forbidden, discord.HTTPException):
            return
        key = f"{guild.id}:{channel.id}"
        current = {hook.id for hook in hooks}
        previous = set(self.store.data["known_webhooks"].get(key, []))
        if key in self.store.data["known_webhooks"] and current != previous:
            added = current - previous
            removed = previous - current
            if added or removed:
                await self.log_event(guild, "Webhook Guard Alert",
                    f"Webhook inventory changed in #{channel.name}.\nAdded IDs: {', '.join(map(str, sorted(added))) or 'none'}\n"
                    f"Removed IDs: {', '.join(map(str, sorted(removed))) or 'none'}", AMBER)
        self.store.data["known_webhooks"][key] = sorted(current)
        await self.store.save()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        for guild in self.bot.guilds:
            try:
                invites = await guild.invites()
                self.invite_uses[guild.id] = {invite.code: (invite.uses or 0) for invite in invites}
            except (discord.Forbidden, discord.HTTPException):
                continue

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if member.bot:
            trusted = self.store.data["trusted_bots"].get(str(member.guild.id), [])
            if member.id not in trusted:
                await self.log_event(member.guild, "Unknown Bot Joined",
                    f"Bot account {member} ({member.id}) joined. R.A. has not automatically kicked it.\n"
                    "Review its roles and permissions, then use !ra_trust_bot add @bot if approved.", AMBER)
        try:
            current = await member.guild.invites()
            now_uses = {invite.code: (invite.uses or 0) for invite in current}
            previous = self.invite_uses.get(member.guild.id, {})
            used = [invite for invite in current if now_uses.get(invite.code, 0) > previous.get(invite.code, 0)]
            if used:
                invite = max(used, key=lambda item: item.uses or 0)
                await self.log_event(member.guild, "Invite Used",
                    f"{member} ({member.id}) joined using invite code {invite.code}; uses: {invite.uses or 0}; "
                    f"inviter: {invite.inviter or 'unknown'}", LAVENDER)
                decoy = self.store.data["decoy_invites"].get(invite.code)
                if decoy:
                    await self.log_event(member.guild, "DECOY INVITE TRIGGERED",
                        f"{member} ({member.id}) joined using a tracked decoy invite.\n"
                        f"Invite code: {invite.code}\nCreated by: {decoy.get('created_by', 'unknown')}\n"
                        "This is an alert only; R.A. did not automatically punish the joining member.", AMBER,
                        actor_id=member.id)
            self.invite_uses[member.guild.id] = now_uses
        except (discord.Forbidden, discord.HTTPException):
            pass

    @commands.Cog.listener()
    async def on_invite_create(self, invite: discord.Invite) -> None:
        guild = self.bot.get_guild(invite.guild.id) if invite.guild else None
        if guild:
            await self.log_event(guild, "Invite Created",
                f"Invite {invite.code} created in {invite.channel or 'unknown channel'} by {invite.inviter or 'unknown user'}.", LAVENDER)

    @commands.Cog.listener()
    async def on_invite_delete(self, invite: discord.Invite) -> None:
        guild = self.bot.get_guild(invite.guild.id) if invite.guild else None
        if guild:
            await self.log_event(guild, "Invite Deleted", f"Invite {invite.code} was deleted.", LAVENDER)
            if invite.code in self.store.data["decoy_invites"]:
                self.store.data["decoy_invites"].pop(invite.code, None)
                await self.store.save()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or message.author.bot or message.content.startswith("!"):
            return
        if message.mention_everyone or len(message.mentions) >= 8:
            count = len(message.mentions)
            label = "@everyone/@here" if message.mention_everyone else f"{count} user mentions"
            await self.log_event(message.guild, "Mass Mention Signal",
                f"{message.author} ({message.author.id}) used {label} in #{getattr(message.channel, 'name', 'channel')} "
                f"(message {message.id}). Message was not automatically deleted.",
                AMBER, actor_id=message.author.id)
        suspicious = [attachment.filename for attachment in message.attachments
                      if Path(attachment.filename).suffix.lower() in DANGEROUS_EXTENSIONS]
        if suspicious:
            await self.log_event(message.guild, "Suspicious Attachment Signal",
                f"{message.author} ({message.author.id}) posted potentially executable file(s): {', '.join(suspicious[:8])}. "
                "R.A. did not download or execute the files.", AMBER, actor_id=message.author.id)
        content = message.content.casefold()
        rules = self.store.data["autoreplies"].get(str(message.guild.id), {})
        for keyword, response in rules.items():
            if keyword.casefold() in content and len(response) <= 1800:
                try:
                    await message.channel.send(response, allowed_mentions=discord.AllowedMentions.none())
                except discord.HTTPException:
                    log.exception("Auto-reply failed in guild %s", message.guild.id)
                break

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState,
                                    after: discord.VoiceState) -> None:
        if member.bot or before.channel is not None or after.channel is None:
            return
        now = asyncio.get_running_loop().time()
        window = self.voice_windows[member.guild.id]
        window.append(now)
        while window and now - window[0] > 30:
            window.popleft()
        if len(window) >= 8 and now - self.voice_alert_at.get(member.guild.id, 0) > 60:
            self.voice_alert_at[member.guild.id] = now
            await self.log_event(member.guild, "Voice Raid Signal",
                f"{len(window)} member voice joins were observed within 30 seconds. This is an alert only; no users were disconnected.", AMBER)

    @commands.command(name="ra")
    @commands.guild_only()
    async def ra_panel(self, ctx: commands.Context) -> None:
        await ctx.send(embed=self.dashboard_embed(ctx.guild), view=ControlPanelView(self))

    @commands.command(name="ra_audit", aliases=["permission_audit"])
    @commands.guild_only()
    async def ra_audit(self, ctx: commands.Context) -> None:
        await ctx.send(embed=make_embed("Read-only Permission Audit", self.permission_audit_text(ctx.guild), AMBER))

    @commands.command(name="ra_nuke_exempt")
    @commands.guild_only()
    async def ra_nuke_exempt(self, ctx: commands.Context, mode: str, member: discord.Member) -> None:
        if member.id == OWNER_ID:
            await ctx.send("The bot owner is already excluded from anti-nuke burst alerts.")
            return
        gid = str(ctx.guild.id)
        values = set(self.store.data["exemptions"].get(gid, []))
        if mode.lower() == "add":
            values.add(member.id)
        elif mode.lower() == "remove":
            values.discard(member.id)
        else:
            await ctx.send("Usage: !ra_nuke_exempt add|remove @member")
            return
        self.store.data["exemptions"][gid] = sorted(values)
        await self.store.save()
        await ctx.send(embed=make_embed("Anti-Nuke Exemptions", f"{member.mention}: **{mode.lower()}** complete."))

    @commands.command(name="ra_nuke_autolockdown")
    @commands.guild_only()
    async def ra_nuke_autolockdown(self, ctx: commands.Context, mode: str) -> None:
        mode = mode.lower()
        if mode not in {"on", "off"}:
            await ctx.send("Usage: !ra_nuke_autolockdown on|off")
            return
        self.store.data["auto_lockdown"][str(ctx.guild.id)] = mode == "on"
        await self.store.save()
        warning = "This can temporarily restrict @everyone sending permissions after an anti-nuke burst. Review the logs and use !lockdown off afterward." if mode == "on" else "Automatic containment is disabled; R.A. will alert only."
        await ctx.send(embed=make_embed("Anti-Nuke Containment", f"Auto-lockdown is now **{mode.upper()}**.\n{warning}", AMBER))

    @commands.command(name="ra_trust_bot")
    @commands.guild_only()
    async def ra_trust_bot(self, ctx: commands.Context, mode: str, member: discord.Member) -> None:
        if not member.bot:
            await ctx.send("That member is not a bot account.")
            return
        gid = str(ctx.guild.id)
        values = set(self.store.data["trusted_bots"].get(gid, []))
        if mode.lower() == "add":
            values.add(member.id)
        elif mode.lower() == "remove":
            values.discard(member.id)
        else:
            await ctx.send("Usage: !ra_trust_bot add|remove @bot")
            return
        self.store.data["trusted_bots"][gid] = sorted(values)
        await self.store.save()
        await ctx.send(embed=make_embed("Trusted Bot List", f"{member.mention}: **{mode.lower()}** complete."))

    @commands.command(name="ra_decoy_invite")
    @commands.guild_only()
    async def ra_decoy_invite(self, ctx: commands.Context, channel: discord.TextChannel | None = None) -> None:
        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel) or target.guild.id != ctx.guild.id:
            await ctx.send("Choose a text channel in this server.")
            return
        try:
            invite = await target.create_invite(
                max_age=86400, max_uses=0, unique=True,
                reason=f"R.A. decoy invite created by {ctx.author} ({ctx.author.id})",
            )
        except discord.Forbidden:
            await ctx.send("I need Create Instant Invite in that channel.")
            return
        except discord.HTTPException:
            await ctx.send("Discord could not create the decoy invite.")
            return
        self.store.data["decoy_invites"][invite.code] = {
            "guild_id": ctx.guild.id, "channel_id": target.id,
            "created_by": ctx.author.id, "created_at": utcnow().isoformat(),
        }
        self.store.data["decoy_invites"] = dict(list(self.store.data["decoy_invites"].items())[-100:])
        await self.store.save()
        await ctx.send(embed=make_embed("Decoy Invite Created",
            f"Invite: {invite.url}\nDestination: {target.mention}\n"
            "This invite expires in 24 hours. R.A. will alert if it is used; no joining member is automatically punished.",
            AMBER))

    @commands.command(name="ra_decoy_invites")
    @commands.guild_only()
    async def ra_decoy_invites(self, ctx: commands.Context) -> None:
        records = [(code, data) for code, data in self.store.data["decoy_invites"].items()
                   if int(data.get("guild_id", 0)) == ctx.guild.id]
        lines = [f"• {code} — <#{data.get('channel_id')}> — created {data.get('created_at', 'unknown')}"
                 for code, data in records[-25:]]
        await ctx.send(embed=make_embed("Tracked Decoy Invites", "\n".join(lines) or "No active decoy invites are tracked.", LAVENDER))

    @commands.command(name="ra_webhooks")
    @commands.guild_only()
    async def ra_webhooks(self, ctx: commands.Context) -> None:
        lines = []
        for channel in ctx.guild.text_channels:
            try:
                hooks = await channel.webhooks()
            except (discord.Forbidden, discord.HTTPException):
                continue
            for hook in hooks:
                lines.append(f"• {hook.name} — ID {hook.id} — #{channel.name} — creator: {hook.user or 'unknown'}")
        body = "\n".join(lines[:35]) or "No accessible webhooks found. R.A. never displays webhook tokens or secret URLs."
        await ctx.send(embed=make_embed("Webhook Inventory", body, LAVENDER))

    @commands.command(name="ra_invites")
    @commands.guild_only()
    async def ra_invites(self, ctx: commands.Context) -> None:
        try:
            invites = await ctx.guild.invites()
        except discord.Forbidden:
            await ctx.send("I need Manage Server (or the required invite permission) to inspect invites.")
            return
        except discord.HTTPException:
            await ctx.send("Discord could not return the invite list.")
            return
        lines = [f"• {i.code} — uses {i.uses or 0} — inviter {i.inviter or 'unknown'} — channel {i.channel or 'unknown'}" for i in invites[:35]]
        await ctx.send(embed=make_embed("Invite Intelligence", "\n".join(lines) or "No active invites found.", LAVENDER))

    @commands.command(name="ra_bots")
    @commands.guild_only()
    async def ra_bots(self, ctx: commands.Context) -> None:
        trusted = set(self.store.data["trusted_bots"].get(str(ctx.guild.id), []))
        bots = [m for m in ctx.guild.members if m.bot]
        lines = [f"• {m} ({m.id}) — {'trusted' if m.id in trusted else 'REVIEW'} — joined {discord.utils.format_dt(m.joined_at, style='R') if m.joined_at else 'unknown'}" for m in bots[:30]]
        await ctx.send(embed=make_embed("Bot Inventory", "\n".join(lines) or "No bot members found.", LAVENDER))

    @commands.command(name="staffnote")
    @commands.guild_only()
    async def staffnote(self, ctx: commands.Context, member: discord.Member, *, note: str) -> None:
        key = f"{ctx.guild.id}:{member.id}"
        records = self.store.data["staff_notes"].setdefault(key, [])
        records.append({"id": len(records) + 1, "author_id": ctx.author.id, "note": note[:700], "created_at": utcnow().isoformat()})
        await self.store.save()
        await ctx.send(embed=make_embed("Staff Note Saved", f"Private note recorded for {member.mention}. Keep sensitive notes factual and access-controlled.", GREEN))

    @commands.command(name="staffnotes")
    @commands.guild_only()
    async def staffnotes(self, ctx: commands.Context, member: discord.Member) -> None:
        records = self.store.data["staff_notes"].get(f"{ctx.guild.id}:{member.id}", [])
        lines = [f"**#{r['id']}** · {r['note'][:220]} · by <@{r['author_id']}>" for r in records[-12:]]
        await ctx.send(embed=make_embed("Staff Notes", "\n".join(lines) or "No notes for this member.", LAVENDER))

    @commands.command(name="staff_report_panel")
    @commands.guild_only()
    async def staff_report_panel(self, ctx: commands.Context) -> None:
        await ctx.send(embed=make_embed("Private Staff Report", "Use this button to submit a private report to the configured R.A. log channel."), view=StaffSubmissionView(self, "report"))

    @commands.command(name="staff_duty_panel")
    @commands.guild_only()
    async def staff_duty_panel(self, ctx: commands.Context) -> None:
        await ctx.send(embed=make_embed("Staff Duty",
            "Configured staff can use the button to toggle their on-duty status. "
            "R.A. stores the start time and shows the active list to the owner."),
            view=StaffDutyView(self))

    @commands.command(name="staff_duty")
    @commands.guild_only()
    async def staff_duty(self, ctx: commands.Context) -> None:
        prefix = f"{ctx.guild.id}:"
        active = [(key.split(":", 1)[1], started) for key, started in self.store.data["staff_duty"].items()
                  if key.startswith(prefix)]
        lines = []
        for user_id, started in active[:30]:
            try:
                dt = datetime.fromisoformat(started)
                lines.append(f"• <@{user_id}> — on duty since {discord.utils.format_dt(dt, style='R')}")
            except (TypeError, ValueError):
                lines.append(f"• <@{user_id}> — on duty")
        await ctx.send(embed=make_embed("Staff On Duty", "\n".join(lines) or "Nobody is currently marked on duty.", LAVENDER))

    @commands.command(name="staff_application_panel")
    @commands.guild_only()
    async def staff_application_panel(self, ctx: commands.Context) -> None:
        await ctx.send(embed=make_embed("Staff Applications", "Interested in joining the team? Send an application privately using the button below."), view=StaffSubmissionView(self, "application"))

    @commands.command(name="ticket_panel")
    @commands.guild_only()
    async def ticket_panel(self, ctx: commands.Context) -> None:
        await ctx.send(embed=make_embed("Support Tickets", "Open a private support channel with the server team."), view=TicketPanelView(self))

    @commands.command(name="ticket_close")
    @commands.guild_only()
    async def ticket_close(self, ctx: commands.Context) -> None:
        channel_id = ctx.channel.id
        key_to_remove = next((key for key, value in self.store.data["tickets"].items() if int(value) == channel_id), None)
        if key_to_remove is None:
            await ctx.send("This channel is not a tracked R.A. ticket.")
            return
        self.store.data["tickets"].pop(key_to_remove, None)
        await self.store.save()
        await ctx.send("Ticket closing in 5 seconds.")
        await asyncio.sleep(5)
        await ctx.channel.delete(reason=f"Ticket closed by {ctx.author}")

    @commands.command(name="autoreply_add")
    @commands.guild_only()
    async def autoreply_add(self, ctx: commands.Context, *, rule: str) -> None:
        parts = rule.split("|", 1)
        if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
            await ctx.send("Usage: !autoreply_add keyword | response")
            return
        keyword, response = parts[0].strip()[:80], parts[1].strip()[:1800]
        self.store.data["autoreplies"].setdefault(str(ctx.guild.id), {})[keyword] = response
        await self.store.save()
        await ctx.send(embed=make_embed("Auto-Reply Added", f"Keyword: **{keyword}**"))

    @commands.command(name="autoreply_remove")
    @commands.guild_only()
    async def autoreply_remove(self, ctx: commands.Context, *, keyword: str) -> None:
        rules = self.store.data["autoreplies"].setdefault(str(ctx.guild.id), {})
        removed = rules.pop(keyword.strip(), None) is not None
        await self.store.save()
        await ctx.send("Auto-reply removed." if removed else "I couldn't find that exact keyword.")

    @commands.command(name="schedule_message")
    @commands.guild_only()
    async def schedule_message(self, ctx: commands.Context, duration: str, channel: discord.TextChannel, *, content: str) -> None:
        if channel.guild.id != ctx.guild.id:
            await ctx.send("Scheduled messages must target a channel in this server.")
            return
        delta = parse_duration(duration)
        if delta is None or delta > timedelta(days=30):
            await ctx.send("Use a duration such as 30m, 4h, or 2d (maximum 30 days).")
            return
        self.store.data["scheduled_messages"].append({
            "guild_id": ctx.guild.id, "channel_id": channel.id, "content": content[:1800],
            "send_at": (utcnow() + delta).isoformat(),
        })
        await self.store.save()
        await ctx.send(embed=make_embed("Message Scheduled", f"I'll post in {channel.mention} {discord.utils.format_dt(utcnow() + delta, style='R')}.", GREEN))

    @commands.command(name="poll")
    @commands.guild_only()
    async def poll(self, ctx: commands.Context, *, raw: str) -> None:
        parts = [part.strip() for part in raw.split("|")]
        if len(parts) < 4 or len(parts) > 7:
            await ctx.send("Usage: !poll 1h | question | option 1 | option 2 [| option 3 ... up to 5]")
            return
        delta = parse_duration(parts[0])
        if delta is None or delta > timedelta(days=7):
            await ctx.send("Poll duration must be between a few seconds and 7 days, e.g. 1h.")
            return
        question, options = parts[1], parts[2:]
        if not question or any(not option for option in options):
            await ctx.send("Please provide a question and at least two non-empty options.")
            return
        lines = [f"{POLL_EMOJIS[i]} {option[:160]}" for i, option in enumerate(options)]
        end = utcnow() + delta
        embed = make_embed("Community Poll", f"**{question[:500]}**\n\n" + "\n".join(lines) + f"\n\nEnds {discord.utils.format_dt(end, style='R')}.", LAVENDER)
        message = await ctx.send(embed=embed)
        for emoji in POLL_EMOJIS[:len(options)]:
            await message.add_reaction(emoji)
        self.store.data["polls"].append({"guild_id": ctx.guild.id, "channel_id": ctx.channel.id,
            "message_id": message.id, "question": question[:500], "options": options,
            "ends_at": end.isoformat()})
        await self.store.save()

    @commands.command(name="server_snapshot")
    @commands.guild_only()
    async def server_snapshot(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        snapshot = {
            "guild": {"id": guild.id, "name": guild.name, "member_count": guild.member_count,
                      "created_at": guild.created_at.isoformat()},
            "roles": [{"id": role.id, "name": role.name, "position": role.position,
                       "permissions": [p for p in DANGEROUS_PERMISSIONS if getattr(role.permissions, p, False)]}
                      for role in guild.roles],
            "channels": [{"id": channel.id, "name": channel.name, "type": str(channel.type),
                          "position": channel.position, "category_id": getattr(channel, "category_id", None),
                          "topic": getattr(channel, "topic", None)} for channel in guild.channels],
            "generated_at": utcnow().isoformat(),
            "note": "Read-only inventory snapshot. It does not contain tokens or private message content and is not an automatic restore script.",
        }
        payload = json.dumps(snapshot, indent=2, ensure_ascii=False).encode("utf-8")
        file = discord.File(io.BytesIO(payload), filename=f"ra-server-snapshot-{guild.id}.json")
        await ctx.send("Read-only server inventory snapshot attached. Review it before making manual changes.", file=file)

    @commands.command(name="member_stats")
    @commands.guild_only()
    async def member_stats(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        humans = sum(1 for member in guild.members if not member.bot)
        bots = sum(1 for member in guild.members if member.bot)
        embed = make_embed("Server Statistics", f"**Members:** {guild.member_count or len(guild.members)}\n"
            f"**Cached humans:** {humans}\n**Cached bots:** {bots}\n"
            f"**Roles:** {len(guild.roles)}\n**Channels:** {len(guild.channels)}\n"
            f"**Boost level:** {guild.premium_tier} ({guild.premium_subscription_count or 0} boosts)\n"
            f"**Created:** {discord.utils.format_dt(guild.created_at, style='D')}", LAVENDER)
        await ctx.send(embed=embed)

    @commands.command(name="staff_activity")
    @commands.guild_only()
    async def staff_activity(self, ctx: commands.Context, member: discord.Member | None = None) -> None:
        target = member or ctx.author
        feature_cog = self.bot.get_cog("RAFeatures")
        cases = []
        if feature_cog is not None:
            cases = [case for case in feature_cog.store.data.get("cases", [])
                     if int(case.get("guild_id", 0)) == ctx.guild.id
                     and int(case.get("moderator_id", 0)) == target.id]
        counts: dict[str, int] = defaultdict(int)
        for case in cases:
            counts[str(case.get("action", "unknown"))] += 1
        summary = "\n".join(f"• {action}: {count}" for action, count in sorted(counts.items()))
        await ctx.send(embed=make_embed("Staff Activity", f"**Staff member:** {target.mention}\n"
            f"**Recorded moderation cases:** {len(cases)}\n\n{summary or 'No moderation cases were found in R.A. case history.'}", LAVENDER))

    @commands.command(name="honeypot_stats")
    @commands.guild_only()
    async def honeypot_stats(self, ctx: commands.Context) -> None:
        feature_cog = self.bot.get_cog("RAFeatures")
        events = []
        if feature_cog is not None:
            events = [event for event in feature_cog.store.data.get("security_events", [])
                      if int(event.get("guild_id", 0)) == ctx.guild.id
                      and event.get("kind") == "honeypot"]
        recent = events[-10:]
        details = "\n".join(f"• {event.get('description', 'Honeypot trigger')[:130]}" for event in reversed(recent))
        await ctx.send(embed=make_embed("Honeypot Analytics", f"**Total recorded triggers:** {len(events)}\n\n"
            f"{details or 'No honeypot triggers recorded.'}", LAVENDER))

    @commands.command(name="ra_case_review")
    @commands.guild_only()
    async def ra_case_review(self, ctx: commands.Context, case_id: int, outcome: str, *, note: str = "No review note provided") -> None:
        outcome = outcome.lower().strip()
        if outcome not in {"confirmed", "dismissed", "revised"}:
            await ctx.send("Usage: !ra_case_review <case_id> confirmed|dismissed|revised [note]")
            return
        feature_cog = self.bot.get_cog("RAFeatures")
        if feature_cog is None:
            await ctx.send("The moderation case store is unavailable.")
            return
        match = next((case for case in feature_cog.store.data.get("cases", [])
                      if int(case.get("id", 0)) == case_id and int(case.get("guild_id", 0)) == ctx.guild.id), None)
        if match is None:
            await ctx.send("I couldn't find that case in this server.")
            return
        key = f"{ctx.guild.id}:{case_id}"
        review = {"case_id": case_id, "outcome": outcome, "note": note[:700],
                  "reviewer_id": ctx.author.id, "reviewed_at": utcnow().isoformat()}
        self.store.data["case_reviews"][key] = review
        await self.store.save()
        await self.log_event(ctx.guild, "Moderation Case Reviewed",
            f"Case #{case_id} was marked {outcome} by {ctx.author} ({ctx.author.id}).\n"
            f"Review note: {note[:600]}\nOriginal action: {match.get('action', 'unknown')} for user {match.get('user_id', 'unknown')}.",
            LAVENDER, actor_id=ctx.author.id)
        await ctx.send(embed=make_embed("Case Review Saved",
            f"Case #{case_id} marked {outcome}. This records a review; it does not automatically reverse bans, timeouts, or other sanctions.",
            GREEN))

    @commands.command(name="ra_incident_report")
    @commands.guild_only()
    async def ra_incident_report(self, ctx: commands.Context, *, title: str = "Security incident") -> None:
        advanced_events = self.guild_events(ctx.guild.id, 100)
        feature_cog = self.bot.get_cog("RAFeatures")
        existing_events = []
        cases = []
        if feature_cog is not None:
            existing_events = [e for e in feature_cog.store.data.get("security_events", [])
                               if int(e.get("guild_id", 0)) == ctx.guild.id][-100:]
            cases = [case for case in feature_cog.store.data.get("cases", [])
                     if int(case.get("guild_id", 0)) == ctx.guild.id][-50:]
        report = {"title": title[:140], "guild_id": ctx.guild.id, "generated_at": utcnow().isoformat(),
                  "advanced_events": advanced_events, "security_events": existing_events, "moderation_cases": cases,
                  "note": "Evidence summary assembled from R.A. records. Verify against Discord audit logs before drawing conclusions."}
        payload = json.dumps(report, indent=2, ensure_ascii=False).encode("utf-8")
        await ctx.send("Incident evidence summary attached. Keep it private and corroborate records against Discord's audit log.",
                       file=discord.File(io.BytesIO(payload), filename=f"ra-incident-{ctx.guild.id}.json"))
        await self.log_event(ctx.guild, "Incident Report Generated", f"Generated report: {title[:140]}", LAVENDER)

    @commands.command(name="honeypot_export")
    @commands.guild_only()
    async def honeypot_export(self, ctx: commands.Context) -> None:
        feature_cog = self.bot.get_cog("RAFeatures")
        events = []
        if feature_cog is not None:
            events = [event for event in feature_cog.store.data.get("security_events", [])
                      if int(event.get("guild_id", 0)) == ctx.guild.id and event.get("kind") == "honeypot"]
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(["timestamp", "user_id", "description", "details"])
        for event in events:
            writer.writerow([event.get("timestamp", ""), event.get("user_id", ""),
                             event.get("description", ""), event.get("details", "")])
        file = discord.File(io.BytesIO(output.getvalue().encode("utf-8-sig")),
                            filename=f"ra-honeypot-{ctx.guild.id}.csv")
        await ctx.send("Honeypot trigger export attached. Treat user IDs and message details as private moderation data.", file=file)

    @commands.command(name="ra_export")
    @commands.guild_only()
    async def ra_export(self, ctx: commands.Context) -> None:
        export = {
            "guild_id": ctx.guild.id, "exported_at": utcnow().isoformat(),
            "events": self.guild_events(ctx.guild.id, 500),
            "staff_submissions": [r for r in self.store.data["staff_submissions"] if r.get("guild_id") == ctx.guild.id],
            "staff_notes": {k: v for k, v in self.store.data["staff_notes"].items() if k.startswith(f"{ctx.guild.id}:")},
        }
        payload = json.dumps(export, indent=2, ensure_ascii=False).encode("utf-8")
        await ctx.send("R.A. evidence export attached. Keep this file private; it may contain sensitive staff reports and notes.",
                       file=discord.File(io.BytesIO(payload), filename=f"ra-evidence-{ctx.guild.id}.json"))

    @tasks.loop(seconds=15)
    async def maintenance(self) -> None:
        now = utcnow()
        changed = False
        remaining_jobs = []
        for job in self.store.data["scheduled_messages"]:
            try:
                due = datetime.fromisoformat(job["send_at"]) <= now
            except (KeyError, ValueError, TypeError):
                due = True
            if not due:
                remaining_jobs.append(job)
                continue
            channel = self.bot.get_channel(int(job.get("channel_id", 0)))
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(int(job.get("channel_id", 0)))
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    channel = None
            if channel is not None and hasattr(channel, "send"):
                try:
                    await channel.send(str(job.get("content", ""))[:1800], allowed_mentions=discord.AllowedMentions.none())
                except discord.HTTPException:
                    log.exception("Scheduled R.A. message failed")
            changed = True
        if len(remaining_jobs) != len(self.store.data["scheduled_messages"]):
            self.store.data["scheduled_messages"] = remaining_jobs

        active_polls = []
        for poll in self.store.data["polls"]:
            try:
                due = datetime.fromisoformat(poll["ends_at"]) <= now
            except (KeyError, ValueError, TypeError):
                due = True
            if not due:
                active_polls.append(poll)
                continue
            channel = self.bot.get_channel(int(poll.get("channel_id", 0)))
            if isinstance(channel, discord.TextChannel):
                try:
                    message = await channel.fetch_message(int(poll["message_id"]))
                    results = []
                    for index, option in enumerate(poll.get("options", [])):
                        reaction = discord.utils.get(message.reactions, emoji=POLL_EMOJIS[index])
                        votes = max(0, reaction.count - 1) if reaction else 0
                        results.append((votes, option))
                    results.sort(reverse=True)
                    result_text = "\n".join(f"**{votes}** vote(s) — {option}" for votes, option in results)
                    await channel.send(embed=make_embed("Poll Results", f"**{poll.get('question', 'Poll')}**\n\n{result_text or 'No votes.'}", GREEN))
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    log.warning("Could not finalize poll %s", poll.get("message_id"))
            changed = True
        if len(active_polls) != len(self.store.data["polls"]):
            self.store.data["polls"] = active_polls
        if changed:
            await self.store.save()

    @maintenance.before_loop
    async def before_maintenance(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(RAAdvanced(bot))
