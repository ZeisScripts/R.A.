import os
from aiohttp import web
import discord
from discord.ext import commands

TOKEN = os.getenv("TOKEN")
PRIVATE_LOG_CHANNEL_ID = int(os.getenv("LOG_CHANNEL_ID", "0"))

intents = discord.Intents.default()
intents.message_content = True  # Make sure Message Content Intent is enabled in Discord Developer Portal
bot = commands.Bot(command_prefix="!", intents=intents)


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
@commands.has_permissions(administrator=True)
async def setup_panel(ctx):
    embed = discord.Embed(
        title="✦ MALWARE ANALYSIS & REVERSE ENGINEERING ✦",
        description=(
            "Not sure if a script, bot, or tool is safe? Click the button below to submit a link for inspection.\n\n"
            "**Pricing (BTC Only):**\n"
            "• **Basic Check:** `~0.00015 BTC` (~15,000 sats)\n"
            "• **Standard Check:** `~0.00030 – 0.00045 BTC`\n"
            "• **Heavy Obfuscation:** `0.00060+ BTC`\n\n"
            "*Do not run suspicious files before getting them checked.*"
        ),
        color=discord.Color.dark_theme(),
    )
    await ctx.send(embed=embed, view=RequestView())


bot.run(TOKEN)
