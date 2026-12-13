from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import discord
from discord.ext import commands

log = logging.getLogger("ra.features")

OWNER_ID = int(os.getenv("OWNER_ID", "0") or "0")
LOG_CHANNEL_ID = int(os.getenv("LOG_CHANNEL_ID", "0") or "0")
SUGGESTIONS_CHANNEL_ID = int(os.getenv("SUGGESTIONS_CHANNEL_ID", "0") or "0")
APPEALS_CHANNEL_ID = int(os.getenv("APPEALS_CHANNEL_ID", "0") or "0")
STARBOARD_CHANNEL_ID = int(os.getenv("STARBOARD_CHANNEL_ID", "0") or "0")
BIRTHDAY_CHANNEL_ID = int(os.getenv("BIRTHDAY_CHANNEL_ID", "0") or "0")
WELCOME_CHANNEL_ID = int(os.getenv("WELCOME_CHANNEL_ID", "0") or "0")
DATA_PATH = Path(os.getenv("RA_DATA_FILE", "ra_features.json"))

PURPLE = discord.Color.from_rgb(139, 92, 246)
LAVENDER = discord.Color.from_rgb(196, 181, 253)
PINK = discord.Color.from_rgb(244, 114, 182)
AMBER = discord.Color.from_rgb(251, 191, 36)
GREEN = discord.Color.from_rgb(167, 139, 250)

PROFILES = {
    "relaxed": {
        "raid_joins": 12,
        "raid_window": 30,
        "spam_messages": 10,
        "spam_window": 8,
        "duplicate_messages": 5,
        "new_account_days": 2,
        "spam_timeout": 60,
    },
    "balanced": {
        "raid_joins": 8,
        "raid_window": 30,
        "spam_messages": 6,
        "spam_window": 7,
        "duplicate_messages": 4,
        "new_account_days": 7,
        "spam_timeout": 300,
    },
    "strict": {
        "raid_joins": 5,
        "raid_window": 30,
        "spam_messages": 5,
        "spam_window": 7,
        "duplicate_messages": 3,
        "new_account_days": 14,
        "spam_timeout": 600,
    },
}

SCAM_PHRASES = (
    "free nitro",
    "claim nitro",
    "nitro gift",
    "discord nitro gift",
    "free robux",
    "steam gift",
    "claim your reward",
    "airdrop now",
)

URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
DURATION_RE = re.compile(r"(\d+)([smhdw])", re.IGNORECASE)
STAR_EMOJI = "⭐"
GIVEAWAY_EMOJI = "🎉"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def make_embed(title: str, description: str = "", color: discord.Color = PURPLE) -> discord.Embed:
    embed = discord.Embed(title=f"✦ {title} ✦", description=description, color=color)
    embed.set_footer(text="R.A. SECURITY  •  server intelligence")
    return embed


def parse_duration(value: str) -> timedelta | None:
    value = value.strip().lower()
    matches = list(DURATION_RE.finditer(value))
    if not matches or "".join(match.group(0) for match in matches) != value:
        return None

    total = 0
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
    for match in matches:
        total += int(match.group(1)) * units[match.group(2).lower()]
    if total <= 0:
        return None
    return timedelta(seconds=total)


class FeatureStore:
    DEFAULTS: dict[str, Any] = {
        "warnings": {},
        "cases": [],
        "next_case_id": 1,
        "sanctions": [],
        "birthdays": {},
        "birthday_announced": {},
        "reaction_roles": {},
        "giveaways": {},
        "starred_messages": {},
        "watchlist": {},
        "security_events": [],
        "profiles": {},
        "lockdowns": {},
    }

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data = json.loads(json.dumps(self.DEFAULTS))
        self.lock = asyncio.Lock()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                raise ValueError("RA state root must be a JSON object")
            for key, default in self.DEFAULTS.items():
                if key in loaded:
                    self.data[key] = loaded[key]
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            log.exception("Could not load R.A. feature state from %s", self.path)
            raise RuntimeError("R.A. feature data could not be loaded. Check ra_features.json.")

    async def save(self) -> None:
        async with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(self.path.suffix + ".tmp")
            temporary.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
            temporary.replace(self.path)


class SuggestionModal(discord.ui.Modal):
    def __init__(self, cog: "RAFeatures") -> None:
        super().__init__(title="Submit a suggestion")
        self.cog = cog
        self.idea = discord.ui.TextInput(
            label="Your suggestion",
            placeholder="What would make the server better?",
            style=discord.TextStyle.paragraph,
            max_length=1500,
        )
        self.add_item(self.idea)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        channel = self.cog.bot.get_channel(SUGGESTIONS_CHANNEL_ID or LOG_CHANNEL_ID)
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message(
                "Suggestions are not configured right now. Please contact the server owner.",
                ephemeral=True,
            )
            return

        embed = make_embed("New Suggestion", self.idea.value, LAVENDER)
        embed.add_field(name="Submitted by", value=f"{interaction.user.mention} ({interaction.user.id})")
        embed.timestamp = utcnow()
        message = await channel.send(embed=embed)
        for emoji in ("👍", "👎"):
            try:
                await message.add_reaction(emoji)
            except discord.HTTPException:
                pass
        await interaction.response.send_message("Your suggestion has been submitted. Thank you! 💜", ephemeral=True)
        await self.cog.record_event(interaction.guild_id or 0, "suggestion", "A member submitted a suggestion.", interaction.user.id)


class SuggestionView(discord.ui.View):
    def __init__(self, cog: "RAFeatures") -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Submit suggestion", style=discord.ButtonStyle.primary, emoji="💡", custom_id="ra:suggestion:open")
    async def submit(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(SuggestionModal(self.cog))


class AppealModal(discord.ui.Modal):
    def __init__(self, cog: "RAFeatures") -> None:
        super().__init__(title="Submit a moderation appeal")
        self.cog = cog
        self.case_id = discord.ui.TextInput(label="Case ID (if known)", required=False, max_length=20)
        self.explanation = discord.ui.TextInput(
            label="Why should this action be reviewed?",
            style=discord.TextStyle.paragraph,
            max_length=1800,
        )
        self.add_item(self.case_id)
        self.add_item(self.explanation)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        channel_id = APPEALS_CHANNEL_ID or LOG_CHANNEL_ID
        channel = self.cog.bot.get_channel(channel_id) if channel_id else None
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message(
                "Appeals are not configured right now. Please contact the server owner.",
                ephemeral=True,
            )
            return

        embed = make_embed("Moderation Appeal", self.explanation.value, AMBER)
        embed.add_field(name="Member", value=f"{interaction.user.mention} ({interaction.user.id})", inline=False)
        embed.add_field(name="Case ID", value=self.case_id.value.strip() or "Not provided", inline=True)
        embed.timestamp = utcnow()
        await channel.send(embed=embed)
        await interaction.response.send_message("Your appeal has been sent for review. 💜", ephemeral=True)
        await self.cog.record_event(interaction.guild_id or 0, "appeal", "A member submitted an appeal.", interaction.user.id)


class AppealView(discord.ui.View):
    def __init__(self, cog: "RAFeatures") -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Submit an appeal", style=discord.ButtonStyle.secondary, emoji="📝", custom_id="ra:appeal:open")
    async def appeal(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(AppealModal(self.cog))


class BirthdayModal(discord.ui.Modal):
    def __init__(self, cog: "RAFeatures") -> None:
        super().__init__(title="Set your birthday")
        self.cog = cog
        self.date_input = discord.ui.TextInput(
            label="Birthday (MM-DD)",
            placeholder="04-23",
            max_length=5,
        )
        self.add_item(self.date_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = self.date_input.value.strip()
        try:
            birthday = datetime.strptime(raw, "%m-%d").strftime("%m-%d")
        except ValueError:
            await interaction.response.send_message("Use MM-DD, for example 04-23.", ephemeral=True)
            return
        key = f"{interaction.guild_id}:{interaction.user.id}"
        self.cog.store.data["birthdays"][key] = birthday
        await self.cog.store.save()
        await interaction.response.send_message("Your birthday has been saved privately. 🎂", ephemeral=True)


class BirthdayView(discord.ui.View):
    def __init__(self, cog: "RAFeatures") -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Set my birthday", style=discord.ButtonStyle.primary, emoji="🎂", custom_id="ra:birthday:set")
    async def set_birthday(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild_id is None:
            await interaction.response.send_message("Use this inside the server.", ephemeral=True)
            return
        await interaction.response.send_modal(BirthdayModal(self.cog))


class RAFeatures(commands.Cog):
    """Security, moderation, utility and community systems for R.A."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.store = FeatureStore(DATA_PATH)
        self.store.load()
        self.join_windows: dict[int, deque[float]] = defaultdict(lambda: deque(maxlen=100))
        self.message_windows: dict[tuple[int, int], deque[float]] = defaultdict(lambda: deque(maxlen=40))
        self.message_duplicates: dict[tuple[int, int], deque[tuple[float, str]]] = defaultdict(lambda: deque(maxlen=20))
        self.lockdown_alert_cooldown: dict[int, float] = {}
        self.last_starboard_post: dict[int, float] = {}
        self._maintenance_task: asyncio.Task | None = None

    async def cog_load(self) -> None:
        self.bot.add_view(SuggestionView(self))
        self.bot.add_view(AppealView(self))
        self.bot.add_view(BirthdayView(self))
        self._maintenance_task = asyncio.create_task(self.maintenance_loop())

    def cog_unload(self) -> None:
        if self._maintenance_task:
            self._maintenance_task.cancel()

    def profile(self, guild_id: int) -> tuple[str, dict[str, int]]:
        name = self.store.data["profiles"].get(str(guild_id), "balanced")
        if name not in PROFILES:
            name = "balanced"
        return name, PROFILES[name]

    async def fetch_text_channel(self, channel_id: int) -> discord.TextChannel | None:
        if not channel_id:
            return None
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return None
        return channel if isinstance(channel, discord.TextChannel) else None

    async def send_log(self, embed: discord.Embed) -> None:
        channel = await self.fetch_text_channel(LOG_CHANNEL_ID)
        if channel is None:
            log.warning("LOG_CHANNEL_ID is missing or inaccessible; event was not sent to Discord.")
            return
        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            log.exception("Could not send security log.")

    async def record_event(
        self,
        guild_id: int,
        kind: str,
        description: str,
        user_id: int | None = None,
        details: str | None = None,
    ) -> None:
        event = {
            "guild_id": int(guild_id),
            "kind": kind,
            "description": description[:500],
            "user_id": int(user_id) if user_id else None,
            "details": (details or "")[:700],
            "timestamp": utcnow().isoformat(),
        }
        events = self.store.data["security_events"]
        events.append(event)
        del events[:-500]
        await self.store.save()

    def add_case(
        self,
        guild_id: int,
        user_id: int,
        moderator_id: int,
        action: str,
        reason: str,
    ) -> int:
        case_id = int(self.store.data["next_case_id"])
        self.store.data["next_case_id"] = case_id + 1
        self.store.data["cases"].append({
            "id": case_id,
            "guild_id": guild_id,
            "user_id": user_id,
            "moderator_id": moderator_id,
            "action": action,
            "reason": reason[:500],
            "timestamp": utcnow().isoformat(),
        })
        del self.store.data["cases"][:-2000]
        return case_id

    async def log_case(self, guild: discord.Guild, case_id: int, user: discord.abc.User, action: str, reason: str) -> None:
        embed = make_embed(f"Moderation Case #{case_id}", color=AMBER)
        embed.add_field(name="Action", value=action, inline=True)
        embed.add_field(name="User", value=f"{user} ({user.id})", inline=True)
        embed.add_field(name="Moderator", value=f"<@{OWNER_ID}>", inline=True)
        embed.add_field(name="Reason", value=reason[:1024], inline=False)
        embed.add_field(name="Server", value=f"{guild.name} ({guild.id})", inline=False)
        embed.timestamp = utcnow()
        await self.send_log(embed)
        await self.record_event(guild.id, "moderation", f"{action} case #{case_id}", user.id, reason)

    async def delete_message(self, message: discord.Message) -> bool:
        try:
            await message.delete()
            return True
        except discord.NotFound:
            return True
        except discord.Forbidden:
            log.warning("Missing Manage Messages permission in channel %s.", message.channel.id)
            return False
        except discord.HTTPException:
            log.exception("Could not delete message %s.", message.id)
            return False

    async def lock_guild(self, guild: discord.Guild, automatic: bool = False) -> int:
        key = str(guild.id)
        if key in self.store.data["lockdowns"]:
            return 0
        originals: dict[str, bool | None] = {}
        locked_count = 0
        for channel in guild.text_channels:
            if channel.id == LOG_CHANNEL_ID:
                continue
            try:
                overwrite = channel.overwrites_for(guild.default_role)
                originals[str(channel.id)] = overwrite.send_messages
                await channel.set_permissions(
                    guild.default_role,
                    send_messages=False,
                    reason="R.A. security lockdown",
                )
                locked_count += 1
            except discord.Forbidden:
                log.warning("Could not lock channel %s in guild %s.", channel.id, guild.id)
            except discord.HTTPException:
                log.exception("Could not lock channel %s.", channel.id)

        self.store.data["lockdowns"][key] = originals
        await self.store.save()
        await self.record_event(
            guild.id,
            "raid_lockdown" if automatic else "lockdown",
            f"Lockdown enabled; locked {locked_count} text channels.",
        )
        embed = make_embed(
            "Automatic Raid Lockdown" if automatic else "Server Lockdown Enabled",
            f"R.A. restricted @everyone from sending messages in {locked_count} text channels.",
            AMBER,
        )
        await self.send_log(embed)
        return locked_count

    async def unlock_guild(self, guild: discord.Guild) -> int:
        key = str(guild.id)
        originals = self.store.data["lockdowns"].get(key)
        if originals is None:
            return 0
        restored = 0
        for channel_id, previous_value in originals.items():
            channel = guild.get_channel(int(channel_id))
            if not isinstance(channel, discord.TextChannel):
                continue
            try:
                await channel.set_permissions(
                    guild.default_role,
                    send_messages=previous_value,
                    reason="R.A. security lockdown ended",
                )
                restored += 1
            except discord.Forbidden:
                log.warning("Could not restore channel %s.", channel_id)
            except discord.HTTPException:
                log.exception("Could not restore channel %s.", channel_id)
        self.store.data["lockdowns"].pop(key, None)
        await self.store.save()
        await self.record_event(guild.id, "lockdown", f"Lockdown disabled; restored {restored} channels.")
        await self.send_log(make_embed("Server Lockdown Disabled", f"R.A. restored send permissions in {restored} channels.", GREEN))
        return restored

    def threat_score(self, guild_id: int) -> tuple[str, int]:
        cutoff = utcnow() - timedelta(hours=24)
        weights = {
            "raid": 4,
            "raid_lockdown": 4,
            "scam": 3,
            "spam": 2,
            "honeypot": 2,
            "suspicious_account": 1,
            "ghost_ping": 1,
            "watchlist": 2,
        }
        score = 0
        for event in self.store.data["security_events"]:
            if event.get("guild_id") != guild_id:
                continue
            try:
                happened = datetime.fromisoformat(event["timestamp"])
            except (KeyError, ValueError, TypeError):
                continue
            if happened >= cutoff:
                score += weights.get(event.get("kind"), 0)
        if score >= 12:
            return "CRITICAL", score
        if score >= 8:
            return "HIGH", score
        if score >= 4:
            return "SUSPICIOUS", score
        if score >= 2:
            return "ELEVATED", score
        return "NORMAL", score

    async def maintenance_loop(self) -> None:
        await self.bot.wait_until_ready()
        while not self.bot.is_closed():
            try:
                await self.process_expiring_sanctions()
                await self.process_giveaways()
                await self.process_birthdays()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("R.A. maintenance loop encountered an error.")
            await asyncio.sleep(20)

    async def process_expiring_sanctions(self) -> None:
        now = utcnow()
        pending = []
        changed = False
        for sanction in self.store.data["sanctions"]:
            try:
                expires = datetime.fromisoformat(sanction["expires_at"])
            except (KeyError, ValueError, TypeError):
                changed = True
                continue
            if expires > now:
                pending.append(sanction)
                continue

            guild = self.bot.get_guild(int(sanction["guild_id"]))
            if guild is None:
                pending.append(sanction)
                continue
            user_id = int(sanction["user_id"])
            try:
                if sanction["type"] == "tempban":
                    await guild.unban(discord.Object(id=user_id), reason="R.A. temporary ban expired")
                elif sanction["type"] == "tempmute":
                    member = guild.get_member(user_id)
                    if member is None:
                        try:
                            member = await guild.fetch_member(user_id)
                        except discord.NotFound:
                            member = None
                    if member is not None:
                        await member.timeout(None, reason="R.A. temporary mute expired")
                await self.record_event(guild.id, "sanction_expired", f"{sanction['type']} expired.", user_id)
                changed = True
            except discord.NotFound:
                changed = True
            except discord.Forbidden:
                log.error("Could not expire %s for user %s in guild %s.", sanction["type"], user_id, guild.id)
                pending.append(sanction)
            except discord.HTTPException:
                log.exception("Could not expire temporary sanction.")
                pending.append(sanction)
        if changed:
            self.store.data["sanctions"] = pending
            await self.store.save()

    async def process_giveaways(self) -> None:
        now = utcnow()
        finished: list[str] = []
        for message_id, giveaway in list(self.store.data["giveaways"].items()):
            try:
                ends_at = datetime.fromisoformat(giveaway["ends_at"])
            except (KeyError, ValueError, TypeError):
                finished.append(message_id)
                continue
            if ends_at > now:
                continue
            guild = self.bot.get_guild(int(giveaway["guild_id"]))
            channel = await self.fetch_text_channel(int(giveaway["channel_id"]))
            winner_id = None
            entries = sorted({int(x) for x in giveaway.get("entries", [])})
            if entries:
                winner_id = random.choice(entries)
            if channel is not None:
                try:
                    message = await channel.fetch_message(int(message_id))
                    embed = make_embed("Giveaway Ended", f"**Prize:** {giveaway['prize']}", GREEN)
                    if winner_id:
                        embed.add_field(name="Winner", value=f"<@{winner_id}>")
                        await channel.send(f"Congratulations <@{winner_id}>! You won **{giveaway['prize']}**. 🎉")
                    else:
                        embed.add_field(name="Winner", value="No valid entries.")
                    embed.timestamp = utcnow()
                    await message.edit(embed=embed)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    log.exception("Could not finish giveaway %s.", message_id)
            if guild is not None:
                await self.record_event(guild.id, "giveaway", f"Giveaway ended: {giveaway['prize']}")
            finished.append(message_id)
        for message_id in finished:
            self.store.data["giveaways"].pop(message_id, None)
        if finished:
            await self.store.save()

    async def process_birthdays(self) -> None:
        today = utcnow().strftime("%m-%d")
        date_key = utcnow().strftime("%Y-%m-%d")
        birthdays_by_guild: dict[int, list[int]] = defaultdict(list)

        for key, birthday in list(self.store.data["birthdays"].items()):
            if birthday != today:
                continue
            try:
                guild_id_text, user_id_text = key.split(":", 1)
                birthdays_by_guild[int(guild_id_text)].append(int(user_id_text))
            except ValueError:
                continue

        for guild_id, user_ids in birthdays_by_guild.items():
            if self.store.data["birthday_announced"].get(str(guild_id)) == date_key:
                continue
            channel_id = BIRTHDAY_CHANNEL_ID or WELCOME_CHANNEL_ID
            channel = await self.fetch_text_channel(channel_id)
            guild = self.bot.get_guild(guild_id)
            if channel is None or guild is None:
                continue

            mentions = []
            for user_id in user_ids:
                member = guild.get_member(user_id)
                mentions.append(member.mention if member else f"<@{user_id}>")

            names = ", ".join(mentions[:20])
            if len(mentions) > 20:
                names += f" and {len(mentions) - 20} more"
            await channel.send(
                embed=make_embed(
                    "Happy Birthday!",
                    f"Everyone wish {names} a wonderful birthday! 🎂",
                    PINK,
                )
            )
            self.store.data["birthday_announced"][str(guild_id)] = date_key
            await self.store.save()
            for user_id in user_ids:
                await self.record_event(guild_id, "birthday", "A birthday was announced.", user_id)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        profile_name, settings = self.profile(member.guild.id)
        now = time.monotonic()
        window = self.join_windows[member.guild.id]
        window.append(now)
        while window and now - window[0] > settings["raid_window"]:
            window.popleft()

        if len(window) >= settings["raid_joins"]:
            last_alert = self.lockdown_alert_cooldown.get(member.guild.id, 0)
            if now - last_alert > 300:
                self.lockdown_alert_cooldown[member.guild.id] = now
                await self.record_event(member.guild.id, "raid", f"{len(window)} joins within {settings['raid_window']} seconds.", member.id)
                await self.send_log(make_embed(
                    "Possible Join Raid",
                    f"R.A. observed {len(window)} joins within {settings['raid_window']} seconds using the {profile_name} profile.",
                    AMBER,
                ))
                await self.lock_guild(member.guild, automatic=True)

        age = utcnow() - member.created_at
        if age < timedelta(days=settings["new_account_days"]):
            await self.record_event(
                member.guild.id,
                "suspicious_account",
                f"New account joined; account age is under {settings['new_account_days']} days.",
                member.id,
            )
            embed = make_embed("New Account Alert", f"{member.mention} joined with an account younger than {settings['new_account_days']} days. This is a signal for review, not proof of abuse.", AMBER)
            embed.add_field(name="Account created", value=discord.utils.format_dt(member.created_at, style="R"))
            await self.send_log(embed)

        watch_key = f"{member.guild.id}:{member.id}"
        note = self.store.data["watchlist"].get(watch_key)
        if note is not None:
            await self.record_event(member.guild.id, "watchlist", "A watchlisted account joined.", member.id, str(note))
            await self.send_log(make_embed("Watchlist Match", f"{member.mention} is on the server's manual watchlist.\nNote: {str(note)[:800]}", AMBER))

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or message.author.bot or message.author.id == OWNER_ID:
            return
        if not message.content.strip() or message.content.startswith("!"):
            return

        profile_name, settings = self.profile(message.guild.id)
        key = (message.guild.id, message.author.id)
        now = time.monotonic()
        window = self.message_windows[key]
        window.append(now)
        while window and now - window[0] > settings["spam_window"]:
            window.popleft()

        normalized = " ".join(message.content.lower().split())
        duplicates = self.message_duplicates[key]
        duplicates.append((now, normalized))
        while duplicates and now - duplicates[0][0] > 20:
            duplicates.popleft()
        repeated = sum(1 for _, text in duplicates if text == normalized)

        spam_detected = (
            len(window) >= settings["spam_messages"]
            or repeated >= settings["duplicate_messages"]
        )
        if spam_detected:
            await self.delete_message(message)
            timeout_result = "Message deleted."
            if isinstance(message.author, discord.Member):
                try:
                    await message.author.timeout(
                        utcnow() + timedelta(seconds=settings["spam_timeout"]),
                        reason=f"R.A. anti-spam ({profile_name} profile)",
                    )
                    timeout_result += f" Member timed out for {settings['spam_timeout']} seconds."
                except discord.Forbidden:
                    timeout_result += " Timeout failed: check Moderate Members permission and role order."
                except discord.HTTPException:
                    timeout_result += " Timeout failed due to a Discord API error."
            await self.record_event(message.guild.id, "spam", "Anti-spam threshold triggered.", message.author.id, message.content[:500])
            embed = make_embed("Anti-Spam Triggered", f"{message.author.mention} triggered the {profile_name} spam threshold.\n{timeout_result}", AMBER)
            embed.add_field(name="Channel", value=message.channel.mention)
            await self.send_log(embed)
            return

        urls = URL_RE.findall(message.content)
        lowered = message.content.lower()
        scam_phrase = any(phrase in lowered for phrase in SCAM_PHRASES)
        suspicious_domain = any(
            marker in url.lower()
            for url in urls
            for marker in ("discord-gift", "discordnitro", "steamcomrnunity", "steamcommunnity", "nitro-reward")
        )
        if urls and (scam_phrase or suspicious_domain):
            await self.delete_message(message)
            await self.record_event(message.guild.id, "scam", "A message matched a suspicious-link heuristic.", message.author.id, message.content[:500])
            embed = make_embed("Suspicious Link Removed", f"A message from {message.author.mention} matched a scam-link heuristic and was deleted. This is an automated flag, not a definitive verdict.", PINK)
            embed.add_field(name="Channel", value=message.channel.mention)
            embed.add_field(name="Message excerpt", value=discord.utils.escape_markdown(message.content[:800]), inline=False)
            await self.send_log(embed)

    @commands.Cog.listener()
    async def on_message_delete(self, message: discord.Message) -> None:
        if message.guild is None or message.author.bot or not message.mentions:
            return
        mentions = ", ".join(member.mention for member in message.mentions[:10])
        await self.record_event(message.guild.id, "ghost_ping", "A deleted message contained user mentions.", message.author.id, message.content[:500])
        embed = make_embed("Possible Ghost Ping", f"A deleted message by {message.author.mention} contained mentions of {mentions}.", AMBER)
        embed.add_field(name="Channel", value=message.channel.mention)
        embed.add_field(name="Message excerpt", value=discord.utils.escape_markdown(message.content[:700]) or "(no text)", inline=False)
        await self.send_log(embed)

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        if payload.user_id == (self.bot.user.id if self.bot.user else 0):
            return
        message_key = str(payload.message_id)
        mapping = self.store.data["reaction_roles"].get(message_key)
        if mapping and str(payload.emoji) == mapping["emoji"]:
            guild = self.bot.get_guild(int(mapping["guild_id"]))
            if guild:
                role = guild.get_role(int(mapping["role_id"]))
                member = payload.member or guild.get_member(payload.user_id)
                if role and member:
                    try:
                        await member.add_roles(role, reason="R.A. reaction role")
                    except discord.Forbidden:
                        log.warning("Could not assign reaction role %s.", role.id)
                    except discord.HTTPException:
                        log.exception("Reaction role assignment failed.")

        giveaway = self.store.data["giveaways"].get(message_key)
        if giveaway and str(payload.emoji) == GIVEAWAY_EMOJI:
            entries = set(int(x) for x in giveaway.get("entries", []))
            entries.add(payload.user_id)
            giveaway["entries"] = sorted(entries)
            await self.store.save()

        if str(payload.emoji) == STAR_EMOJI and STARBOARD_CHANNEL_ID:
            await self.try_starboard(payload)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent) -> None:
        message_key = str(payload.message_id)
        mapping = self.store.data["reaction_roles"].get(message_key)
        if mapping and str(payload.emoji) == mapping["emoji"]:
            guild = self.bot.get_guild(int(mapping["guild_id"]))
            if guild:
                role = guild.get_role(int(mapping["role_id"]))
                member = guild.get_member(payload.user_id)
                if role and member:
                    try:
                        await member.remove_roles(role, reason="R.A. reaction role removed")
                    except discord.Forbidden:
                        log.warning("Could not remove reaction role %s.", role.id)
                    except discord.HTTPException:
                        log.exception("Reaction role removal failed.")

        giveaway = self.store.data["giveaways"].get(message_key)
        if giveaway and str(payload.emoji) == GIVEAWAY_EMOJI:
            giveaway["entries"] = [int(x) for x in giveaway.get("entries", []) if int(x) != payload.user_id]
            await self.store.save()

    async def try_starboard(self, payload: discord.RawReactionActionEvent) -> None:
        now = time.monotonic()
        if now - self.last_starboard_post.get(payload.message_id, 0) < 30:
            return
        self.last_starboard_post[payload.message_id] = now
        guild = self.bot.get_guild(payload.guild_id) if payload.guild_id else None
        source_channel = guild.get_channel(payload.channel_id) if guild else None
        target = await self.fetch_text_channel(STARBOARD_CHANNEL_ID)
        if not isinstance(source_channel, discord.TextChannel) or target is None:
            return
        try:
            message = await source_channel.fetch_message(payload.message_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return
        star_count = next((reaction.count for reaction in message.reactions if str(reaction.emoji) == STAR_EMOJI), 0)
        if star_count < 3 or str(message.id) in self.store.data["starred_messages"]:
            return
        embed = make_embed("Starboard", message.content[:3500] or "(attachment / embed)", LAVENDER)
        embed.set_author(name=str(message.author), icon_url=message.author.display_avatar.url)
        embed.add_field(name="Source", value=f"[Jump to message]({message.jump_url})")
        embed.add_field(name="Stars", value=f"{star_count} ⭐", inline=True)
        if message.attachments:
            embed.set_image(url=message.attachments[0].url)
        posted = await target.send(embed=embed)
        self.store.data["starred_messages"][str(message.id)] = posted.id
        await self.store.save()

    @commands.command(name="security")
    @commands.guild_only()
    async def security_dashboard(self, ctx: commands.Context) -> None:
        profile_name, _ = self.profile(ctx.guild.id)
        threat, score = self.threat_score(ctx.guild.id)
        locked = str(ctx.guild.id) in self.store.data["lockdowns"]
        recent = [
            event for event in self.store.data["security_events"]
            if event.get("guild_id") == ctx.guild.id
        ][-5:]
        recent_text = "\n".join(
            f"• {event['kind']}: {event['description'][:90]}"
            for event in reversed(recent)
        ) or "No recent security events."
        embed = make_embed("Security Dashboard", f"**Threat level:** {threat} ({score} points / 24h)\n**Profile:** {profile_name}\n**Lockdown:** {'ACTIVE' if locked else 'inactive'}", AMBER if threat in {"HIGH", "CRITICAL"} else LAVENDER)
        embed.add_field(name="Recent activity", value=recent_text, inline=False)
        embed.add_field(name="Monitoring", value="Anti-raid • Anti-spam • Suspicious-link heuristics • New-account alerts • Ghost-ping alerts • Watchlist", inline=False)
        await ctx.send(embed=embed)

    @commands.command(name="security_profile")
    @commands.guild_only()
    async def security_profile(self, ctx: commands.Context, profile: str | None = None) -> None:
        current, settings = self.profile(ctx.guild.id)
        if profile is None:
            await ctx.send(embed=make_embed("Security Profile", f"Current: **{current}**\nAvailable: relaxed, balanced, strict"))
            return
        profile = profile.lower().strip()
        if profile not in PROFILES:
            await ctx.send("Choose relaxed, balanced, or strict.", delete_after=10)
            return
        self.store.data["profiles"][str(ctx.guild.id)] = profile
        await self.store.save()
        await self.record_event(ctx.guild.id, "profile", f"Security profile changed to {profile}.", ctx.author.id)
        await ctx.send(embed=make_embed("Security Profile Updated", f"R.A. is now using **{profile}** monitoring.", GREEN))

    @commands.command(name="security_events", aliases=["events"])
    @commands.guild_only()
    async def security_events(self, ctx: commands.Context, count: int = 10) -> None:
        count = max(1, min(count, 20))
        events = [event for event in self.store.data["security_events"] if event.get("guild_id") == ctx.guild.id][-count:]
        if not events:
            await ctx.send(embed=make_embed("Security Event Archive", "No events have been recorded yet."))
            return
        lines = []
        for event in reversed(events):
            lines.append(f"**{event['kind']}** · {event['description'][:140]}")
        await ctx.send(embed=make_embed("Security Event Archive", "\n".join(lines), LAVENDER))

    @commands.command(name="lockdown", aliases=["raidmode"])
    @commands.guild_only()
    async def lockdown(self, ctx: commands.Context, mode: str) -> None:
        mode = mode.lower().strip()
        if mode == "on":
            count = await self.lock_guild(ctx.guild)
            await ctx.send(embed=make_embed("Lockdown Enabled", f"Restricted @everyone in {count} text channels.", AMBER))
        elif mode == "off":
            count = await self.unlock_guild(ctx.guild)
            await ctx.send(embed=make_embed("Lockdown Disabled", f"Restored send permissions in {count} channels.", GREEN))
        else:
            await ctx.send("Usage: !lockdown on or !lockdown off", delete_after=10)

    @commands.command(name="warn")
    @commands.guild_only()
    async def warn(self, ctx: commands.Context, member: discord.Member, *, reason: str = "No reason provided") -> None:
        reason = reason[:450]
        key = f"{ctx.guild.id}:{member.id}"
        warnings = self.store.data["warnings"].setdefault(key, [])
        warnings.append({"reason": reason, "moderator_id": ctx.author.id, "timestamp": utcnow().isoformat()})
        case_id = self.add_case(ctx.guild.id, member.id, ctx.author.id, "warn", reason)
        await self.store.save()
        await self.log_case(ctx.guild, case_id, member, "Warning", reason)
        await ctx.send(embed=make_embed("Warning Recorded", f"{member.mention} received warning **#{case_id}**.\nReason: {reason}", AMBER))

    @commands.command(name="warnings")
    @commands.guild_only()
    async def warnings(self, ctx: commands.Context, member: discord.Member) -> None:
        records = self.store.data["warnings"].get(f"{ctx.guild.id}:{member.id}", [])
        if not records:
            await ctx.send(embed=make_embed("Warning History", f"{member.mention} has no recorded warnings."))
            return
        lines = [f"**{index}.** {item['reason'][:180]}" for index, item in enumerate(records[-15:], start=max(1, len(records) - 14))]
        await ctx.send(embed=make_embed("Warning History", "\n".join(lines), LAVENDER))

    @commands.command(name="clearwarnings")
    @commands.guild_only()
    async def clearwarnings(self, ctx: commands.Context, member: discord.Member) -> None:
        self.store.data["warnings"].pop(f"{ctx.guild.id}:{member.id}", None)
        case_id = self.add_case(ctx.guild.id, member.id, ctx.author.id, "clear_warnings", "Warning history cleared.")
        await self.store.save()
        await self.log_case(ctx.guild, case_id, member, "Clear warnings", "Warning history cleared.")
        await ctx.send(embed=make_embed("Warnings Cleared", f"Cleared warning history for {member.mention}.", GREEN))

    @commands.command(name="case")
    @commands.guild_only()
    async def case(self, ctx: commands.Context, case_id: int) -> None:
        match = next((item for item in self.store.data["cases"] if int(item["id"]) == case_id and int(item["guild_id"]) == ctx.guild.id), None)
        if not match:
            await ctx.send("I couldn't find that case in this server.", delete_after=10)
            return
        embed = make_embed(f"Case #{case_id}", match["reason"], LAVENDER)
        embed.add_field(name="Action", value=match["action"], inline=True)
        embed.add_field(name="User", value=f"<@{match['user_id']}> ({match['user_id']})", inline=True)
        embed.add_field(name="Moderator", value=f"<@{match['moderator_id']}>", inline=True)
        embed.add_field(name="Date", value=match["timestamp"], inline=False)
        await ctx.send(embed=embed)

    @commands.command(name="tempban")
    @commands.guild_only()
    async def tempban(self, ctx: commands.Context, user: discord.User, duration: str, *, reason: str = "No reason provided") -> None:
        delta = parse_duration(duration)
        if delta is None or delta > timedelta(days=365):
            await ctx.send("Use a duration like 30m, 12h, 7d, or 1w (maximum 365d).", delete_after=10)
            return
        await ctx.guild.ban(user, reason=f"Temporary ban: {reason[:400]}", delete_message_seconds=0)
        expires = utcnow() + delta
        self.store.data["sanctions"].append({
            "guild_id": ctx.guild.id,
            "user_id": user.id,
            "type": "tempban",
            "expires_at": expires.isoformat(),
            "reason": reason[:450],
        })
        case_id = self.add_case(ctx.guild.id, user.id, ctx.author.id, "tempban", reason)
        await self.store.save()
        await self.log_case(ctx.guild, case_id, user, "Temporary ban", reason)
        await ctx.send(embed=make_embed("Temporary Ban", f"**{user}** was banned until {discord.utils.format_dt(expires, style='F')}.\nCase: #{case_id}", AMBER))

    @commands.command(name="tempmute")
    @commands.guild_only()
    async def tempmute(self, ctx: commands.Context, member: discord.Member, duration: str, *, reason: str = "No reason provided") -> None:
        delta = parse_duration(duration)
        if delta is None or delta > timedelta(days=28):
            await ctx.send("Use a duration like 10m, 2h, or 7d (maximum 28d).", delete_after=10)
            return
        expires = utcnow() + delta
        await member.timeout(expires, reason=reason[:450])
        self.store.data["sanctions"].append({
            "guild_id": ctx.guild.id,
            "user_id": member.id,
            "type": "tempmute",
            "expires_at": expires.isoformat(),
            "reason": reason[:450],
        })
        case_id = self.add_case(ctx.guild.id, member.id, ctx.author.id, "tempmute", reason)
        await self.store.save()
        await self.log_case(ctx.guild, case_id, member, "Temporary mute", reason)
        await ctx.send(embed=make_embed("Temporary Mute", f"{member.mention} was timed out until {discord.utils.format_dt(expires, style='F')}.\nCase: #{case_id}", AMBER))

    @commands.command(name="watchlist_add")
    @commands.guild_only()
    async def watchlist_add(self, ctx: commands.Context, user: discord.User, *, note: str = "No note provided") -> None:
        self.store.data["watchlist"][f"{ctx.guild.id}:{user.id}"] = note[:400]
        await self.store.save()
        await ctx.send(embed=make_embed("Watchlist Updated", f"Added {user} ({user.id}) to the manual watchlist.\nNote: {note[:400]}", LAVENDER))

    @commands.command(name="watchlist_remove")
    @commands.guild_only()
    async def watchlist_remove(self, ctx: commands.Context, user: discord.User) -> None:
        self.store.data["watchlist"].pop(f"{ctx.guild.id}:{user.id}", None)
        await self.store.save()
        await ctx.send(embed=make_embed("Watchlist Updated", f"Removed {user} from the manual watchlist.", GREEN))

    @commands.command(name="appeal_panel")
    @commands.guild_only()
    async def appeal_panel(self, ctx: commands.Context) -> None:
        await ctx.send(embed=make_embed("Moderation Appeals", "Need a moderation action reviewed? Submit an appeal privately using the button below."), view=AppealView(self))

    @commands.command(name="suggestion_panel")
    @commands.guild_only()
    async def suggestion_panel(self, ctx: commands.Context) -> None:
        await ctx.send(embed=make_embed("Suggestions", "Have an idea to improve the server? Submit it below. Members can vote on suggestions."), view=SuggestionView(self))

    @commands.command(name="birthday_panel")
    @commands.guild_only()
    async def birthday_panel(self, ctx: commands.Context) -> None:
        await ctx.send(embed=make_embed("Birthday Settings", "Use the button below to privately save your birthday. Format: MM-DD."), view=BirthdayView(self))

    @commands.command(name="birthday_remove")
    @commands.guild_only()
    async def birthday_remove(self, ctx: commands.Context, member: discord.Member) -> None:
        self.store.data["birthdays"].pop(f"{ctx.guild.id}:{member.id}", None)
        await self.store.save()
        await ctx.send(embed=make_embed("Birthday Removed", f"Removed the saved birthday for {member.mention}.", GREEN))

    @commands.command(name="birthday_list")
    @commands.guild_only()
    async def birthday_list(self, ctx: commands.Context) -> None:
        entries = []
        for key, birthday in self.store.data["birthdays"].items():
            if key.startswith(f"{ctx.guild.id}:"):
                user_id = key.split(":", 1)[1]
                entries.append(f"<@{user_id}> — {birthday}")
        await ctx.send(embed=make_embed("Saved Birthdays", "\n".join(entries[:40]) or "No birthdays saved yet.", LAVENDER))

    @commands.command(name="reactionrole")
    @commands.guild_only()
    async def reactionrole(self, ctx: commands.Context, role: discord.Role, emoji: str = "⭐") -> None:
        if role >= ctx.guild.me.top_role:
            await ctx.send("I need my highest role to be above that role.", delete_after=10)
            return
        embed = make_embed("Choose Your Role", f"React with {emoji} to toggle {role.mention}.")
        message = await ctx.send(embed=embed)
        try:
            await message.add_reaction(emoji)
        except discord.HTTPException:
            await message.delete()
            await ctx.send("I couldn't add that emoji. Try a standard Unicode emoji.", delete_after=10)
            return
        self.store.data["reaction_roles"][str(message.id)] = {
            "guild_id": ctx.guild.id,
            "channel_id": ctx.channel.id,
            "role_id": role.id,
            "emoji": emoji,
        }
        await self.store.save()

    @commands.command(name="giveaway")
    @commands.guild_only()
    async def giveaway(self, ctx: commands.Context, duration: str, *, prize: str) -> None:
        delta = parse_duration(duration)
        if delta is None or delta > timedelta(days=30):
            await ctx.send("Use a duration like 30m, 12h, or 7d (maximum 30d).", delete_after=10)
            return
        ends = utcnow() + delta
        embed = make_embed("Giveaway", f"**Prize:** {prize[:700]}\nReact with {GIVEAWAY_EMOJI} to enter.\nEnds {discord.utils.format_dt(ends, style='R')}.", PINK)
        embed.add_field(name="Hosted by", value=ctx.author.mention)
        message = await ctx.send(embed=embed)
        await message.add_reaction(GIVEAWAY_EMOJI)
        self.store.data["giveaways"][str(message.id)] = {
            "guild_id": ctx.guild.id,
            "channel_id": ctx.channel.id,
            "prize": prize[:700],
            "ends_at": ends.isoformat(),
            "entries": [],
            "host_id": ctx.author.id,
        }
        await self.store.save()

    @commands.command(name="security_help")
    async def security_help(self, ctx: commands.Context) -> None:
        embed = make_embed(
            "R.A. Feature Commands",
            "\n".join([
                "!security — security dashboard and threat score",
                "!security_profile relaxed|balanced|strict — tune monitoring",
                "!security_events [count] — recent event archive",
                "!lockdown on|off — lock or restore server text channels",
                "!warn @member reason; !warnings @member; !clearwarnings @member",
                "!case ID — inspect a moderation case",
                "!tempban @user 7d reason; !tempmute @member 30m reason",
                "!watchlist_add @user note; !watchlist_remove @user",
                "!appeal_panel; !suggestion_panel; !birthday_panel",
                "!birthday_list; !birthday_remove @member",
                "!reactionrole @role [emoji]; !giveaway 1h prize",
                "!ra — interactive control panel; !ra_audit — read-only permission audit",
                "!ra_nuke_exempt add|remove @member; !ra_nuke_autolockdown on|off",
                "!ra_webhooks; !ra_invites; !ra_decoy_invite [#channel]; !ra_bots",
                "!staff_duty_panel; !staff_duty; !ticket_panel; !ticket_close; !staff_report_panel; !staff_application_panel",
                "!setup_bitcoin; !edit_bitcoin <panel name> — configure or edit a named payment panel",
                "!bitcoin_panel — set up or refresh the Bitcoin access panel (!afk remains an alias)",
                "!add_verification; !remove_verification — set up or restore member verification and channel access",
                "!ra_case_review ID confirmed|dismissed|revised; !ra_incident_report; !ra_export",
                "!server_snapshot; !member_stats; !honeypot_stats; !honeypot_export",
            ]),
            LAVENDER,
        )
        embed.add_field(
            name="Configured through environment variables",
            value="LOG_CHANNEL_ID, SUGGESTIONS_CHANNEL_ID, APPEALS_CHANNEL_ID, STARBOARD_CHANNEL_ID, BIRTHDAY_CHANNEL_ID, RA_ADVANCED_DATA_FILE, RA_STAFF_ROLE_ID, RA_TICKET_CATEGORY_ID, RA_TICKET_PANEL_CHANNEL_ID, RA_AFK_PANEL_CHANNEL_ID",
            inline=False,
        )
        await ctx.send(embed=embed)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(RAFeatures(bot))
