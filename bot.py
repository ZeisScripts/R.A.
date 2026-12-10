from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import discord
from aiohttp import web
from discord.ext import commands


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


TOKEN = os.getenv("TOKEN", "").strip()
if not TOKEN:
    raise RuntimeError("Missing TOKEN environment variable.")

OWNER_ID = required_int_env("OWNER_ID")
LOG_CHANNEL_ID = int(os.getenv("LOG_CHANNEL_ID", "0") or "0")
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


class VexiBot(commands.Bot):
    def __init__(self) -> None:
        super().__init__(command_prefix="!", intents=intents)
        self.web_runner: web.AppRunner | None = None

    async def setup_hook(self) -> None:
        state.load()
        self.add_view(RequestView())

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


# ─────────────────────────────────────────────────────────────
# ✦ Permissions and logging
# ─────────────────────────────────────────────────────────────

def is_bot_owner():
    async def predicate(ctx: commands.Context) -> bool:
        return ctx.author.id == OWNER_ID

    return commands.check(predicate)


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

    await bot.process_commands(message)


@bot.event
async def on_member_join(member: discord.Member) -> None:
    if member.bot or member.id == OWNER_ID:
        return

    reason: str | None = None

    if member.id in state.blacklist:
        reason = "Automatically removed: user is on the blacklist."
    elif state.whitelist_only and member.id not in state.whitelist:
        reason = "Automatically removed: whitelist-only mode is enabled."

    if reason is None:
        return

    try:
        await member.kick(reason=reason)
        await log_access_action(
            member,
            title="AUTO-KICKED",
            reason=reason,
        )
    except discord.Forbidden:
        log.error("Cannot kick %s. Check the bot role and Kick Members permission.", member.id)
    except discord.HTTPException:
        log.exception("Could not auto-kick member %s.", member.id)


# ─────────────────────────────────────────────────────────────
# ✦ Moderation commands
# ─────────────────────────────────────────────────────────────

@bot.command(name="blacklist")
@commands.guild_only()
@is_bot_owner()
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
@is_bot_owner()
async def unblacklist(ctx: commands.Context, user: discord.User) -> None:
    state.blacklist.discard(user.id)
    await state.save()

    embed = make_embed("User Unblacklisted", color=SUCCESS)
    add_user_details(embed, user)
    embed.add_field(name="Status", value="Removed from the blacklist. 💜", inline=False)
    await ctx.send(embed=embed)


@bot.command(name="whitelist")
@commands.guild_only()
@is_bot_owner()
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
@is_bot_owner()
async def unwhitelist(ctx: commands.Context, user: discord.User) -> None:
    state.whitelist.discard(user.id)
    await state.save()

    embed = make_embed("User Unwhitelisted", color=SOFT_PURPLE)
    add_user_details(embed, user)
    embed.add_field(name="Status", value="Removed from the whitelist.", inline=False)
    await ctx.send(embed=embed)


@bot.command(name="kick")
@commands.guild_only()
@is_bot_owner()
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
@is_bot_owner()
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
@is_bot_owner()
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
@is_bot_owner()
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
@is_bot_owner()
async def setup_panel(ctx: commands.Context) -> None:
    embed = make_embed(
        "Malware Analysis & Reverse Engineering",
        (
            "Found a suspicious script, bot, or tool? You're welcome to submit it for review. 💜\n\n"
            "**Pricing · BTC only**\n"
            "୨୧ Basic check — `~0.00015 BTC` (15,000 sats)\n"
            "୨୧ Standard check — `0.00030–0.00045 BTC`\n"
            "୨୧ Heavy obfuscation — `0.00060+ BTC`\n\n"
            "Please don't run suspicious files before they've been checked.\n"
            "Use the button below to send a private review request."
        ),
        color=PURPLE,
    )
    embed.set_thumbnail(url=bot.user.display_avatar.url if bot.user else discord.Embed.Empty)
    await ctx.send(embed=embed, view=RequestView())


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
