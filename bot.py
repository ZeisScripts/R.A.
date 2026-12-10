import os
from aiohttp import web
import discord
from discord.ext import commands

TOKEN = os.getenv("TOKEN")
PRIVATE_LOG_CHANNEL_ID = int(os.getenv("LOG_CHANNEL_ID", "0"))

# REPLACE THIS WITH YOUR EXACT DISCORD USER ID (or set OWNER_ID in Render Environment Variables)
OWNER_ID = int(os.getenv("OWNER_ID", "123456789012345678"))

def parse_ids(env_name):
    raw = os.getenv(env_name, "")
    return {int(x.strip()) for x in raw.split(",") if x.strip().isdigit()}

BLACKLIST = parse_ids("BLACKLIST_IDS")
WHITELIST = parse_ids("WHITELIST_IDS")
WHITELIST_ONLY = os.getenv("WHITELIST_ONLY", "false").lower() == "true"

intents = discord.Intents.default()
intents.message_content = True
intents.members = True  # Make sure "Server Members Intent" is toggled ON in Discord Developer Portal!

bot = commands.Bot(command_prefix="!", intents=intents)

# --- Owner-only check ---
def is_bot_owner():
    async def predicate(ctx):
        return ctx.author.id == OWNER_ID
    return commands.check(predicate)

# --- Tiny web server so Render's Web Service stays alive ---
async def health_check(request):
    return web.Response(text="Bot is online!")

async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", 10000))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()

# --- 1. Delete Discord's default "someone joined" system message ---
@bot.event
async def on_message(message: discord.Message):
    if message.type == discord.MessageType.new_member:
        try:
            await message.delete()
        except discord.Forbidden:
            pass
        return

    await bot.process_commands(message)

# --- 2. Auto-kick blacklisted (or non-whitelisted) users on join ---
@bot.event
async def on_member_join(member: discord.Member):
    if member.bot or member.id == OWNER_ID:
        return

    log_channel = bot.get_channel(PRIVATE_LOG_CHANNEL_ID)

    if member.id in BLACKLIST:
        try:
            await member.kick(reason="Auto-kicked: User is blacklisted.")
            if log_channel:
                embed = discord.Embed(
                    title="✦ AUTO-KICKED • BLACKLISTED ✦",
                    description=f"**User:** {member.mention} (`{member}`)\n**ID:** `{member.id}`",
                    color=discord.Color.from_rgb(88, 28, 135),
                )
                await log_channel.send(embed=embed)
        except discord.Forbidden:
            pass
        return

    if WHITELIST_ONLY and member.id not in WHITELIST:
        try:
            await member.kick(reason="Auto-kicked: Whitelist-only mode active.")
            if log_channel:
                embed = discord.Embed(
                    title="✦ AUTO-KICKED • NOT WHITELISTED ✦",
                    description=f"**User:** {member.mention} (`{member}`)\n**ID:** `{member.id}`",
                    color=discord.Color.from_rgb(88, 28, 135),
                )
                await log_channel.send(embed=embed)
        except discord.Forbidden:
            pass

# --- 3. Moderation & Access Commands (Owner ID Only) ---
@bot.command()
@is_bot_owner()
async def blacklist(ctx, user: discord.User, *, reason: str = "No reason provided"):
    """Usage: !blacklist @user [reason]  OR  !blacklist 123456789 [reason]"""
    if user.id == OWNER_ID:
        return

    BLACKLIST.add(user.id)
    WHITELIST.discard(user.id)

    member = ctx.guild.get_member(user.id)
    kicked_now = False
    if member:
        try:
            await member.kick(reason=f"Blacklisted: {reason}")
            kicked_now = True
        except discord.Forbidden:
            pass

    embed = discord.Embed(
        title="✦ USER BLACKLISTED ✦",
        description=(
            f"**User:** {user.mention} (`{user}`)\n"
            f"**User ID:** `{user.id}`\n"
            f"**Action:** {'Kicked immediately & blocked from rejoining' if kicked_now else 'Added to blacklist (will be auto-kicked on join)'}\n"
            f"**Reason:** {reason}"
        ),
        color=discord.Color.from_rgb(88, 28, 135),  # Dark Obsidian Purple
    )
    embed.set_thumbnail(url=user.display_avatar.url)
    await ctx.send(embed=embed)

@bot.command()
@is_bot_owner()
async def whitelist(ctx, user: discord.User, *, reason: str = "Approved access"):
    """Usage: !whitelist @user [reason]  OR  !whitelist 123456789 [reason]"""
    WHITELIST.add(user.id)
    BLACKLIST.discard(user.id)

    embed = discord.Embed(
        title="✦ USER WHITELISTED ✦",
        description=(
            f"**User:** {user.mention} (`{user}`)\n"
            f"**User ID:** `{user.id}`\n"
            f"**Status:** Cleared to join & removed from blacklist\n"
            f"**Note:** {reason}"
        ),
        color=discord.Color.from_rgb(147, 51, 234),  # Bright Violet
    )
    embed.set_thumbnail(url=user.display_avatar.url)
    await ctx.send(embed=embed)

@bot.command()
@is_bot_owner()
async def kick(ctx, member: discord.Member, *, reason: str = "No reason provided"):
    """Usage: !kick @user [reason]  OR  !kick 123456789 [reason]"""
    if member.id == OWNER_ID:
        return

    await member.kick(reason=reason)

    embed = discord.Embed(
        title="✦ USER KICKED ✦",
        description=(
            f"**User:** {member.mention} (`{member}`)\n"
            f"**User ID:** `{member.id}`\n"
            f"**Reason:** {reason}"
        ),
        color=discord.Color.orange(),
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    await ctx.send(embed=embed)

@bot.command()
@is_bot_owner()
async def ban(ctx, user: discord.User, *, reason: str = "No reason provided"):
    """Usage: !ban @user [reason]  OR  !ban 123456789 [reason]"""
    if user.id == OWNER_ID:
        return

    await ctx.guild.ban(user, reason=reason, delete_message_days=0)

    embed = discord.Embed(
        title="✦ USER BANNED ✦",
        description=(
            f"**User:** {user.mention} (`{user}`)\n"
            f"**User ID:** `{user.id}`\n"
            f"**Reason:** {reason}"
        ),
        color=discord.Color.red(),
    )
    embed.set_thumbnail(url=user.display_avatar.url)
    await ctx.send(embed=embed)

@bot.command()
@is_bot_owner()
async def whitelist_mode(ctx, mode: str):
    """Usage: !whitelist_mode on  OR  !whitelist_mode off"""
    global WHITELIST_ONLY
    if mode.lower() == "on":
        WHITELIST_ONLY = True
        embed = discord.Embed(
            title="✦ WHITELIST MODE ENABLED ✦",
            description="Only whitelisted users can join the server. Everyone else will be auto-kicked.",
            color=discord.Color.from_rgb(147, 51, 234),
        )
        await ctx.send(embed=embed)
    elif mode.lower() == "off":
        WHITELIST_ONLY = False
        embed = discord.Embed(
            title="✦ WHITELIST MODE DISABLED ✦",
            description="Public joins enabled. Only blacklisted users will be auto-kicked.",
            color=discord.Color.from_rgb(88, 28, 135),
        )
        await ctx.send(embed=embed)

# --- Pop-up Modal Form ---
class AnalysisModal(discord.ui.Modal, title="Submit File for Malware Analysis"):
    file_url = discord.ui.TextInput(
        label="File URL",
        placeholder="https://github.com... or Google Drive / MediaFire link",
        style=discord.TextStyle.short,
        required=True,
    )
    source = discord.ui.TextInput(
        label="Where did you download it from?",
        placeholder="e.g., Discord DM, GitHub repo, YouTube video, Roblox forum...",
        style=discord.TextStyle.paragraph,
        required=True,
    )
    extra_info = discord.ui.TextInput(
        label="Language / Obfuscator (Optional)",
        placeholder="e.g., Lua (Luraph), Python, Node.js, .exe...",
        style=discord.TextStyle.short,
        required=False,
    )

    async def on_submit(self, interaction: discord.Interaction):
        log_channel = bot.get_channel(PRIVATE_LOG_CHANNEL_ID)
        if log_channel is None:
            await interaction.response.send_message(
                "Error: Private log channel not configured.", ephemeral=True
            )
            return

        review_embed = discord.Embed(
            title="📥 New Malware Analysis Request",
            color=discord.Color.orange(),
        )
        review_embed.add_field(
            name="👤 Client",
            value=f"{interaction.user.mention} (`{interaction.user}` | ID: `{interaction.user.id}`)",
            inline=False,
        )
        review_embed.add_field(
            name="🔗 File URL",
            value=f"`{self.file_url.value}`",
            inline=False,
        )
        review_embed.add_field(
            name="📍 Download Source",
            value=self.source.value,
            inline=False,
        )
        review_embed.add_field(
            name="🛠️ Language / Obfuscator",
            value=self.extra_info.value or "Not specified",
            inline=False,
        )

        await log_channel.send(embed=review_embed)
        await interaction.response.send_message(
            "✅ **Request submitted!** I will review the link and DM you a BTC quote shortly.",
            ephemeral=True,
        )

# --- Persistent Button View ---
class RequestView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Submit File for Analysis",
        style=discord.ButtonStyle.blurple,
        emoji="🔍",
        custom_id="submit_malware_analysis_btn",
    )
    async def open_modal(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await interaction.response.send_modal(AnalysisModal())

@bot.event
async def setup_hook():
    bot.add_view(RequestView())
    await start_web_server()

@bot.event
async def on_ready():
    print(f"Logged in as {bot.user}")

@bot.command()
@is_bot_owner()
async def setup_panel(ctx):
    embed = discord.Embed(
    title="✦ MALWARE ANALYSIS & REVERSE ENGINEERING ✦",
description=(
"Not sure if a script, bot, or tool is safe? Click the button below to submit a link for inspection.\n\n"
"Pricing (BTC Only):\n"
"• Basic Check: ~0.00015 BTC (~15,000 sats)\n"
"• Standard Check: ~0.00030 – 0.00045 BTC\n"
"• Heavy Obfuscation: 0.00060+ BTC\n\n"
"Do not run suspicious files before getting them checked."
),
color=discord.Color.from_rgb(88, 28, 135),
)
await ctx.send(embed=embed, view=RequestView())
bot.run(TOKEN)
