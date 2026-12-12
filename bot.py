from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import aiohttp
import discord
from aiohttp import web
from discord.ext import commands
from ra_features import RAFeatures
from ra_advanced import RAAdvanced


# ─────────────────────────────────────────────────────────────
# ✦ Configuration
# ─────────────────────────────────────────────────────────────

def required_int_env(name: str) -> int:
    raw = os.getenv(name, "").strip()
    if not raw.isdigit():
        raise RuntimeError(f"Environment variable {name} must be a valid integer.")
    return int(raw)


def parse_id_list(raw: str) -> set[int]:
    """Parse comma-separated Discord IDs, ignoring invalid entries."""
    result: set[int] = set()

    for item in raw.split(","):
        item = item.strip()
        if item.isdigit():
            result.add(int(item))

    return result


TOKEN = os.getenv("TOKEN", os.getenv("DISCORD_TOKEN", "")).strip()
if not TOKEN:
    raise RuntimeError("Missing TOKEN (or DISCORD_TOKEN) environment variable.")

OWNER_ID = required_int_env("OWNER_ID")
SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_SERVICE_KEY = os.getenv("SUPABASE_SERVICE_KEY", "").strip()
LOG_CHANNEL_ID = int(os.getenv("LOG_CHANNEL_ID", "0") or "0")
WELCOME_CHANNEL_ID = int(os.getenv("WELCOME_CHANNEL_ID", "0") or "0")
GOODBYE_CHANNEL_ID = int(os.getenv("GOODBYE_CHANNEL_ID", "0") or "0")
WELCOME_MESSAGE_TEMPLATE = os.getenv(
    "WELCOME_MESSAGE_TEMPLATE",
    "Welcome {user} to **{server}**!\nWe're so happy you're here. Make yourself cozy. 💜",
)
GOODBYE_MESSAGE_TEMPLATE = os.getenv(
    "GOODBYE_MESSAGE_TEMPLATE",
    "**{user}** has left **{server}**. We wish them well. 🌷",
)
WELCOME_IMAGE_URL = os.getenv("WELCOME_IMAGE_URL", "").strip()
GOODBYE_IMAGE_URL = os.getenv("GOODBYE_IMAGE_URL", "").strip()
LEVEL_ROLE_MILESTONES = sorted({int(x) for x in os.getenv("LEVEL_ROLE_MILESTONES", "5,10,20,30,50").split(",") if x.strip().isdigit() and int(x) > 0})
XP_COOLDOWN_SECONDS = 60
XP_MIN_PER_MESSAGE = 8
XP_MAX_PER_MESSAGE = 15
PORT = int(os.getenv("PORT", "10000"))
DATA_FILE = Path(os.getenv("DATA_FILE", "bot_data.json"))

INITIAL_BLACKLIST = parse_id_list(os.getenv("BLACKLIST_IDS", ""))
INITIAL_WHITELIST = parse_id_list(os.getenv("WHITELIST_IDS", ""))
INITIAL_WHITELIST_ONLY = os.getenv("WHITELIST_ONLY", "false").lower() == "true"

PURPLE = discord.Color.from_rgb(139, 92, 246)
LAVENDER = discord.Color.from_rgb(196, 181, 253)
SOFT_PURPLE = discord.Color.from_rgb(109, 40, 217)
SUCCESS = discord.Color.from_rgb(167, 139, 250)
WARNING = discord.Color.from_rgb(251, 191, 36)
ERROR = discord.Color.from_rgb(244, 114, 182)

MAX_REASON_LENGTH = 450
MAX_URL_LENGTH = 500

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("vexi-security-bot")


# ─────────────────────────────────────────────────────────────
# ✦ Persistent state
# ─────────────────────────────────────────────────────────────

class BotState:
    """Small JSON-backed store for access-control settings."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.blacklist: set[int] = set(INITIAL_BLACKLIST)
        self.whitelist: set[int] = set(INITIAL_WHITELIST)
        self.whitelist_only = INITIAL_WHITELIST_ONLY
        # Channel ID -> action: delete, softkick, or softban.
        self.honeypot_channels: dict[int, str] = {}
        self.honeypot_exemptions: set[int] = set()
        self.honeypot_cooldown_seconds = 0
        # Keys are "guild_id:user_id"; values store lifetime XP.
        self.levels: dict[str, int] = {}
        self._lock = asyncio.Lock()

    def load(self) -> None:
        if not self.path.exists():
            return

        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.blacklist.update(int(x) for x in data.get("blacklist", []))
            self.whitelist.update(int(x) for x in data.get("whitelist", []))
            self.whitelist_only = bool(
                data.get("whitelist_only", self.whitelist_only)
            )
            raw_levels = data.get("levels", {})
            if isinstance(raw_levels, dict):
                self.levels = {str(k): max(0, int(v)) for k, v in raw_levels.items()}
            raw_honeypots = data.get("honeypot_channels", [])
            if isinstance(raw_honeypots, list):
                # Backward compatibility: old saves stored only channel IDs.
                self.honeypot_channels = {int(channel_id): "delete" for channel_id in raw_honeypots}
            elif isinstance(raw_honeypots, dict):
                self.honeypot_channels = {
                    int(channel_id): action
                    if action in {"delete", "softkick", "softban"}
                    else "delete"
                    for channel_id, action in raw_honeypots.items()
                }
            self.honeypot_exemptions = {
                int(user_id) for user_id in data.get("honeypot_exemptions", [])
            }
            self.honeypot_cooldown_seconds = max(
                0, min(86400, int(data.get("honeypot_cooldown_seconds", 0)))
            )
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
            log.exception("Could not load state file %s: %s", self.path, exc)
            raise RuntimeError(
                "The bot state file could not be loaded. Fix or remove it before starting."
            ) from exc

    async def save(self) -> None:
        async with self._lock:
            data = {
                "blacklist": sorted(self.blacklist),
                "whitelist": sorted(self.whitelist),
                "whitelist_only": self.whitelist_only,
                "levels": self.levels,
                "honeypot_channels": {
                    str(channel_id): action
                    for channel_id, action in self.honeypot_channels.items()
                },
                "honeypot_exemptions": sorted(self.honeypot_exemptions),
                "honeypot_cooldown_seconds": self.honeypot_cooldown_seconds,
            }
            temporary_path = self.path.with_suffix(self.path.suffix + ".tmp")

            try:
                temporary_path.write_text(
                    json.dumps(data, indent=2),
                    encoding="utf-8",
                )
                temporary_path.replace(self.path)
            except OSError:
                log.exception("Could not save bot state.")
                raise


state = BotState(DATA_FILE)


def level_key(guild_id: int, user_id: int) -> str:
    return f"{guild_id}:{user_id}"


def xp_required(level: int) -> int:
    """Total lifetime XP required to reach a level."""
    return 100 * level + 50 * level * level


def level_from_xp(xp: int) -> int:
    level = 0
    while xp >= xp_required(level + 1):
        level += 1
    return level


def get_member_xp(guild_id: int, user_id: int) -> int:
    return state.levels.get(level_key(guild_id, user_id), 0)


# ─────────────────────────────────────────────────────────────
# ✦ Embed helpers
# ─────────────────────────────────────────────────────────────

def make_embed(
    title: str,
    description: str | None = None,
    *,
    color: discord.Color = PURPLE,
) -> discord.Embed:
    embed = discord.Embed(
        title=f"✦ {title} ✦",
        description=description,
        color=color,
    )
    embed.set_footer(text="VEXI SECURITY  •  soft aesthetics, serious security")
    return embed


def add_user_details(
    embed: discord.Embed,
    user: discord.User | discord.Member,
) -> None:
    embed.set_thumbnail(url=user.display_avatar.url)
    embed.add_field(name="User", value=f"{user.mention}\n`{user}`", inline=True)
    embed.add_field(name="User ID", value=f"`{user.id}`", inline=True)


def clean_reason(reason: str) -> str:
    reason = reason.strip() or "No reason provided"
    return reason[:MAX_REASON_LENGTH]


def valid_http_url(value: str) -> bool:
    """Accept ordinary HTTP(S) links; never fetch or execute submitted files."""
    if len(value) > MAX_URL_LENGTH:
        return False

    try:
        parsed = urlparse(value.strip())
    except ValueError:
        return False

    return (
        parsed.scheme in {"http", "https"}
        and bool(parsed.netloc)
        and not parsed.username
        and not parsed.password
    )


# ─────────────────────────────────────────────────────────────
# ✦ Bot setup
# ─────────────────────────────────────────────────────────────

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.moderation = True
intents.invites = True
intents.voice_states = True


class VexiBot(commands.Bot):
    def __init__(self) -> None:
        super().__init__(command_prefix="!", intents=intents, help_command=None)
        self.web_runner: web.AppRunner | None = None

    async def setup_hook(self) -> None:
        state.load()
        self.add_view(RequestView())
        await self.add_cog(RAFeatures(self))
        # RAAdvanced uses the same key insertion path as !genkey so paid orders
        # land in the existing Supabase keys table.
        self.insert_sunset_key = insert_sunset_key  # type: ignore[attr-defined]
        await self.add_cog(RAAdvanced(self))

        # Register hybrid application commands without creating another client or listener.
        try:
            synced = await self.tree.sync()
            log.info("Synchronized %s application command(s).", len(synced))
        except discord.HTTPException:
            log.exception("Could not synchronize application commands; prefix commands remain available.")

        app = web.Application()
        app.router.add_get("/", health_check)
        app.router.add_get("/health", health_check)

        self.web_runner = web.AppRunner(app)
        await self.web_runner.setup()

        site = web.TCPSite(self.web_runner, "0.0.0.0", PORT)
        await site.start()
        log.info("Health server listening on port %s", PORT)

    async def close(self) -> None:
        if self.web_runner is not None:
            await self.web_runner.cleanup()
        await super().close()


bot = VexiBot()


@bot.check
async def owner_only_global(ctx: commands.Context) -> bool:
    """Hard gate: every prefix command is owner-only, including help commands."""
    return ctx.author.id == OWNER_ID


# ─────────────────────────────────────────────────────────────
# ✦ Permissions and logging
# ─────────────────────────────────────────────────────────────

async def get_log_channel() -> discord.TextChannel | None:
    if not LOG_CHANNEL_ID:
        return None

    channel = bot.get_channel(LOG_CHANNEL_ID)
    if channel is None:
        try:
            channel = await bot.fetch_channel(LOG_CHANNEL_ID)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            log.warning("Could not access log channel %s.", LOG_CHANNEL_ID)
            return None

    return channel if isinstance(channel, discord.TextChannel) else None


async def get_text_channel(channel_id: int) -> discord.TextChannel | None:
    if not channel_id:
        return None
    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            log.warning("Could not access configured channel %s.", channel_id)
            return None
    return channel if isinstance(channel, discord.TextChannel) else None


async def send_in_channel(channel_id: int, embed: discord.Embed) -> bool:
    channel = await get_text_channel(channel_id)
    if channel is None:
        return False
    try:
        await channel.send(embed=embed)
        return True
    except discord.HTTPException:
        log.exception("Could not send message to channel %s.", channel_id)
        return False


async def send_log(embed: discord.Embed) -> bool:
    channel = await get_log_channel()
    if channel is None:
        log.warning("Log channel is not configured or accessible.")
        return False

    try:
        await channel.send(embed=embed)
        return True
    except discord.HTTPException:
        log.exception("Could not send a log message.")
        return False


async def log_access_action(
    member: discord.Member,
    *,
    title: str,
    reason: str,
) -> None:
    embed = make_embed(title, color=WARNING)
    add_user_details(embed, member)
    embed.add_field(name="Reason", value=reason[:1024], inline=False)
    await send_log(embed)


# ─────────────────────────────────────────────────────────────
# ✦ Web health check
# ─────────────────────────────────────────────────────────────

async def health_check(_: web.Request) -> web.Response:
    return web.json_response({"status": "online", "bot": "Vexi Security"})


# Per-process XP cooldowns keep chat spam from farming XP.
xp_cooldowns: dict[str, float] = {}
honeypot_trigger_times: dict[str, float] = {}


async def handle_level_up(
    member: discord.Member,
    channel: discord.abc.Messageable,
    new_level: int,
) -> None:
    embed = make_embed(
        "Level Up!",
        f"{member.mention} reached **Level {new_level}**! Keep being active. ✨",
        color=LAVENDER,
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    try:
        await channel.send(embed=embed)
    except discord.HTTPException:
        log.exception("Could not announce level-up for %s.", member.id)

    # Create milestone roles on demand and award the highest milestone reached.
    reached = [level for level in LEVEL_ROLE_MILESTONES if new_level >= level]
    if not reached:
        return

    guild = member.guild
    milestone = max(reached)

    try:
        # Create every milestone role this member has reached, if it does not exist yet.
        milestone_roles: dict[int, discord.Role] = {}
        for reached_level in reached:
            role_name = f"✦ Level {reached_level}"
            role = discord.utils.get(guild.roles, name=role_name)
            if role is None:
                role = await guild.create_role(
                    name=role_name,
                    colour=LAVENDER,
                    hoist=False,
                    mentionable=False,
                    reason="Automatically created level milestone role",
                )
            milestone_roles[reached_level] = role

        # Members keep only their highest earned milestone role.
        highest_role = milestone_roles[milestone]
        managed_level_roles = [
            r for r in guild.roles if r.name.startswith("✦ Level ") and r != highest_role
        ]
        remove_roles = [r for r in managed_level_roles if r in member.roles]
        if remove_roles:
            await member.remove_roles(*remove_roles, reason="Updated level milestone role")
        if highest_role not in member.roles:
            await member.add_roles(highest_role, reason=f"Reached level {milestone}")
    except discord.Forbidden:
        log.error(
            "Cannot create/assign level roles in %s. Give the bot Manage Roles and move its top role above the level roles.",
            guild.id,
        )
    except discord.HTTPException:
        log.exception("Could not assign level role to %s.", member.id)


# ─────────────────────────────────────────────────────────────
# ✦ Discord events
# ─────────────────────────────────────────────────────────────

@bot.event
async def on_ready() -> None:
    log.info("Logged in as %s (ID: %s)", bot.user, bot.user.id if bot.user else "?")


@bot.event
async def on_message(message: discord.Message) -> None:
    # Remove Discord's default "someone joined" system message.
    if message.type == discord.MessageType.new_member:
        try:
            await message.delete()
        except discord.Forbidden:
            log.warning("Missing Manage Messages permission in channel %s.", message.channel.id)
        except discord.HTTPException:
            log.exception("Could not delete a join system message.")
        return

    # Apply the configured honeypot action to non-owner members.
    if (
        message.guild is not None
        and message.channel.id in state.honeypot_channels
        and not message.author.bot
        and message.author.id != OWNER_ID
        and message.author.id not in state.honeypot_exemptions
    ):
        action = state.honeypot_channels.get(message.channel.id, "delete")
        cooldown_key = f"{message.guild.id}:{message.author.id}"
        now = asyncio.get_running_loop().time()
        last_trigger = honeypot_trigger_times.get(cooldown_key, 0.0)
        if state.honeypot_cooldown_seconds and now - last_trigger < state.honeypot_cooldown_seconds:
            try:
                await message.delete()
            except discord.HTTPException:
                log.exception("Could not delete a honeypot message during cooldown.")
            return
        honeypot_trigger_times[cooldown_key] = now
        observed_text = message.content.strip()
        if not observed_text:
            observed_text = f"[No text; {len(message.attachments)} attachment(s)]"

        try:
            await message.delete()
        except discord.Forbidden:
            log.warning(
                "Missing Manage Messages permission in honeypot channel %s.",
                message.channel.id,
            )
        except discord.HTTPException:
            log.exception("Could not delete a honeypot message.")

        action_result = "Message deleted; no membership action taken."
        member = message.author

        if action == "softkick":
            if isinstance(member, discord.Member):
                try:
                    await member.kick(reason="Honeypot triggered.")
                    action_result = "Softkick completed: member was removed and may rejoin."
                except discord.Forbidden:
                    action_result = "Softkick failed: missing Kick Members permission or role hierarchy."
                except discord.HTTPException:
                    action_result = "Softkick failed: Discord returned an API error."

        elif action == "softban":
            try:
                await message.guild.ban(
                    member,
                    delete_message_seconds=86400,
                    reason="Honeypot triggered (softban).",
                )
                try:
                    await message.guild.unban(
                        member,
                        reason="Temporary honeypot softban completed.",
                    )
                    action_result = (
                        "Softban completed: member was banned then immediately unbanned; "
                        "their messages from the previous 24 hours were deleted. They may rejoin."
                    )
                except discord.Forbidden:
                    action_result = (
                        "WARNING: ban succeeded but automatic unban failed. "
                        "The member may still be banned; manual unban may be required."
                    )
                except discord.HTTPException:
                    action_result = (
                        "WARNING: ban succeeded but automatic unban failed due to a Discord API error. "
                        "Check the server ban list."
                    )
            except discord.Forbidden:
                action_result = "Softban failed: missing Ban Members permission or role hierarchy."
            except discord.HTTPException:
                action_result = "Softban failed: Discord returned an API error."

        alert = make_embed(
            "Honeypot Triggered",
            "A member sent a message in a configured honeypot channel.",
            color=WARNING,
        )
        add_user_details(alert, member)
        alert.add_field(
            name="Channel",
            value=f"{message.channel.mention} ({message.channel.id})",
            inline=False,
        )
        alert.add_field(name="Configured action", value=action, inline=True)
        alert.add_field(name="Result", value=action_result[:1024], inline=False)
        alert.add_field(
            name="Message",
            value=discord.utils.escape_markdown(observed_text[:900]),
            inline=False,
        )
        await send_log(alert)
        features = bot.get_cog("RAFeatures")
        if features is not None:
            await features.record_event(
                message.guild.id,
                "honeypot",
                f"Honeypot action '{action}' triggered in channel {message.channel.id}.",
                message.author.id,
                observed_text[:500],
            )
        return

    # Award XP to real members in servers. Bots and command messages do not earn XP.
    if (message.guild is not None and not message.author.bot
            and message.content.strip() and not message.content.startswith("!")):
        key = level_key(message.guild.id, message.author.id)
        now = asyncio.get_running_loop().time()
        previous = xp_cooldowns.get(key, 0.0)
        if now - previous >= XP_COOLDOWN_SECONDS:
            xp_cooldowns[key] = now
            old_xp = state.levels.get(key, 0)
            old_level = level_from_xp(old_xp)
            gained = random.randint(XP_MIN_PER_MESSAGE, XP_MAX_PER_MESSAGE)
            state.levels[key] = old_xp + gained
            new_level = level_from_xp(state.levels[key])
            await state.save()

            if new_level > old_level:
                await handle_level_up(message.author, message.channel, new_level)

    await bot.process_commands(message)


@bot.event
async def on_member_join(member: discord.Member) -> None:
    if member.bot:
        return

    reason: str | None = None
    if member.id in state.blacklist:
        reason = "Automatically removed: user is on the blacklist."
    elif state.whitelist_only and member.id not in state.whitelist:
        reason = "Automatically removed: whitelist-only mode is enabled."

    if reason is not None:
        try:
            await member.kick(reason=reason)
            await log_access_action(member, title="AUTO-KICKED", reason=reason)
        except discord.Forbidden:
            log.error("Cannot kick %s. Check the bot role and Kick Members permission.", member.id)
        except discord.HTTPException:
            log.exception("Could not auto-kick member %s.", member.id)
        return

    try:
        welcome_description = WELCOME_MESSAGE_TEMPLATE.format(
            user=member.mention,
            server=member.guild.name,
            member_count=member.guild.member_count or "—",
        )
    except (KeyError, ValueError):
        welcome_description = f"Welcome {member.mention} to **{member.guild.name}**! We're so happy you're here. 💜"
    welcome = make_embed("A New Star Arrived!", welcome_description, color=LAVENDER)
    welcome.set_thumbnail(url=member.display_avatar.url)
    welcome.add_field(name="Member number", value=f"`{member.guild.member_count or '—'}`", inline=True)
    if valid_http_url(WELCOME_IMAGE_URL):
        welcome.set_image(url=WELCOME_IMAGE_URL)
    await send_in_channel(WELCOME_CHANNEL_ID, welcome)


@bot.event
async def on_member_remove(member: discord.Member) -> None:
    if member.bot:
        return
    safe_name = discord.utils.escape_markdown(str(member))
    try:
        goodbye_description = GOODBYE_MESSAGE_TEMPLATE.format(
            user=safe_name,
            server=member.guild.name,
            member_count=member.guild.member_count or "—",
        )
    except (KeyError, ValueError):
        goodbye_description = f"**{safe_name}** has left **{member.guild.name}**. We wish them well. 🌷"
    goodbye = make_embed("Until Next Time", goodbye_description, color=SOFT_PURPLE)
    goodbye.set_thumbnail(url=member.display_avatar.url)
    if valid_http_url(GOODBYE_IMAGE_URL):
        goodbye.set_image(url=GOODBYE_IMAGE_URL)
    await send_in_channel(GOODBYE_CHANNEL_ID, goodbye)


# ─────────────────────────────────────────────────────────────
# ✦ Moderation commands
# ─────────────────────────────────────────────────────────────

@bot.command(name="blacklist")
@commands.guild_only()
async def blacklist(
    ctx: commands.Context,
    user: discord.User,
    *,
    reason: str = "No reason provided",
) -> None:
    if user.id == OWNER_ID:
        await ctx.send(embed=make_embed("Nice try", "The bot owner cannot be blacklisted. 💜", color=ERROR))
        return

    reason = clean_reason(reason)
    state.blacklist.add(user.id)
    state.whitelist.discard(user.id)
    await state.save()

    kicked_now = False
    member = ctx.guild.get_member(user.id) if ctx.guild else None

    if member:
        try:
            await member.kick(reason=f"Blacklisted: {reason}")
            kicked_now = True
        except discord.Forbidden:
            log.warning("Could not kick blacklisted member %s.", user.id)

    embed = make_embed("User Blacklisted", color=PURPLE)
    add_user_details(embed, user)
    embed.add_field(
        name="Action",
        value=(
            "Kicked immediately and blocked from rejoining."
            if kicked_now
            else "Added to the blacklist; they will be removed if they join."
        ),
        inline=False,
    )
    embed.add_field(name="Reason", value=reason, inline=False)
    await ctx.send(embed=embed)


@bot.command(name="unblacklist")
@commands.guild_only()
async def unblacklist(ctx: commands.Context, user: discord.User) -> None:
    state.blacklist.discard(user.id)
    await state.save()

    embed = make_embed("User Unblacklisted", color=SUCCESS)
    add_user_details(embed, user)
    embed.add_field(name="Status", value="Removed from the blacklist. 💜", inline=False)
    await ctx.send(embed=embed)


@bot.command(name="whitelist")
@commands.guild_only()
async def whitelist(
    ctx: commands.Context,
    user: discord.User,
    *,
    reason: str = "Approved access",
) -> None:
    state.whitelist.add(user.id)
    state.blacklist.discard(user.id)
    await state.save()

    embed = make_embed("User Whitelisted", color=SUCCESS)
    add_user_details(embed, user)
    embed.add_field(name="Status", value="Approved to join and removed from the blacklist.", inline=False)
    embed.add_field(name="Note", value=clean_reason(reason), inline=False)
    await ctx.send(embed=embed)


@bot.command(name="unwhitelist")
@commands.guild_only()
async def unwhitelist(ctx: commands.Context, user: discord.User) -> None:
    state.whitelist.discard(user.id)
    await state.save()

    embed = make_embed("User Unwhitelisted", color=SOFT_PURPLE)
    add_user_details(embed, user)
    embed.add_field(name="Status", value="Removed from the whitelist.", inline=False)
    await ctx.send(embed=embed)


@bot.command(name="kick")
@commands.guild_only()
async def kick(
    ctx: commands.Context,
    member: discord.Member,
    *,
    reason: str = "No reason provided",
) -> None:
    if member.id == OWNER_ID:
        await ctx.send(embed=make_embed("Nice try", "The bot owner is protected. 💜", color=ERROR))
        return

    reason = clean_reason(reason)
    await member.kick(reason=reason)

    embed = make_embed("User Kicked", color=WARNING)
    add_user_details(embed, member)
    embed.add_field(name="Reason", value=reason, inline=False)
    await ctx.send(embed=embed)


@bot.command(name="ban")
@commands.guild_only()
async def ban(
    ctx: commands.Context,
    user: discord.User,
    *,
    reason: str = "No reason provided",
) -> None:
    if user.id == OWNER_ID:
        await ctx.send(embed=make_embed("Nice try", "The bot owner is protected. 💜", color=ERROR))
        return

    reason = clean_reason(reason)
    await ctx.guild.ban(user, reason=reason, delete_message_seconds=0)

    embed = make_embed("User Banned", color=ERROR)
    add_user_details(embed, user)
    embed.add_field(name="Reason", value=reason, inline=False)
    await ctx.send(embed=embed)


@bot.command(name="unban")
@commands.guild_only()
async def unban(
    ctx: commands.Context,
    user: discord.User,
    *,
    reason: str = "No reason provided",
) -> None:
    reason = clean_reason(reason)
    await ctx.guild.unban(user, reason=reason)

    embed = make_embed("User Unbanned", color=SUCCESS)
    add_user_details(embed, user)
    embed.add_field(name="Reason", value=reason, inline=False)
    await ctx.send(embed=embed)


@bot.command(name="whitelist_mode")
@commands.guild_only()
async def whitelist_mode(ctx: commands.Context, mode: str) -> None:
    mode = mode.lower().strip()

    if mode not in {"on", "off"}:
        await ctx.send(
            embed=make_embed(
                "Invalid mode",
                "Use `!whitelist_mode on` or `!whitelist_mode off`.",
                color=WARNING,
            )
        )
        return

    state.whitelist_only = mode == "on"
    await state.save()

    if state.whitelist_only:
        description = "Whitelist-only mode is now enabled. Only approved users can join."
        title = "Whitelist Mode Enabled"
    else:
        description = "Public joins are enabled. Blacklisted users will still be removed."
        title = "Whitelist Mode Disabled"

    await ctx.send(embed=make_embed(title, description, color=SUCCESS))


# ─────────────────────────────────────────────────────────────
# ✦ Honeypot channel controls
# ─────────────────────────────────────────────────────────────

async def confirm_honeypot_change(
    ctx: commands.Context,
    *,
    title: str,
    description: str,
) -> None:
    """Confirm privately so the honeypot is not announced inside the bait channel."""
    embed = make_embed(title, description, color=SUCCESS)
    try:
        await ctx.author.send(embed=embed)
    except discord.Forbidden:
        await ctx.send(embed=embed, delete_after=12)

    try:
        await ctx.message.add_reaction("✅")
    except discord.HTTPException:
        pass


@bot.command(name="honeypot")
@commands.guild_only()
async def honeypot(ctx: commands.Context) -> None:
    """Turn the current text channel into a honeypot channel."""
    channel = ctx.channel
    if not isinstance(channel, discord.TextChannel):
        await ctx.send("This command can only be used in a text channel.", delete_after=10)
        return

    if channel.id in state.honeypot_channels:
        await confirm_honeypot_change(
            ctx,
            title="Honeypot Already Active",
            description=f"{channel.mention} is already configured as a honeypot channel.",
        )
        return

    state.honeypot_channels[channel.id] = "delete"
    await state.save()

    # Remove the setup command from the channel when possible.
    try:
        await ctx.message.delete()
    except discord.HTTPException:
        pass

    await confirm_honeypot_change(
        ctx,
        title="Honeypot Enabled",
        description=(
            f"{channel.mention} is now a honeypot channel. Its current action is delete. "
            "Use !honeypot_edit delete, !honeypot_edit softkick, or !honeypot_edit softban "
            "to choose what happens when a non-owner member triggers it."
        ),
    )


@bot.command(name="unhoneypot")
@commands.guild_only()
async def unhoneypot(ctx: commands.Context) -> None:
    """Disable honeypot monitoring in the current text channel."""
    channel = ctx.channel
    if not isinstance(channel, discord.TextChannel):
        await ctx.send("This command can only be used in a text channel.", delete_after=10)
        return

    if channel.id not in state.honeypot_channels:
        await confirm_honeypot_change(
            ctx,
            title="No Honeypot Configured",
            description=f"{channel.mention} is not currently a honeypot channel.",
        )
        return

    state.honeypot_channels.pop(channel.id, None)
    await state.save()

    try:
        await ctx.message.delete()
    except discord.HTTPException:
        pass

    await confirm_honeypot_change(
        ctx,
        title="Honeypot Disabled",
        description=f"{channel.mention} is no longer monitored as a honeypot channel.",
    )


@bot.command(name="honeypot_edit", aliases=["honeyput_edit"])
@commands.guild_only()
async def honeypot_edit(ctx: commands.Context, action: str | None = None) -> None:
    """Configure what happens when someone triggers this channel's honeypot."""
    channel = ctx.channel
    if not isinstance(channel, discord.TextChannel):
        await ctx.send("This command can only be used in a text channel.", delete_after=10)
        return

    if channel.id not in state.honeypot_channels:
        await ctx.send(
            embed=make_embed(
                "Honeypot Not Enabled",
                "Run !honeypot in this channel before editing its action.",
                color=WARNING,
            ),
            delete_after=12,
        )
        return

    current_action = state.honeypot_channels[channel.id]
    allowed_actions = {"delete", "softkick", "softban"}

    if action is None:
        await confirm_honeypot_change(
            ctx,
            title="Honeypot Settings",
            description=(
                f"Current action: {current_action}\n"
                "Choose one with !honeypot_edit delete, !honeypot_edit softkick, "
                "or !honeypot_edit softban. The misspelled alias !honeyput_edit also works."
            ),
        )
        return

    action = action.lower().strip()
    if action not in allowed_actions:
        await confirm_honeypot_change(
            ctx,
            title="Unknown Honeypot Action",
            description=(
                "Available actions: delete, softkick, softban.\n"
                "Example: !honeypot_edit softkick"
            ),
        )
        return

    state.honeypot_channels[channel.id] = action
    await state.save()

    descriptions = {
        "delete": "Messages from non-owner members will be deleted and logged. No kick or ban.",
        "softkick": "The triggering member will be kicked from the server and can rejoin.",
        "softban": (
            "The member will be banned then immediately unbanned. "
            "Discord will delete their messages from the previous 24 hours; they can rejoin. "
            "If the unban API call fails, the log will warn that a manual unban may be needed."
        ),
    }

    try:
        await ctx.message.delete()
    except discord.HTTPException:
        pass

    await confirm_honeypot_change(
        ctx,
        title="Honeypot Action Updated",
        description=f"Action for {channel.mention}: **{action}**.\n{descriptions[action]}",
    )


@bot.command(name="honeypot_exempt")
@commands.guild_only()
async def honeypot_exempt(ctx: commands.Context, mode: str, user: discord.User) -> None:
    mode = mode.lower().strip()
    if user.id == OWNER_ID:
        await ctx.send("The bot owner is already excluded from honeypot actions.")
        return
    if mode == "add":
        state.honeypot_exemptions.add(user.id)
    elif mode == "remove":
        state.honeypot_exemptions.discard(user.id)
    else:
        await ctx.send("Usage: !honeypot_exempt add|remove @user")
        return
    await state.save()
    await ctx.send(embed=make_embed("Honeypot Exemptions",
        f"{user.mention} was {'added to' if mode == 'add' else 'removed from'} the exemption list.",
        color=LAVENDER))


@bot.command(name="honeypot_cooldown")
@commands.guild_only()
async def honeypot_cooldown(ctx: commands.Context, seconds: int | None = None) -> None:
    if seconds is None:
        await ctx.send(f"Current honeypot action cooldown: {state.honeypot_cooldown_seconds} seconds.\n"
                       "Use !honeypot_cooldown 0 to disable or choose up to 86400 seconds.")
        return
    if not 0 <= seconds <= 86400:
        await ctx.send("Choose a cooldown from 0 to 86400 seconds.")
        return
    state.honeypot_cooldown_seconds = seconds
    await state.save()
    await ctx.send(embed=make_embed("Honeypot Cooldown Updated",
        f"Repeated triggers by the same member will still have their message deleted, "
        f"but extra kick/ban actions and alerts are suppressed for {seconds} second(s).",
        color=LAVENDER))


# ─────────────────────────────────────────────────────────────
# ✦ Owner command directory + leveling commands
# ─────────────────────────────────────────────────────────────

@bot.command(name="commands", aliases=["help", "cmds"])
async def commands_list(ctx: commands.Context) -> None:
    embed = make_embed(
        "Command Directory",
        "All commands are restricted to the configured `OWNER_ID`. Events like welcome messages and XP still run automatically for members.",
        color=LAVENDER,
    )
    embed.add_field(
        name="✦ Moderation & access",
        value=(
            "`!blacklist <user> [reason]` — block a user\n"
            "`!unblacklist <user>` — remove blacklist entry\n"
            "`!whitelist <user> [reason]` — approve a user\n"
            "`!unwhitelist <user>` — remove whitelist entry\n"
            "`!whitelist_mode <on|off>` — toggle whitelist-only\n"
            "`!kick <member> [reason]` — kick a member\n"
            "`!ban <user> [reason]` — ban a user\n"
            "`!unban <user> [reason]` — unban a user"
        ),
        inline=False,
    )
    embed.add_field(
        name="✦ Server tools",
        value=(
            "`!setup_panel` — post analysis request panel\n"
            "`!honeypot` — make this channel a honeypot\n"
            "`!honeypot_edit <delete|softkick|softban>` — configure its action\n"
            "`!honeypot_exempt add|remove @user` — manage exemptions\n"
            "`!honeypot_cooldown [seconds]` — tune repeat-trigger cooldown\n"
            "`!unhoneypot` — disable honeypot monitoring here\n"
            "`!rank [member]` — view a member's level\n"
            "`!leaderboard` — show the top 10 members\n"
            "`!commands` — show this command directory\n"
            "`!security_help` — all R.A. security and community tools"
        ),
        inline=False,
    )
    embed.add_field(
        name="✦ Automatic features",
        value="Welcome/goodbye messages, XP, level-up announcements, persistent XP, and automatic milestone roles.",
        inline=False,
    )
    await ctx.send(embed=embed)


@bot.command(name="rank")
@commands.guild_only()
async def rank(ctx: commands.Context, member: discord.Member | None = None) -> None:
    target = member or ctx.author
    xp = get_member_xp(ctx.guild.id, target.id)
    level = level_from_xp(xp)
    current_floor = xp_required(level) if level else 0
    next_level_xp = xp_required(level + 1)
    progress = xp - current_floor
    needed = next_level_xp - current_floor
    percentage = int((progress / needed) * 100) if needed else 100
    filled = max(0, min(10, percentage // 10))
    bar = "▰" * filled + "▱" * (10 - filled)

    embed = make_embed(
        f"{target.display_name}'s Rank",
        f"**Level {level}**\n`{bar}` **{percentage}%**\n`{progress:,} / {needed:,} XP` to the next level\n**Total XP:** `{xp:,}`",
        color=LAVENDER,
    )
    embed.set_thumbnail(url=target.display_avatar.url)
    await ctx.send(embed=embed)


@bot.command(name="leaderboard", aliases=["lb", "top"] )
@commands.guild_only()
async def leaderboard(ctx: commands.Context) -> None:
    prefix = f"{ctx.guild.id}:"
    entries = []
    for key, xp in state.levels.items():
        if key.startswith(prefix):
            try:
                user_id = int(key.split(":", 1)[1])
            except ValueError:
                continue
            entries.append((xp, user_id))
    entries.sort(reverse=True)

    lines = []
    for position, (xp, user_id) in enumerate(entries[:10], start=1):
        member = ctx.guild.get_member(user_id)
        name = member.display_name if member else f"User {user_id}"
        lines.append(f"**{position}.** {discord.utils.escape_markdown(name)} — Level {level_from_xp(xp)} · `{xp:,} XP`")

    embed = make_embed(
        "Server Leaderboard",
        "\n".join(lines) if lines else "No XP has been earned here yet. Be the first to chat! ✨",
        color=LAVENDER,
    )
    await ctx.send(embed=embed)


# ─────────────────────────────────────────────────────────────
# ✦ File analysis request modal
# ─────────────────────────────────────────────────────────────

class AnalysisModal(discord.ui.Modal, title="Submit a File for Review"):
    file_url = discord.ui.TextInput(
        label="File URL",
        placeholder="https://…",
        style=discord.TextStyle.short,
        required=True,
        max_length=MAX_URL_LENGTH,
    )

    source = discord.ui.TextInput(
        label="Where did you find it?",
        placeholder="Discord, GitHub, a forum, a website…",
        style=discord.TextStyle.paragraph,
        required=True,
        max_length=1000,
    )

    extra_info = discord.ui.TextInput(
        label="Language / Obfuscator (optional)",
        placeholder="Lua, Python, JavaScript, Luraph, .exe…",
        style=discord.TextStyle.short,
        required=False,
        max_length=250,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        submitted_url = self.file_url.value.strip()

        if not valid_http_url(submitted_url):
            await interaction.response.send_message(
                "That link doesn't look like a valid HTTP(S) URL. Please double-check it. 🌸",
                ephemeral=True,
            )
            return

        review_embed = make_embed(
            "New Analysis Request",
            "A new submission is waiting for review.",
            color=LAVENDER,
        )
        review_embed.add_field(
            name="Client",
            value=f"{interaction.user.mention}\n`{interaction.user}` (`{interaction.user.id}`)",
            inline=False,
        )
        review_embed.add_field(
            name="File URL",
            value=f"<{submitted_url}>",
            inline=False,
        )
        review_embed.add_field(
            name="Download source",
            value=self.source.value[:1024],
            inline=False,
        )
        review_embed.add_field(
            name="Language / Obfuscator",
            value=(self.extra_info.value or "Not specified")[:1024],
            inline=False,
        )
        review_embed.set_footer(text="Treat submitted files and links as untrusted. Do not execute them.")

        if not await send_log(review_embed):
            await interaction.response.send_message(
                "I couldn't deliver your request right now. Please try again later or contact the server owner. 💜",
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            "Your request has been submitted safely. Thank you! I'll review the details and follow up with you. ✨",
            ephemeral=True,
        )


# ─────────────────────────────────────────────────────────────
# ✦ Persistent request button
# ─────────────────────────────────────────────────────────────

class RequestView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Submit a file",
        style=discord.ButtonStyle.primary,
        emoji="🔍",
        custom_id="vexi:submit_analysis_request",
    )
    async def open_modal(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await interaction.response.send_modal(AnalysisModal())


@bot.command(name="setup_panel")
@commands.guild_only()
async def setup_panel(ctx: commands.Context) -> None:
    embed = make_embed(
        "Malware Analysis & Reverse Engineering",
        (
            "Found a suspicious script, bot, or tool? You're welcome to submit it for review. 💜\n\n"
            "**Pricing · BTC only**\n"
            "• Basic check — `~0.00015 BTC` (15,000 sats)\n"
            "• Standard check — `0.00030–0.00045 BTC`\n"
            "• Heavy obfuscation — `0.00060+ BTC`\n\n"
            "Please don't run suspicious files before they've been checked.\n"
            "Use the button below to send a private review request."
        ),
        color=PURPLE,
    )
    embed.set_thumbnail(url=bot.user.display_avatar.url if bot.user else discord.Embed.Empty)
    await ctx.send(embed=embed, view=RequestView())



# ─────────────────────────────────────────────────────────────
# ✦ Supabase key generation
# ─────────────────────────────────────────────────────────────

KEY_TIER_PREFIXES = {
    "Standard": "STD",
    "Plus": "PLUS",
    "Premium": "PREM",
}
KEY_EXPIRATIONS = {
    "7 Days": timedelta(days=7),
    "30 Days": timedelta(days=30),
    "90 Days": timedelta(days=90),
    "Lifetime": None,
}
KEY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def generate_sunset_key(tier: str) -> str:
    """Generate a cryptographically random SUNSET key for a supported tier."""
    try:
        prefix = KEY_TIER_PREFIXES[tier]
    except KeyError as exc:
        raise ValueError("Unsupported key tier.") from exc
    groups = [
        "".join(secrets.choice(KEY_ALPHABET) for _ in range(4))
        for _ in range(2)
    ]
    return f"SUNSET-{prefix}-{'-'.join(groups)}"


def calculate_key_expiration(
    expiration: str,
    *,
    now: datetime | None = None,
) -> str | None:
    """Return a UTC ISO-8601 timestamp, or None for lifetime keys."""
    if expiration not in KEY_EXPIRATIONS:
        raise ValueError("Unsupported key expiration.")
    duration = KEY_EXPIRATIONS[expiration]
    if duration is None:
        return None
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return (current.astimezone(timezone.utc) + duration).isoformat()


async def insert_sunset_key(
    tier: str,
    expiration: str,
    payment_ref: str | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Insert a unique key into Supabase, idempotently for paid orders."""
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return None, None, "Supabase is not configured. Set SUPABASE_URL and SUPABASE_SERVICE_KEY."
    parsed = urlparse(SUPABASE_URL)
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
        return None, None, "SUPABASE_URL must be a valid HTTPS Supabase project URL."

    try:
        expires_at = calculate_key_expiration(expiration)
    except ValueError as exc:
        return None, None, str(exc)
    if payment_ref is not None and not re.fullmatch(r"[A-Za-z0-9._:-]{1,160}", payment_ref):
        return None, None, "The payment reference has an invalid format."

    endpoint = f"{SUPABASE_URL}/rest/v1/keys"
    headers = {
        "apikey": SUPABASE_SERVICE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "return=minimal",
    }
    timeout = aiohttp.ClientTimeout(total=15)

    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async def find_payment_key() -> tuple[str, str | None] | None:
                if payment_ref is None:
                    return None
                params = {
                    "select": "key_code,tier,expires_at",
                    "payment_ref": f"eq.{payment_ref}",
                    "limit": "1",
                }
                async with session.get(endpoint, params=params, headers=headers) as response:
                    if response.status not in {200, 206}:
                        response_text = (await response.text())[:350]
                        log.error("Supabase payment-key lookup failed with HTTP %s: %s", response.status, response_text)
                        raise RuntimeError(
                            "Supabase payment idempotency is not configured. Add the nullable unique `payment_ref` "
                            "column described in README.md."
                        )
                    rows = await response.json(content_type=None)
                if not isinstance(rows, list) or not rows:
                    return None
                row = rows[0]
                if not isinstance(row, dict) or row.get("tier") != tier or not isinstance(row.get("key_code"), str):
                    raise RuntimeError("Supabase has a payment reference with unexpected key data; review the row manually.")
                old_expiry = row.get("expires_at")
                return row["key_code"], old_expiry if isinstance(old_expiry, str) else None

            if payment_ref is not None:
                try:
                    existing = await find_payment_key()
                except RuntimeError as exc:
                    return None, None, str(exc)
                if existing:
                    return existing[0], existing[1], None

            # A 409 means the generated key collided with an existing unique key;
            # a matching payment_ref means this request already issued its key.
            for _ in range(5):
                key_code = generate_sunset_key(tier)
                payload = {
                    "key_code": key_code,
                    "tier": tier,
                    "expires_at": expires_at,
                }
                if payment_ref is not None:
                    payload["payment_ref"] = payment_ref
                async with session.post(endpoint, json=payload, headers=headers) as response:
                    if response.status in {200, 201, 204}:
                        return key_code, expires_at, None
                    if response.status == 409:
                        if payment_ref is not None:
                            try:
                                existing = await find_payment_key()
                            except RuntimeError as exc:
                                return None, None, str(exc)
                            if existing:
                                return existing[0], existing[1], None
                        continue
                    response_text = (await response.text())[:350]
                    log.error(
                        "Supabase key insert failed with HTTP %s: %s",
                        response.status,
                        response_text,
                    )
                    return None, None, f"Supabase rejected the key (HTTP {response.status}). Check the table schema and service permissions."
    except (aiohttp.ClientError, asyncio.TimeoutError):
        log.exception("Could not reach Supabase while generating a key.")
        return None, None, "Could not reach Supabase. Please try again."
    except (RuntimeError, ValueError, aiohttp.ContentTypeError) as exc:
        log.exception("Supabase key generation failed.")
        return None, None, str(exc)[:300]
    return None, None, "Could not generate a unique key after several attempts."


class GenKeyView(discord.ui.View):
    """Owner-only two-select key generator; used ephemerally for slash commands."""

    def __init__(self) -> None:
        super().__init__(timeout=300)
        self.selected_tier: str | None = None
        self.selected_expiration: str | None = None

        self.tier_select = discord.ui.Select(
            placeholder="Choose a key tier…",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(label="Standard", value="Standard", description="STD key"),
                discord.SelectOption(label="Plus", value="Plus", description="PLUS key"),
                discord.SelectOption(label="Premium", value="Premium", description="PREM key"),
            ],
            custom_id="sunset:genkey:tier",
        )
        self.tier_select.callback = self.select_tier
        self.add_item(self.tier_select)

        self.expiration_select = discord.ui.Select(
            placeholder="Choose an expiration…",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(label="7 Days", value="7 Days"),
                discord.SelectOption(label="30 Days", value="30 Days"),
                discord.SelectOption(label="90 Days", value="90 Days"),
                discord.SelectOption(label="Lifetime", value="Lifetime"),
            ],
            custom_id="sunset:genkey:expiration",
        )
        self.expiration_select.callback = self.select_expiration
        self.add_item(self.expiration_select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != OWNER_ID:
            await interaction.response.send_message(
                "Only the configured bot owner can use this key generator.",
                ephemeral=True,
            )
            return False
        return True

    async def select_tier(self, interaction: discord.Interaction) -> None:
        self.selected_tier = self.tier_select.values[0]
        await self.process_selection(interaction)

    async def select_expiration(self, interaction: discord.Interaction) -> None:
        self.selected_expiration = self.expiration_select.values[0]
        await self.process_selection(interaction)

    async def process_selection(self, interaction: discord.Interaction) -> None:
        if self.selected_tier is None or self.selected_expiration is None:
            await interaction.response.edit_message(
                content=(
                    f"**Tier:** {self.selected_tier or 'Not selected'}\n"
                    f"**Expiration:** {self.selected_expiration or 'Not selected'}\n\n"
                    "Choose both dropdowns to generate the key."
                ),
                view=self,
            )
            return

        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(
            content="Both options selected! Generating your key and saving it to Supabase…",
            view=self,
        )

        key_code, expires_at, error = await insert_sunset_key(
            self.selected_tier,
            self.selected_expiration,
        )
        if error or key_code is None:
            await interaction.edit_original_response(
                content=f"**Key generation failed:** {error or 'Unknown error'}",
                view=self,
            )
            return

        expiration_text = (
            "Lifetime (no expiration)"
            if expires_at is None
            else f"{self.selected_expiration} — <t:{int(datetime.fromisoformat(expires_at).timestamp())}:F>"
        )
        await interaction.edit_original_response(
            content=(
                "✅ **Key generated and saved to Supabase!**\n"
                f"**Key:** `{key_code}`\n"
                f"**Tier:** {self.selected_tier}\n"
                f"**Expiration:** {expiration_text}"
            ),
            view=self,
        )


@bot.hybrid_command(
    name="genkey",
    description="Generate and save a SUNSET access key",
)
async def genkey(ctx: commands.Context) -> None:
    # Prefix commands are covered by owner_only_global; hybrid app commands
    # are checked explicitly because they do not pass through that prefix check.
    if ctx.author.id != OWNER_ID:
        if ctx.interaction is not None:
            await ctx.send("Only the configured bot owner can generate keys.", ephemeral=True)
        else:
            await ctx.send("Only the configured bot owner can generate keys.")
        return

    view = GenKeyView()
    prompt = "Choose a tier and an expiration below. Both selections are required."
    if ctx.interaction is not None:
        await ctx.send(prompt, view=view, ephemeral=True)
        return

    # Discord does not support ephemeral responses to message-prefix commands.
    # Keep !genkey private by sending its interactive panel to the owner's DMs.
    try:
        await ctx.author.send(prompt, view=view)
        await ctx.message.add_reaction("📬")
    except discord.Forbidden:
        await ctx.send(
            "I couldn't DM you. Enable DMs from this server, then run !genkey again. "
            "Alternatively, use /genkey for an ephemeral dropdown panel."
        )


# ─────────────────────────────────────────────────────────────
# ✦ Friendly command errors
# ─────────────────────────────────────────────────────────────

@bot.event
async def on_command_error(
    ctx: commands.Context,
    error: commands.CommandError,
) -> None:
    if isinstance(error, commands.CommandNotFound):
        return

    if isinstance(error, commands.NotOwner):
        await ctx.send(
            embed=make_embed(
                "Access restricted",
                "This command is reserved for the bot owner. 💜",
                color=ERROR,
            )
        )
        return

    if isinstance(error, commands.MissingRequiredArgument):
        await ctx.send(
            embed=make_embed(
                "Missing information",
                f"You're missing `{error.param.name}`. Check the command usage and try again.",
                color=WARNING,
            )
        )
        return

    if isinstance(error, commands.BadArgument):
        await ctx.send(
            embed=make_embed(
                "Couldn't understand that",
                "Please check the user mention / ID and try again.",
                color=WARNING,
            )
        )
        return

    if isinstance(error, commands.NoPrivateMessage):
        await ctx.send(
            embed=make_embed(
                "Server only",
                "This command needs to be used inside a server.",
                color=WARNING,
            )
        )
        return

    if isinstance(error, commands.CheckFailure):
        await ctx.send(
            embed=make_embed(
                "Access restricted",
                "Only the configured bot owner (`OWNER_ID`) can use commands. 💜",
                color=ERROR,
            )
        )
        return

    log.error(
        "Unhandled command error in %s",
        ctx.command.qualified_name if ctx.command else "unknown command",
        exc_info=(type(error), error, error.__traceback__),
    )
    await ctx.send(
        embed=make_embed(
            "Something went wrong",
            "The command couldn't be completed. Check the bot logs for details. 🌸",
            color=ERROR,
        )
    )


# ─────────────────────────────────────────────────────────────
# ✦ Start
# ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    bot.run(TOKEN, log_handler=None)
