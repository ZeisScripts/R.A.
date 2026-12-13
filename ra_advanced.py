from __future__ import annotations

import asyncio
import csv
import hmac
import hashlib
import io
import json
import logging
import math
import os
import re
import secrets
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit
from uuid import uuid4

import discord
from PIL import Image, ImageDraw, ImageFont
from discord.ext import commands, tasks
from electrum_rpc import ElectrumError, ElectrumRPC

OWNER_ID = int(os.getenv("OWNER_ID", "0") or "0")
LOG_CHANNEL_ID = int(os.getenv("LOG_CHANNEL_ID", "0") or "0")
STAFF_ROLE_ID = int(os.getenv("RA_STAFF_ROLE_ID", "0") or "0")
TICKET_CATEGORY_ID = int(os.getenv("RA_TICKET_CATEGORY_ID", "0") or "0")
TICKET_PANEL_CHANNEL_ID = int(os.getenv("RA_TICKET_PANEL_CHANNEL_ID", "1581544292860690632") or "0")
UNVERIFIED_ROLE_ID = int(os.getenv("RA_UNVERIFIED_ROLE_ID", "1580955670780444824") or "0")
VERIFIED_ROLE_ID = int(os.getenv("RA_VERIFIED_ROLE_ID", "1580955898724225064") or "0")
VERIFICATION_MEMBER_ROLE_ID = int(os.getenv("RA_VERIFICATION_MEMBER_ROLE_ID", "1580955998041153587") or "0")
AFK_PANEL_CHANNEL_ID = int(os.getenv("RA_AFK_PANEL_CHANNEL_ID", "1580583137254187190") or "0")
AFK_REQUIRED_CONFIRMATIONS = int(os.getenv("RA_AFK_REQUIRED_CONFIRMATIONS", "1") or "1")
if not 1 <= AFK_REQUIRED_CONFIRMATIONS <= 12:
    raise RuntimeError("RA_AFK_REQUIRED_CONFIRMATIONS must be from 1 to 12.")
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


CAPTCHA_CHARACTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CAPTCHA_LIFETIME_SECONDS = 300
CAPTCHA_MAX_ATTEMPTS = 5
CAPTCHA_LOCKOUT_SECONDS = 300


def generate_captcha_code(length: int = 6) -> str:
    return "".join(secrets.choice(CAPTCHA_CHARACTERS) for _ in range(length))


def generate_captcha_image(code: str) -> bytes:
    """Render a distorted, noisy CAPTCHA image as PNG bytes."""
    image = Image.new("RGB", (380, 150), (18, 26, 42))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((4, 4, 375, 145), radius=18, outline=(91, 104, 132), width=2)

    # Background texture and crossing curves make simple OCR less reliable while
    # keeping the short code readable for a person.
    for _ in range(360):
        x = secrets.randbelow(380)
        y = secrets.randbelow(150)
        shade = secrets.randbelow(65) + 35
        draw.ellipse((x, y, x + 2, y + 2), fill=(shade, shade, min(255, shade + 28)))
    for _ in range(7):
        points = []
        for x in range(-20, 410, 20):
            y = secrets.randbelow(100) + 25 + int(12 * math.sin((x / 35) + secrets.randbelow(20) / 10))
            points.append((x, y))
        draw.line(points, fill=(secrets.randbelow(80) + 55, 85, 145), width=secrets.randbelow(3) + 1)

    font = ImageFont.load_default(size=57)
    for index, character in enumerate(code):
        width = 64
        layer = Image.new("RGBA", (width, 82), (0, 0, 0, 0))
        layer_draw = ImageDraw.Draw(layer)
        layer_draw.text((8, 3), character, font=font, fill=(245, 248, 255, 255), stroke_width=1,
                        stroke_fill=(10, 15, 25, 255))
        layer = layer.rotate(secrets.randbelow(31) - 15, resample=Image.Resampling.BICUBIC, expand=False)
        image.paste(layer, (18 + index * 57, 34 + secrets.randbelow(15)), layer)

    output = io.BytesIO()
    image.save(output, format="PNG", optimize=True)
    return output.getvalue()


def serialize_role_overwrite(channel: discord.abc.GuildChannel, role: discord.Role) -> dict[str, int] | None:
    for target, overwrite in channel.overwrites.items():
        if isinstance(target, discord.Role) and target.id == role.id:
            allow, deny = overwrite.pair()
            return {"allow": allow.value, "deny": deny.value}
    return None


def deserialize_role_overwrite(value: dict[str, Any] | None) -> discord.PermissionOverwrite | None:
    if value is None:
        return None
    allow = discord.Permissions(int(value["allow"]))
    deny = discord.Permissions(int(value["deny"]))
    return discord.PermissionOverwrite.from_pair(allow, deny)


_BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_BECH32_ALPHABET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_BECH32_GENERATORS = (0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)


def bitcoin_panel_slug(name: str) -> str:
    """Return a stable, command-safe key for a named Bitcoin panel."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")[:40].rstrip("-")
    if not slug:
        raise ValueError("Panel name must contain at least one letter or number.")
    return slug


def _base58_address_is_valid(address: str) -> bool:
    if not 26 <= len(address) <= 35 or any(char not in _BASE58_ALPHABET for char in address):
        return False
    number = 0
    for char in address:
        number = number * 58 + _BASE58_ALPHABET.index(char)
    body = number.to_bytes((number.bit_length() + 7) // 8, "big") if number else b""
    body = b"\x00" * (len(address) - len(address.lstrip("1"))) + body
    if len(body) != 25 or body[0] not in {0x00, 0x05}:
        return False
    checksum = hashlib.sha256(hashlib.sha256(body[:-4]).digest()).digest()[:4]
    return checksum == body[-4:]


def _bech32_polymod(values: list[int]) -> int:
    checksum = 1
    for value in values:
        top = checksum >> 25
        checksum = ((checksum & 0x1FFFFFF) << 5) ^ value
        for index, generator in enumerate(_BECH32_GENERATORS):
            if (top >> index) & 1:
                checksum ^= generator
    return checksum


def _convert_bits(data: list[int], from_bits: int, to_bits: int) -> bytes | None:
    accumulator = 0
    bit_count = 0
    result = bytearray()
    max_value = (1 << to_bits) - 1
    for value in data:
        if value < 0 or value >> from_bits:
            return None
        accumulator = (accumulator << from_bits) | value
        bit_count += from_bits
        while bit_count >= to_bits:
            bit_count -= to_bits
            result.append((accumulator >> bit_count) & max_value)
    if bit_count >= from_bits or ((accumulator << (to_bits - bit_count)) & max_value):
        return None
    return bytes(result)


def _bech32_address_is_valid(address: str) -> bool:
    if not 8 <= len(address) <= 90 or (address.lower() != address and address.upper() != address):
        return False
    value = address.lower()
    separator = value.rfind("1")
    if separator < 1 or separator + 7 > len(value) or value[:separator] != "bc":
        return False
    try:
        data = [_BECH32_ALPHABET.index(char) for char in value[separator + 1:]]
    except ValueError:
        return False
    hrp = value[:separator]
    expanded_hrp = [ord(char) >> 5 for char in hrp] + [0] + [ord(char) & 31 for char in hrp]
    polymod = _bech32_polymod(expanded_hrp + data)
    payload = data[:-6]
    if not payload or payload[0] > 16:
        return False
    witness_version = payload[0]
    expected_polymod = 1 if witness_version == 0 else 0x2BC830A3
    if polymod != expected_polymod:
        return False
    program = _convert_bits(payload[1:], 5, 8)
    if program is None or not 2 <= len(program) <= 40:
        return False
    if witness_version == 0 and len(program) not in {20, 32}:
        return False
    return True


def validate_bitcoin_address(address: str) -> str:
    """Validate a mainnet Base58Check or Bech32/Bech32m Bitcoin address."""
    candidate = address.strip()
    if _base58_address_is_valid(candidate):
        return candidate
    if _bech32_address_is_valid(candidate):
        return candidate.lower()
    raise ValueError("Enter a valid Bitcoin mainnet address or a safe Bitcoin URI.")


def normalize_bitcoin_uri(value: str) -> str:
    """Validate a BIP21 URI and keep only known, non-redirecting fields."""
    parsed = urlsplit(value)
    if parsed.scheme.lower() != "bitcoin" or parsed.netloc or parsed.fragment or not parsed.path:
        raise ValueError("The Bitcoin URI must use bitcoin:<address> with no host or fragment.")
    address = validate_bitcoin_address(parsed.path)
    if re.search(r"%(?![0-9a-fA-F]{2})", parsed.query):
        raise ValueError("The Bitcoin URI contains invalid percent encoding.")
    try:
        pairs = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=bool(parsed.query), max_num_fields=4)
    except ValueError as exc:
        raise ValueError("The Bitcoin URI has an invalid query string.") from exc
    allowed = {"amount", "label", "message"}
    seen: set[str] = set()
    normalized: list[tuple[str, str]] = []
    for key, item in pairs:
        if key not in allowed or key in seen:
            raise ValueError("The Bitcoin URI may only contain one each of amount, label, and message.")
        seen.add(key)
        if any(ord(char) < 32 or ord(char) == 127 for char in item):
            raise ValueError("The Bitcoin URI query contains control characters.")
        if key == "amount":
            if not re.fullmatch(r"(?:0|[1-9]\d{0,7})(?:\.\d{1,8})?", item):
                raise ValueError("The Bitcoin amount must be a decimal value with up to 8 places.")
            if float(item) <= 0 or float(item) > 21_000_000:
                raise ValueError("The Bitcoin amount must be greater than 0 and at most 21,000,000 BTC.")
        elif len(item) > 120:
            raise ValueError(f"The Bitcoin URI {key} value must be 120 characters or fewer.")
        normalized.append((key, item))
    query = urlencode(normalized, doseq=True, quote_via=quote)
    return f"bitcoin:{address}" + (f"?{query}" if query else "")


def validate_payment_target(value: str) -> tuple[str, str]:
    """Return (target, kind), accepting only HTTPS links or Bitcoin addresses/URIs."""
    candidate = value.strip()
    if not candidate or len(candidate) > 512:
        raise ValueError("Enter an HTTPS payment URL or a Bitcoin mainnet address/URI (maximum 512 characters).")
    if any(ord(char) < 32 or ord(char) == 127 or char.isspace() for char in candidate) or "\\" in candidate:
        raise ValueError("The payment target cannot contain whitespace, control characters, or backslashes.")
    parsed = urlsplit(candidate)
    scheme = parsed.scheme.lower()
    if scheme == "bitcoin":
        return normalize_bitcoin_uri(candidate), "bitcoin_uri"
    if scheme:
        if scheme != "https":
            raise ValueError("Payment links must use HTTPS. Other URL schemes are not allowed.")
        if not parsed.hostname or parsed.username is not None or parsed.password is not None:
            raise ValueError("Enter a valid HTTPS payment URL without embedded credentials.")
        try:
            parsed.port
        except ValueError as exc:
            raise ValueError("The HTTPS payment URL contains an invalid port.") from exc
        return candidate, "https_url"
    address = validate_bitcoin_address(candidate)
    return f"bitcoin:{address}", "bitcoin_uri"


AFK_DURATION_OPTIONS = (
    ("7-day", "7 days"),
    ("30-day", "30 days"),
    ("90-day", "90 days"),
    ("lifetime", "Lifetime"),
)
AFK_TIER_OPTIONS = (
    ("standard", "Standard"),
    ("plus", "Plus"),
    ("premium", "Premium"),
)
AFK_PAYMENT_URIS: dict[tuple[str, str], str] = {
    ("7-day", "standard"): "bitcoin:bc1qt675mt8sq6ndyepf643tl27928cpz9z5ge33sw?amount=0.00005241",
    ("7-day", "plus"): "bitcoin:bc1q930c20s9vud6zma2l37v355s6ys2mwu2gw3e55?amount=0.00009434",
    ("7-day", "premium"): "bitcoin:bc1q2v6qvj3vg57dhmxlzhklpzlz0cfuwc4tevqdvt?amount=0.00014654",
    ("30-day", "standard"): "bitcoin:bc1quumgg5zpvqs4sgrkevfp4y5hc5z8wq26kjdtxv?amount=0.00012558",
    ("30-day", "plus"): "bitcoin:bc1q8y9wd7q6erkla37qwqumq0gwpzwkwnj9lee5yc?amount=0.00020944",
    ("30-day", "premium"): "bitcoin:bc1qaldckdy0ap7xf55vpp05xuha5urtesg4qqfhcz?amount=0.00031452",
    ("90-day", "standard"): "bitcoin:bc1qxtqvfgxfglrpmxzzwp3c9p7q7c73clnlncgqw6?amount=0.00025157",
    ("90-day", "plus"): "bitcoin:bc1qmuhervxsguhxldra78fvptlpjz2jp422xa76zy?amount=0.00037747",
    ("90-day", "premium"): "bitcoin:bc1qy4dlkk4dk70dalykupwqt6cw0ggfsw0kvy0cyc?amount=0.00052435",
    ("lifetime", "standard"): "bitcoin:bc1qsnqqw8zarsaztctuvw88gjxq27vflwre952y3u?amount=0.00037747",
    ("lifetime", "plus"): "bitcoin:bc1qdzn4d6v8ppsrxdug50xwmuuyu757v0me9jzzqz?amount=0.00052435",
    ("lifetime", "premium"): "bitcoin:bc1qflse3p7e7aqgnn5sjue9v6rkp8fkfhaagemkaa?amount=0.00062899",
}


def afk_payment_details(duration: str, tier: str) -> tuple[str, str, str]:
    """Return a validated Bitcoin URI, address, and exact BTC amount for a plan."""
    try:
        uri = normalize_bitcoin_uri(AFK_PAYMENT_URIS[(duration, tier)])
    except KeyError as exc:
        raise ValueError("Choose one of the listed durations and tiers.") from exc
    parsed = urlsplit(uri)
    amount = dict(parse_qsl(parsed.query)).get("amount")
    if amount is None:
        raise ValueError("This payment plan has no configured amount.")
    return uri, parsed.path, amount


def afk_amount_satoshis(duration: str, tier: str) -> int:
    _, _, amount = afk_payment_details(duration, tier)
    try:
        value = Decimal(amount)
    except InvalidOperation as exc:
        raise ValueError("The configured AFK amount is invalid.") from exc
    satoshis = value * Decimal(100_000_000)
    if not satoshis.is_finite() or satoshis != satoshis.to_integral_value():
        raise ValueError("The configured AFK amount must use up to 8 decimal places.")
    return int(satoshis)


class AdvancedStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = asyncio.Lock()
        self.data: dict[str, Any] = {
            "events": [], "exemptions": {}, "auto_lockdown": {}, "trusted_bots": {},
            "known_webhooks": {}, "staff_notes": {}, "staff_submissions": [],
            "tickets": {}, "autoreplies": {}, "scheduled_messages": [], "polls": [],
            "decoy_invites": {}, "staff_duty": {}, "case_reviews": {}, "bitcoin_panels": {},
            "verification": {}, "afk_panels": {}, "afk_orders": {}, "afk_next_index": 0,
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
            existing_indexes = [
                int(order["address_index"])
                for order in self.data["afk_orders"].values()
                if isinstance(order, dict)
                and str(order.get("address_index", "")).isdigit()
                and 0 <= int(order["address_index"]) < 0x80000000
            ]
            if existing_indexes:
                self.data["afk_next_index"] = max(
                    0,
                    int(self.data["afk_next_index"]),
                    max(existing_indexes) + 1,
                )
            else:
                self.data["afk_next_index"] = max(0, int(self.data["afk_next_index"]))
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
        await interaction.response.defer(ephemeral=True, thinking=True)
        me = guild.me
        if me is None or not me.guild_permissions.manage_channels:
            await interaction.followup.send("R.A. needs Manage Channels to create private tickets.", ephemeral=True)
            return
        if not STAFF_ROLE_ID:
            await interaction.followup.send("Tickets are not configured: set `RA_STAFF_ROLE_ID` to the server staff role.", ephemeral=True)
            return
        staff_role = guild.get_role(STAFF_ROLE_ID)
        if staff_role is None:
            await interaction.followup.send("Tickets are not configured: `RA_STAFF_ROLE_ID` is not a role in this server.", ephemeral=True)
            return
        overwrites: dict[Any, discord.PermissionOverwrite] = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True,
                                                          attach_files=True, embed_links=True),
            me: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True,
                                            manage_channels=True),
        }
        overwrites[staff_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True,
                                                             attach_files=True, embed_links=True)
        category = guild.get_channel(TICKET_CATEGORY_ID) if TICKET_CATEGORY_ID else None
        if category is not None and not isinstance(category, discord.CategoryChannel):
            await interaction.followup.send("Tickets are not configured: `RA_TICKET_CATEGORY_ID` must point to a category channel.", ephemeral=True)
            return
        safe_name = re.sub(r"[^a-z0-9-]", "-", interaction.user.name.lower())[:30].strip("-") or "member"
        lock = self.cog.ticket_locks[key]
        async with lock:
            existing_id = self.cog.store.data["tickets"].get(key)
            existing = None
            if existing_id is not None:
                try:
                    existing_id = int(existing_id)
                except (TypeError, ValueError):
                    self.cog.store.data["tickets"].pop(key, None)
                    existing_id = None
                if existing_id is not None:
                    existing = guild.get_channel(existing_id)
                if existing_id is not None and existing is None:
                    try:
                        existing = await guild.fetch_channel(existing_id)
                    except discord.NotFound:
                        self.cog.store.data["tickets"].pop(key, None)
                    except (discord.Forbidden, discord.HTTPException):
                        await interaction.followup.send("I could not verify your saved ticket. Please ask the server owner to check the bot logs.", ephemeral=True)
                        return
                if isinstance(existing, discord.TextChannel):
                    await interaction.followup.send(f"You already have an open ticket: {existing.mention}", ephemeral=True)
                    return
                if existing is not None:
                    self.cog.store.data["tickets"].pop(key, None)
            try:
                channel = await guild.create_text_channel(
                    name=f"ticket-{safe_name}", category=category, overwrites=overwrites,
                    topic=f"R.A. support ticket | opener={interaction.user.id}",
                    reason=f"Support ticket opened by {interaction.user} ({interaction.user.id})",
                )
            except discord.Forbidden:
                await interaction.followup.send("I could not create the ticket. Check Manage Channels and the bot's channel permissions.", ephemeral=True)
                return
            except discord.HTTPException:
                log.exception("Discord could not create ticket channel for %s", key)
                await interaction.followup.send("Discord could not create that ticket. Please try again later.", ephemeral=True)
                return
            self.cog.store.data["tickets"][key] = channel.id
            try:
                await self.cog.store.save()
            except OSError:
                self.cog.store.data["tickets"].pop(key, None)
                cleaned_up = True
                try:
                    await channel.delete(reason="R.A. could not persist the new ticket record")
                except discord.HTTPException:
                    cleaned_up = False
                    log.exception("Could not clean up unpersisted ticket channel %s", channel.id)
                log.exception("Could not save ticket state for %s", key)
                message = ("R.A. could not save ticket state, and removed the untracked channel. Check the bot's data file permissions."
                           if cleaned_up else "R.A. could not save ticket state or remove the untracked channel. Please notify the server owner so they can remove it.")
                await interaction.followup.send(message, ephemeral=True)
                return
            try:
                await channel.send(
                    f"Welcome {interaction.user.mention}! Please describe what you need help with.\n"
                    "A staff member will reply here. Do not share passwords or private authentication codes.",
                    view=TicketCloseView(self.cog),
                    allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
                )
            except discord.HTTPException:
                log.exception("Ticket %s was created but its welcome message could not be sent", channel.id)
                await interaction.followup.send(f"Your private ticket was created: {channel.mention}. The welcome message failed to send; please notify staff if the channel looks empty.", ephemeral=True)
                return
            await interaction.followup.send(f"Your private ticket is ready: {channel.mention}", ephemeral=True)


class TicketCloseView(discord.ui.View):
    def __init__(self, cog: "RAAdvanced") -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Close ticket", style=discord.ButtonStyle.danger, emoji="🔒", custom_id="ra:ticket:close")
    async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not isinstance(interaction.channel, discord.TextChannel) or interaction.guild is None:
            await interaction.response.send_message("This is not a ticket channel.", ephemeral=True)
            return
        ticket = self.cog.find_ticket(interaction.guild.id, interaction.channel.id)
        if ticket is None:
            await interaction.response.send_message("This channel is not a tracked R.A. ticket.", ephemeral=True)
            return
        if not self.cog.can_close_ticket(interaction.user, interaction.guild, ticket[1]):
            await interaction.response.send_message("Only the ticket opener or configured staff can close this ticket.", ephemeral=True)
            return
        await interaction.response.send_message(
            "Close this ticket? R.A. will save a transcript to the configured log channel before deleting it.",
            ephemeral=True,
            view=TicketCloseConfirmationView(self.cog, interaction.channel.id, interaction.user.id),
        )


class TicketCloseConfirmationView(discord.ui.View):
    def __init__(self, cog: "RAAdvanced", channel_id: int, requester_id: int, *, timeout: float = 120) -> None:
        super().__init__(timeout=timeout)
        self.cog = cog
        self.channel_id = channel_id
        self.requester_id = requester_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message("Only the person who requested this close can confirm it.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Confirm close", style=discord.ButtonStyle.danger, emoji="🗑️")
    async def confirm_close(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        guild = interaction.guild
        channel = guild.get_channel(self.channel_id) if guild else None
        if guild is None or not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message("The ticket channel is no longer available.", ephemeral=True)
            return
        ticket = self.cog.find_ticket(guild.id, channel.id)
        if ticket is None or not self.cog.can_close_ticket(interaction.user, guild, ticket[1]):
            await interaction.response.send_message("You are not allowed to close this ticket, or it is already closed.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        result = await self.cog.close_ticket_with_transcript(channel, interaction.user)
        await interaction.followup.send(result, ephemeral=True)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_close(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(content="Ticket close cancelled.", view=None)


class BitcoinSetupView(discord.ui.View):
    def __init__(self, cog: "RAAdvanced") -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Configure Bitcoin panel", style=discord.ButtonStyle.primary, custom_id="ra:bitcoin:setup")
    async def configure(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.user.id != OWNER_ID:
            await interaction.response.send_message("Only the configured bot owner can configure payment panels.", ephemeral=True)
            return
        if interaction.guild is None:
            await interaction.response.send_message("Use this workflow in a server.", ephemeral=True)
            return
        await interaction.response.send_modal(BitcoinPanelModal(self.cog))


class BitcoinEditView(discord.ui.View):
    def __init__(self, cog: "RAAdvanced", guild_id: int, panel_key: str) -> None:
        super().__init__(timeout=180)
        self.cog = cog
        self.guild_id = guild_id
        self.panel_key = panel_key

    @discord.ui.button(label="Open edit form", style=discord.ButtonStyle.primary, emoji="✏️")
    async def edit(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.user.id != OWNER_ID:
            await interaction.response.send_message("Only the configured bot owner can edit payment panels.", ephemeral=True)
            return
        if interaction.guild is None or interaction.guild.id != self.guild_id:
            await interaction.response.send_message("Run the edit command in the panel's server.", ephemeral=True)
            return
        record = self.cog.store.data["bitcoin_panels"].get(self.panel_key)
        if not isinstance(record, dict):
            await interaction.response.send_message("That saved Bitcoin panel no longer exists.", ephemeral=True)
            return
        await interaction.response.send_modal(BitcoinPanelModal(self.cog, panel_key=self.panel_key, record=record))


class BitcoinPanelModal(discord.ui.Modal):
    def __init__(self, cog: "RAAdvanced", *, panel_key: str | None = None,
                 record: dict[str, Any] | None = None) -> None:
        super().__init__(title="Edit Bitcoin payment panel" if record else "Create Bitcoin payment panel", timeout=300)
        self.cog = cog
        self.panel_key = panel_key
        self.original_record = record
        saved = record or {}
        default = lambda key, limit: str(saved.get(key, ""))[:limit]
        self.panel_name_input = discord.ui.TextInput(
            label="Unique panel name", placeholder="For example: Monthly Support", max_length=50,
            default=default("name", 50), required=True,
        )
        self.target_input = discord.ui.TextInput(
            label="HTTPS payment URL or Bitcoin address/URI", placeholder="https://… or a Bitcoin mainnet address",
            max_length=512, default=default("target", 512), required=True,
        )
        self.price_input = discord.ui.TextInput(
            label="Display price text", placeholder="For example: 0.001 BTC or €25", max_length=100,
            default=default("price_text", 100), required=True,
        )
        self.title_input = discord.ui.TextInput(
            label="Optional panel title", placeholder="Leave blank to use the panel name", max_length=100,
            default=default("title", 100), required=False,
        )
        self.description_input = discord.ui.TextInput(
            label="Optional panel description", placeholder="Short information shown in the embed", max_length=1000,
            style=discord.TextStyle.paragraph, default=default("description", 1000), required=False,
        )
        for item in (self.panel_name_input, self.target_input, self.price_input, self.title_input, self.description_input):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != OWNER_ID:
            await interaction.response.send_message("Only the configured bot owner can save payment panels.", ephemeral=True)
            return
        if interaction.guild is None or not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.send_message("Create or edit Bitcoin panels from a server text channel.", ephemeral=True)
            return
        panel_name = str(self.panel_name_input.value).strip()
        price_text = str(self.price_input.value).strip()
        if not panel_name or not price_text:
            await interaction.response.send_message("Panel name and display price are required.", ephemeral=True)
            return
        try:
            slug = bitcoin_panel_slug(panel_name)
            target, target_kind = validate_payment_target(str(self.target_input.value))
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        if len(target) > 512:
            await interaction.response.send_message("The normalized Bitcoin URI is too long; shorten the URI labels or message.", ephemeral=True)
            return
        title = str(self.title_input.value).strip()[:100]
        description = str(self.description_input.value).strip()[:1000]
        await interaction.response.defer(ephemeral=True, thinking=True)
        result = await self.cog.save_bitcoin_panel(
            interaction, panel_key=self.panel_key, panel_name=panel_name, slug=slug,
            target=target, target_kind=target_kind, price_text=price_text,
            title=title, description=description,
        )
        await interaction.followup.send(result, ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.error(
            "Unhandled exception while submitting a Bitcoin panel modal",
            exc_info=(type(error), error, error.__traceback__),
        )
        message = "R.A. hit an error while handling the Bitcoin panel form. The traceback is in the bot logs."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            log.exception("Could not report Bitcoin modal failure to the owner")


class BitcoinAddressBuyView(discord.ui.View):
    def __init__(self, cog: "RAAdvanced") -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Buy", style=discord.ButtonStyle.primary, custom_id="ra:bitcoin:buy")
    async def buy(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild is None or interaction.message is None:
            await interaction.response.send_message("Use this Bitcoin panel inside its server.", ephemeral=True)
            return
        record = next((panel for panel in self.cog.store.data["bitcoin_panels"].values()
                       if isinstance(panel, dict)
                       and _matches_bitcoin_panel_message(panel, interaction.guild.id, interaction.message.id)), None)
        if not isinstance(record, dict) or record.get("target_kind") != "bitcoin_uri":
            await interaction.response.send_message("This Bitcoin panel is no longer available. Ask the server owner to refresh it.", ephemeral=True)
            return
        try:
            uri = normalize_bitcoin_uri(str(record.get("target", "")))
        except ValueError:
            await interaction.response.send_message("This Bitcoin panel has an invalid saved payment URI. Ask the server owner to edit it.", ephemeral=True)
            return
        await interaction.response.send_message(
            f"Copy this Bitcoin payment URI into your wallet/provider:\n`{uri}`\n"
            "Wallet/provider handling depends on your device. If it does not open automatically, copy the URI into your wallet.",
            ephemeral=True,
        )


class BitcoinLinkBuyView(discord.ui.View):
    def __init__(self, url: str) -> None:
        super().__init__(timeout=None)
        self.add_item(discord.ui.Button(label="Buy", style=discord.ButtonStyle.link, url=url))


def build_afk_panel_embed() -> discord.Embed:
    embed = discord.Embed(
        title="Bitcoin Access",
        description=(
            "Choose the access duration and tier that fit you. Your payment details are shown privately "
            "after you select both options."
        ),
        color=GREEN,
    )
    embed.add_field(name="◷  Duration", value="7 days  •  30 days  •  90 days  •  Lifetime", inline=False)
    embed.add_field(name="◆  Tier", value="Standard  •  Plus  •  Premium", inline=False)
    embed.add_field(name="How it works", value="Press **Choose your plan**, then make one selection in each menu.", inline=False)
    return embed


def build_afk_selection_embed(duration: str | None = None, tier: str | None = None) -> discord.Embed:
    duration_labels = dict(AFK_DURATION_OPTIONS)
    tier_labels = dict(AFK_TIER_OPTIONS)
    embed = discord.Embed(
        title="Choose your AFK plan",
        description="Select one duration and one tier. Your matching Bitcoin address appears when both are selected.",
        color=GREEN,
    )
    embed.add_field(name="Duration", value=duration_labels.get(duration, "Choose below"), inline=True)
    embed.add_field(name="Tier", value=tier_labels.get(tier, "Choose below"), inline=True)
    return embed


def build_afk_payment_embed(
    duration: str,
    tier: str,
    *,
    payment_uri: str | None = None,
    tracked: bool = False,
) -> discord.Embed:
    default_uri, default_address, amount = afk_payment_details(duration, tier)
    uri = payment_uri or default_uri
    address = urlsplit(uri).path if payment_uri else default_address
    if payment_uri:
        uri = normalize_bitcoin_uri(payment_uri)
    duration_label = dict(AFK_DURATION_OPTIONS)[duration]
    tier_label = dict(AFK_TIER_OPTIONS)[tier]
    payment_note = (
        f"This is a unique checkout address. R.A. monitors the Bitcoin network and issues your SUNSET key after "
        f"{AFK_REQUIRED_CONFIRMATIONS} confirmation(s). Key delivery is sent to your Discord DMs."
        if tracked
        else "Wallet/provider handling depends on your device. This panel displays payment details; it does not detect payments or activate, renew, or expire access automatically."
    )
    embed = discord.Embed(
        title="Your AFK payment details",
        description="Send the exact amount below to the Bitcoin address. These details are only visible to you.",
        color=GREEN,
    )
    embed.add_field(name="Plan", value=f"{tier_label} • {duration_label}", inline=True)
    embed.add_field(name="Amount", value=f"`{amount} BTC`", inline=True)
    embed.add_field(name="Bitcoin address", value=f"```text\n{address}\n```", inline=False)
    embed.add_field(name="Bitcoin payment URI", value=f"```text\n{uri}\n```", inline=False)
    embed.add_field(
        name="Payment note",
        value=payment_note,
        inline=False,
    )
    return embed


class AFKPanelView(discord.ui.View):
    def __init__(self, cog: "RAAdvanced") -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Choose your plan", style=discord.ButtonStyle.success, custom_id="ra:afk:choose")
    async def choose_plan(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        guild = interaction.guild
        message = interaction.message
        panel = self.cog.store.data["afk_panels"].get(str(guild.id)) if guild else None
        if guild is None or message is None or not isinstance(panel, dict) or int(panel.get("message_id", 0)) != message.id:
            await interaction.response.send_message("This Bitcoin panel is no longer active. Ask the server owner to run `!bitcoin_panel` again.", ephemeral=True)
            return
        await interaction.response.send_message(
            embed=build_afk_selection_embed(),
            view=AFKSelectionView(self.cog, guild.id, interaction.user.id),
            ephemeral=True,
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        log.error("Unhandled AFK panel interaction", exc_info=(type(error), error, error.__traceback__))
        try:
            if interaction.response.is_done():
                await interaction.followup.send("The AFK plan menu could not be opened. Please try again later.", ephemeral=True)
            else:
                await interaction.response.send_message("The AFK plan menu could not be opened. Please try again later.", ephemeral=True)
        except discord.HTTPException:
            log.exception("Could not report AFK panel interaction failure")


class AFKSelectionView(discord.ui.View):
    def __init__(self, cog: "RAAdvanced", guild_id: int, user_id: int, *, timeout: float = 600) -> None:
        super().__init__(timeout=timeout)
        self.cog = cog
        self.guild_id = guild_id
        self.user_id = user_id
        self.duration: str | None = None
        self.tier: str | None = None
        self.payment_started = False
        self.payment_lock = asyncio.Lock()

        self.duration_select = discord.ui.Select(
            placeholder="Choose a duration",
            options=[discord.SelectOption(label=label, value=value) for value, label in AFK_DURATION_OPTIONS],
            min_values=1,
            max_values=1,
        )
        self.duration_select.callback = self.choose_duration  # type: ignore[assignment]
        self.tier_select = discord.ui.Select(
            placeholder="Choose a tier",
            options=[discord.SelectOption(label=label, value=value) for value, label in AFK_TIER_OPTIONS],
            min_values=1,
            max_values=1,
        )
        self.tier_select.callback = self.choose_tier  # type: ignore[assignment]
        self.add_item(self.duration_select)
        self.add_item(self.tier_select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id or interaction.guild_id != self.guild_id:
            await interaction.response.send_message("This plan menu belongs to another member.", ephemeral=True)
            return False
        return True

    async def choose_duration(self, interaction: discord.Interaction) -> None:
        self.duration = self.duration_select.values[0]
        await self.update_selection(interaction)

    async def choose_tier(self, interaction: discord.Interaction) -> None:
        self.tier = self.tier_select.values[0]
        await self.update_selection(interaction)

    async def update_selection(self, interaction: discord.Interaction) -> None:
        if self.duration and self.tier:
            async with self.payment_lock:
                if self.payment_started:
                    await interaction.response.send_message("This checkout is already being prepared.", ephemeral=True)
                    return
                self.payment_started = True
                for item in self.children:
                    item.disabled = True
                await interaction.response.defer()
                try:
                    payment_uri = None
                    tracked = False
                    if self.cog.electrum is not None:
                        order = await self.cog.create_afk_payment_order(
                            self.guild_id,
                            self.user_id,
                            self.duration,
                            self.tier,
                        )
                        payment_uri = order["payment_uri"]
                        tracked = True
                    embed = build_afk_payment_embed(
                        self.duration,
                        self.tier,
                        payment_uri=payment_uri,
                        tracked=tracked,
                    )
                except (ElectrumError, ValueError, OSError, RuntimeError):
                    log.exception("Could not prepare AFK Bitcoin checkout for member %s", self.user_id)
                    await interaction.edit_original_response(
                        content="R.A. could not prepare this checkout. Please try again later or contact the server owner.",
                        embed=None,
                        view=None,
                    )
                    return
                await interaction.edit_original_response(content=None, embed=embed, view=None)
            return
        await interaction.response.edit_message(
            content=None,
            embed=build_afk_selection_embed(self.duration, self.tier),
            view=self,
        )


class VerificationPanelView(discord.ui.View):
    def __init__(self, cog: "RAAdvanced") -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Verify", style=discord.ButtonStyle.success, emoji="✅", custom_id="ra:verification:begin")
    async def verify(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog.begin_verification(interaction)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        log.error("Unhandled verification panel interaction", exc_info=(type(error), error, error.__traceback__))
        try:
            if interaction.response.is_done():
                await interaction.followup.send("Verification could not start. Ask the server owner to check the bot logs.", ephemeral=True)
            else:
                await interaction.response.send_message("Verification could not start. Ask the server owner to check the bot logs.", ephemeral=True)
        except discord.HTTPException:
            log.exception("Could not report verification panel interaction failure")


class CaptchaEntryView(discord.ui.View):
    def __init__(self, cog: "RAAdvanced", guild_id: int, user_id: int) -> None:
        super().__init__(timeout=CAPTCHA_LIFETIME_SECONDS)
        self.cog = cog
        self.guild_id = guild_id
        self.user_id = user_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id or interaction.guild_id != self.guild_id:
            await interaction.response.send_message("This CAPTCHA belongs to another member.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Enter code", style=discord.ButtonStyle.primary)
    async def enter_code(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        challenge = self.cog.captcha_challenges.get(f"{self.guild_id}:{self.user_id}")
        if not challenge or challenge["expires_at"] <= time.monotonic():
            self.cog.captcha_challenges.pop(f"{self.guild_id}:{self.user_id}", None)
            await interaction.response.send_message("That CAPTCHA expired. Click Verify again to get a new one.", ephemeral=True)
            return
        await interaction.response.send_modal(VerificationCaptchaModal(self.cog, self.guild_id, self.user_id))


class VerificationCaptchaModal(discord.ui.Modal):
    def __init__(self, cog: "RAAdvanced", guild_id: int, user_id: int) -> None:
        super().__init__(title="Complete verification", timeout=CAPTCHA_LIFETIME_SECONDS)
        self.cog = cog
        self.guild_id = guild_id
        self.user_id = user_id
        self.code_input = discord.ui.TextInput(
            label="Type the six characters shown", placeholder="Letters and numbers", min_length=6,
            max_length=12, required=True,
        )
        self.add_item(self.code_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id or interaction.guild_id != self.guild_id:
            await interaction.response.send_message("This verification form belongs to another member.", ephemeral=True)
            return
        await self.cog.submit_verification(interaction, str(self.code_input.value))

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.error("Unhandled CAPTCHA submission error for %s:%s", self.guild_id, self.user_id,
                  exc_info=(type(error), error, error.__traceback__))
        message = "Verification hit an internal error. Ask the server owner to check the bot logs."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            log.exception("Could not report CAPTCHA submission failure")


def build_bitcoin_panel_embed(record: dict[str, Any]) -> discord.Embed:
    panel_name = str(record.get("name", "Bitcoin Payment"))
    title = str(record.get("title", "")).strip() or panel_name
    description = str(record.get("description", "")).strip() or "Use the button below to continue with this payment."
    embed = make_embed(title, description, AMBER)
    embed.add_field(name="Price", value=str(record.get("price_text", "—"))[:100], inline=True)
    embed.add_field(
        name="Payment",
        value="Bitcoin wallet URI" if record.get("target_kind") == "bitcoin_uri" else "Payment provider link",
        inline=True,
    )
    embed.set_footer(text=f"R.A. • {panel_name[:70]} • wallet/provider handling depends on the user's device")
    return embed


def _matches_bitcoin_panel_message(panel: dict[str, Any], guild_id: int, message_id: int) -> bool:
    try:
        return int(panel.get("guild_id", 0)) == guild_id and int(panel.get("message_id", 0)) == message_id
    except (TypeError, ValueError):
        return False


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
        self.ticket_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.ticket_close_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.bitcoin_panel_lock = asyncio.Lock()
        self.afk_panel_lock = asyncio.Lock()
        self.afk_order_lock = asyncio.Lock()
        try:
            self.electrum = ElectrumRPC.from_env()
        except (ValueError, TypeError) as exc:
            raise RuntimeError(f"Invalid Electrum configuration: {exc}") from exc
        self.afk_monitor_last_error_at = 0.0
        self.verification_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.captcha_challenges: dict[str, dict[str, Any]] = {}
        self.captcha_lockouts: dict[str, float] = {}
        self.captcha_user_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.nuke_windows: dict[tuple[int, int], deque[float]] = defaultdict(deque)
        self.voice_windows: dict[int, deque[float]] = defaultdict(deque)
        self.voice_alert_at: dict[int, float] = {}
        self.invite_uses: dict[int, dict[str, int]] = {}

    async def cog_load(self) -> None:
        self.bot.add_view(TicketPanelView(self))
        self.bot.add_view(TicketCloseView(self))
        self.bot.add_view(BitcoinSetupView(self))
        self.bot.add_view(BitcoinAddressBuyView(self))
        self.bot.add_view(AFKPanelView(self))
        self.bot.add_view(VerificationPanelView(self))
        self.bot.add_view(StaffSubmissionView(self, "report"))
        self.bot.add_view(StaffSubmissionView(self, "application"))
        self.bot.add_view(StaffDutyView(self))
        self.maintenance.start()

    def cog_unload(self) -> None:
        self.maintenance.cancel()

    def verification_config(self, guild_id: int) -> dict[str, Any] | None:
        record = self.store.data["verification"].get(str(guild_id))
        return record if isinstance(record, dict) else None

    async def restore_verification_overwrites(
        self, guild: discord.Guild, role: discord.Role, record: dict[str, Any],
    ) -> list[int]:
        failures: list[int] = []
        snapshots = record.get("original_overwrites", {})
        if not isinstance(snapshots, dict):
            return [-1]
        for raw_channel_id, original in snapshots.items():
            try:
                channel_id = int(raw_channel_id)
            except (TypeError, ValueError):
                failures.append(-1)
                continue
            channel = guild.get_channel(channel_id)
            if channel is None:
                # Deleted channels need no restoration; do not make cleanup fail.
                continue
            try:
                overwrite = deserialize_role_overwrite(original)
                await channel.set_permissions(
                    role, overwrite=overwrite,
                    reason="Restore channel permissions saved by the verification setup",
                )
            except (discord.Forbidden, discord.HTTPException, KeyError, TypeError, ValueError):
                failures.append(channel_id)
                log.exception("Could not restore verification overwrite in channel %s", channel_id)
        return failures

    async def begin_verification(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member) or interaction.message is None:
            await interaction.response.send_message("Use the Verify button in the server verification channel.", ephemeral=True)
            return
        config = self.verification_config(guild.id)
        try:
            configured_message_id = int(config.get("panel_message_id", 0)) if config else 0
            unverified_role_id = int(config["unverified_role_id"]) if config else 0
        except (KeyError, TypeError, ValueError):
            configured_message_id = 0
            unverified_role_id = 0
        if not config or config.get("status") != "active" or configured_message_id != interaction.message.id:
            await interaction.response.send_message("Verification is not currently set up here. Ask the server owner for help.", ephemeral=True)
            return
        member = interaction.user
        if not any(role.id == unverified_role_id for role in member.roles):
            await interaction.response.send_message("You are already verified or do not have the unverified role.", ephemeral=True)
            return
        key = f"{guild.id}:{member.id}"
        now = time.monotonic()
        locked_until = self.captcha_lockouts.get(key, 0.0)
        if locked_until > now:
            remaining = max(1, int(locked_until - now))
            await interaction.response.send_message(f"Too many incorrect attempts. Try again in about {remaining} seconds.", ephemeral=True)
            return
        challenge = self.captcha_challenges.get(key)
        if not challenge or challenge["expires_at"] <= now:
            challenge = {"code": generate_captcha_code(), "expires_at": now + CAPTCHA_LIFETIME_SECONDS, "attempts": 0}
            self.captcha_challenges[key] = challenge
        image_bytes = generate_captcha_image(challenge["code"])
        embed = discord.Embed(
            title="One quick check",
            description="Read the six characters in the image, then enter them below. This code expires in five minutes.",
            color=GREEN,
        )
        embed.set_image(url="attachment://verification-captcha.png")
        await interaction.response.send_message(
            embed=embed,
            file=discord.File(io.BytesIO(image_bytes), filename="verification-captcha.png"),
            view=CaptchaEntryView(self, guild.id, member.id),
            ephemeral=True,
        )

    async def submit_verification(self, interaction: discord.Interaction, submitted_code: str) -> None:
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            await interaction.response.send_message("Use this verification form in the server.", ephemeral=True)
            return
        key = f"{guild.id}:{member.id}"
        async with self.captcha_user_locks[key]:
            now = time.monotonic()
            challenge = self.captcha_challenges.get(key)
            if self.captcha_lockouts.get(key, 0.0) > now:
                await interaction.response.send_message("Too many incorrect attempts. Please wait before trying again.", ephemeral=True)
                return
            if not challenge or challenge["expires_at"] <= now:
                self.captcha_challenges.pop(key, None)
                await interaction.response.send_message("That CAPTCHA expired. Click Verify again to get a new one.", ephemeral=True)
                return
            if not hmac.compare_digest(str(challenge["code"]), submitted_code.strip().upper()):
                challenge["attempts"] += 1
                if challenge["attempts"] >= CAPTCHA_MAX_ATTEMPTS:
                    self.captcha_challenges.pop(key, None)
                    self.captcha_lockouts[key] = now + CAPTCHA_LOCKOUT_SECONDS
                    await interaction.response.send_message("That code was incorrect. Verification is paused for five minutes after five failed attempts.", ephemeral=True)
                else:
                    remaining = CAPTCHA_MAX_ATTEMPTS - challenge["attempts"]
                    await interaction.response.send_message(f"That code did not match. Check the image and try again. Attempts remaining: {remaining}.", ephemeral=True)
                return

            config = self.verification_config(guild.id)
            if not config or config.get("status") != "active":
                await interaction.response.send_message("Verification is not currently active. Ask the server owner for help.", ephemeral=True)
                return
            try:
                unverified = guild.get_role(int(config["unverified_role_id"]))
                verified_roles = [guild.get_role(int(role_id)) for role_id in config["verified_role_ids"]]
            except (KeyError, TypeError, ValueError):
                unverified = None
                verified_roles = []
            if unverified is None or not verified_roles or any(role is None for role in verified_roles):
                log.error("Verification roles are missing in guild %s", guild.id)
                await interaction.response.send_message("The verification roles are missing. Ask the server owner to check the bot setup.", ephemeral=True)
                return
            if unverified not in member.roles:
                self.captcha_challenges.pop(key, None)
                await interaction.response.send_message("You are already verified.", ephemeral=True)
                return
            me = guild.me
            if me is None or not me.guild_permissions.manage_roles or any(me.top_role <= role for role in [unverified, *verified_roles]):
                await interaction.response.send_message("The bot cannot manage the verification roles. Ask the server owner to move its highest role above them and enable Manage Roles.", ephemeral=True)
                return
            try:
                roles_to_add = [role for role in verified_roles if role not in member.roles]
                if roles_to_add:
                    await member.add_roles(*roles_to_add, reason="Completed server CAPTCHA verification")
                await member.remove_roles(unverified, reason="Completed server CAPTCHA verification")
            except discord.Forbidden:
                log.exception("Discord denied verification role update for member %s in guild %s", member.id, guild.id)
                await interaction.response.send_message("Discord could not update your roles. Ask the server owner to check the bot's role position and Manage Roles permission.", ephemeral=True)
                return
            except discord.HTTPException:
                log.exception("Verification role update failed for member %s in guild %s", member.id, guild.id)
                await interaction.response.send_message("Discord could not update your roles right now. Please try again later.", ephemeral=True)
                return
            self.captcha_challenges.pop(key, None)
            self.captcha_lockouts.pop(key, None)
            await interaction.response.send_message("Verification complete. You now have access to the server.", ephemeral=True)

    async def configure_verification(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        channel = ctx.channel
        if guild is None or not isinstance(channel, discord.TextChannel):
            await ctx.send("Run `!add_verification` in the text channel that should show the verification panel.")
            return
        if not UNVERIFIED_ROLE_ID or not VERIFIED_ROLE_ID or not VERIFICATION_MEMBER_ROLE_ID:
            await ctx.send("Verification role IDs are not configured. Check the three `RA_*ROLE_ID` settings.")
            return
        unverified = guild.get_role(UNVERIFIED_ROLE_ID)
        verified_roles = [guild.get_role(VERIFIED_ROLE_ID), guild.get_role(VERIFICATION_MEMBER_ROLE_ID)]
        if unverified is None or any(role is None for role in verified_roles):
            await ctx.send("One or more configured verification roles do not exist in this server. Check the role IDs and rerun `!add_verification`.")
            return
        if unverified in verified_roles or len({role.id for role in verified_roles if role is not None}) != 2:
            await ctx.send("The unverified role and the two verified roles must be three distinct roles.")
            return
        me = guild.me
        if me is None or not me.guild_permissions.manage_roles or not me.guild_permissions.manage_channels:
            await ctx.send("The bot needs Manage Roles and Manage Channels to configure verification.")
            return
        if any(me.top_role <= role for role in [unverified, *verified_roles]):
            await ctx.send("Move the bot's highest role above the unverified role and both verified roles, then rerun `!add_verification`.")
            return
        channel_permissions = channel.permissions_for(me)
        if not channel_permissions.view_channel or not channel_permissions.send_messages or not channel_permissions.embed_links:
            await ctx.send("The bot needs View Channel, Send Messages, and Embed Links in the selected verification channel.")
            return

        async with self.verification_locks[guild.id]:
            existing = self.verification_config(guild.id)
            if existing is not None:
                await ctx.send("Verification is already configured or needs recovery. Run `!remove_verification` before setting it up again.")
                return
            snapshots = {
                str(guild_channel.id): serialize_role_overwrite(guild_channel, unverified)
                for guild_channel in guild.channels
            }
            record: dict[str, Any] = {
                "status": "applying",
                "panel_channel_id": channel.id,
                "panel_message_id": 0,
                "unverified_role_id": unverified.id,
                "verified_role_ids": [role.id for role in verified_roles],
                "original_overwrites": snapshots,
                "created_at": utcnow().isoformat(),
            }
            self.store.data["verification"][str(guild.id)] = record
            try:
                # Save the exact original role overwrites before touching channels,
                # so a restart or partial API failure can be recovered safely.
                await self.store.save()
            except (OSError, TypeError, ValueError):
                self.store.data["verification"].pop(str(guild.id), None)
                log.exception("Could not save verification permission backups for guild %s", guild.id)
                await ctx.send("R.A. could not save verification state, so no channel permissions were changed. Check the data file and try again.")
                return

            panel_message: discord.Message | None = None
            try:
                for guild_channel in guild.channels:
                    overwrite = guild_channel.overwrites_for(unverified)
                    overwrite.view_channel = guild_channel.id == channel.id
                    if guild_channel.id == channel.id:
                        overwrite.read_message_history = True
                        overwrite.send_messages = False
                    await guild_channel.set_permissions(
                        unverified,
                        overwrite=overwrite,
                        reason="Restrict unverified members to the verification channel",
                    )
                panel = discord.Embed(
                    title="🛡️ Verify your access",
                    description=(
                        "Welcome! Complete the quick image check below to unlock the server.\n\n"
                        "Press **Verify**, enter the six characters shown, and your server roles will be updated automatically."
                    ),
                    color=GREEN,
                )
                if guild.icon:
                    panel.set_author(name=f"{guild.name} • Access Portal", icon_url=guild.icon.url)
                panel.add_field(name="①  Start", value="Press the green **Verify** button below.", inline=True)
                panel.add_field(name="②  Confirm", value="Enter the six characters shown in your private check.", inline=True)
                panel.add_field(name="③  Continue", value="Your member roles update as soon as the code is correct.", inline=True)
                panel.add_field(name="Need a hand?", value="Contact a server moderator if anything does not work.", inline=False)
                # Deliberately no branded footer on this public verification panel.
                panel_message = await channel.send(embed=panel, view=VerificationPanelView(self))
                record["panel_message_id"] = panel_message.id
                record["status"] = "active"
                await self.store.save()
            except (discord.Forbidden, discord.HTTPException, OSError, TypeError, ValueError):
                log.exception("Verification setup failed in guild %s channel %s", guild.id, channel.id)
                if panel_message is not None:
                    try:
                        await panel_message.delete()
                    except discord.HTTPException:
                        log.exception("Could not remove incomplete verification panel %s", panel_message.id)
                failures = await self.restore_verification_overwrites(guild, unverified, record)
                if failures:
                    record["status"] = "recovery_required"
                    try:
                        await self.store.save()
                    except (OSError, TypeError, ValueError):
                        log.exception("Could not persist verification recovery status for guild %s", guild.id)
                    await ctx.send("Setup failed and some channel overwrites could not be restored. Fix the bot's Manage Channels permission, then run `!remove_verification` to retry cleanup. Failed channel IDs: " + ", ".join(map(str, failures[:20])))
                else:
                    self.store.data["verification"].pop(str(guild.id), None)
                    try:
                        await self.store.save()
                    except (OSError, TypeError, ValueError):
                        log.exception("Could not clear failed verification state for guild %s", guild.id)
                    await ctx.send("Verification setup failed. The original channel permissions were restored; check the bot logs for details.")
                return
            await ctx.send(f"Verification is active. New members will only see {channel.mention} until they complete the image check. Use `!remove_verification` to restore the saved channel permissions.")

    async def remove_verification(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        if guild is None:
            await ctx.send("Run this command inside the server.")
            return
        async with self.verification_locks[guild.id]:
            record = self.verification_config(guild.id)
            if record is None:
                await ctx.send("Verification is not configured in this server.")
                return
            try:
                unverified = guild.get_role(int(record["unverified_role_id"]))
            except (KeyError, TypeError, ValueError):
                unverified = None
            if unverified is None:
                await ctx.send("The saved unverified role no longer exists. Restore its channel overwrites manually or recreate the role before retrying cleanup.")
                return
            record["status"] = "restoring"
            try:
                await self.store.save()
            except (OSError, TypeError, ValueError):
                log.exception("Could not save verification restore status for guild %s", guild.id)
                await ctx.send("R.A. could not save cleanup state, so it left channel permissions untouched.")
                return
            failures = await self.restore_verification_overwrites(guild, unverified, record)
            if failures:
                record["status"] = "recovery_required"
                try:
                    await self.store.save()
                except (OSError, TypeError, ValueError):
                    log.exception("Could not save incomplete verification cleanup for guild %s", guild.id)
                await ctx.send("Some saved channel overwrites could not be restored. Fix Manage Channels and retry `!remove_verification`. Failed channel IDs: " + ", ".join(map(str, failures[:20])))
                return
            try:
                panel_channel_id = int(record.get("panel_channel_id", 0))
                panel_id = int(record.get("panel_message_id", 0) or 0)
            except (TypeError, ValueError):
                panel_channel_id = 0
                panel_id = 0
            panel_channel = guild.get_channel(panel_channel_id)
            if isinstance(panel_channel, discord.TextChannel) and panel_id:
                try:
                    panel_message = await panel_channel.fetch_message(panel_id)
                    await panel_message.delete()
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    log.info("Verification panel %s was already unavailable during cleanup", panel_id)
            self.store.data["verification"].pop(str(guild.id), None)
            try:
                await self.store.save()
            except (OSError, TypeError, ValueError):
                self.store.data["verification"][str(guild.id)] = record
                record["status"] = "recovery_required"
                log.exception("Could not save completed verification cleanup for guild %s", guild.id)
                await ctx.send("Channel permissions were restored, but the cleanup state could not be saved. Check the data file, then rerun `!remove_verification`.")
                return
            await ctx.send("Verification has been removed and the saved channel permissions were restored.")

    async def setup_afk_panel(self, ctx: commands.Context) -> None:
        async with self.afk_panel_lock:
            await self._setup_afk_panel_locked(ctx)

    async def _setup_afk_panel_locked(self, ctx: commands.Context) -> None:
        if ctx.guild is None:
            await ctx.send("Run `!bitcoin_panel` inside the server that owns the Bitcoin panel channel.")
            return
        if not AFK_PANEL_CHANNEL_ID:
            await ctx.send("The Bitcoin panel channel is not configured. Set `RA_AFK_PANEL_CHANNEL_ID` and restart the bot.")
            return
        target = self.bot.get_channel(AFK_PANEL_CHANNEL_ID)
        if target is None:
            try:
                target = await self.bot.fetch_channel(AFK_PANEL_CHANNEL_ID)
            except discord.NotFound:
                await ctx.send(f"The configured Bitcoin panel channel `{AFK_PANEL_CHANNEL_ID}` was not found.")
                return
            except discord.Forbidden:
                await ctx.send("R.A. cannot access the configured Bitcoin panel channel. Check View Channel permissions.")
                return
            except discord.HTTPException:
                log.exception("Could not fetch Bitcoin panel channel %s", AFK_PANEL_CHANNEL_ID)
                await ctx.send("Discord could not load the Bitcoin panel channel. Please try again later.")
                return
        if not isinstance(target, discord.TextChannel):
            await ctx.send("The configured Bitcoin panel channel must be a server text channel.")
            return
        if target.guild.id != ctx.guild.id:
            await ctx.send("Run `!bitcoin_panel` in the same server as the configured Bitcoin panel channel.")
            return
        me = target.guild.me
        permissions = target.permissions_for(me) if me else None
        if permissions is None or not permissions.view_channel or not permissions.send_messages or not permissions.embed_links:
            await ctx.send("R.A. needs View Channel, Send Messages, and Embed Links in the Bitcoin panel channel.")
            return

        guild_key = str(target.guild.id)
        panels = self.store.data["afk_panels"]
        old_record = panels.get(guild_key)
        existing_message: discord.Message | None = None
        if isinstance(old_record, dict):
            try:
                old_channel_id = int(old_record.get("channel_id", 0))
                old_message_id = int(old_record.get("message_id", 0))
            except (TypeError, ValueError):
                old_channel_id = old_message_id = 0
            if old_channel_id == target.id and old_message_id:
                try:
                    existing_message = await target.fetch_message(old_message_id)
                except discord.NotFound:
                    existing_message = None
                except discord.Forbidden:
                    await ctx.send("R.A. cannot read the saved Bitcoin panel message. Enable Read Message History in the panel channel.")
                    return
                except discord.HTTPException:
                    log.exception("Could not fetch saved Bitcoin panel message %s", old_message_id)
                    await ctx.send("Discord could not load the saved Bitcoin panel. Please try again later.")
                    return

        if existing_message is not None:
            try:
                await existing_message.edit(embed=build_afk_panel_embed(), view=AFKPanelView(self))
            except discord.Forbidden:
                await ctx.send("R.A. cannot update the saved Bitcoin panel. Check its channel permissions.")
                return
            except discord.HTTPException:
                log.exception("Could not update Bitcoin panel message %s", existing_message.id)
                await ctx.send("Discord could not update the Bitcoin panel. Please try again later.")
                return
            await ctx.send(f"The Bitcoin Access panel is ready in {target.mention}.")
            return

        try:
            message = await target.send(
                embed=build_afk_panel_embed(),
                view=AFKPanelView(self),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.Forbidden:
            await ctx.send("R.A. cannot post in the Bitcoin panel channel. Check View Channel, Send Messages, and Embed Links permissions.")
            return
        except discord.HTTPException:
            log.exception("Could not post Bitcoin panel in channel %s", target.id)
            await ctx.send("Discord could not post the Bitcoin panel. Please try again later.")
            return
        panels[guild_key] = {
            "guild_id": target.guild.id,
            "channel_id": target.id,
            "message_id": message.id,
            "created_at": utcnow().isoformat(),
        }
        try:
            await self.store.save()
        except (OSError, TypeError, ValueError):
            panels.pop(guild_key, None)
            removed = True
            try:
                await message.delete(reason="AFK panel state could not be saved")
            except discord.HTTPException:
                removed = False
                log.exception("Could not remove AFK panel %s after state-save failure", message.id)
            log.exception("Could not save AFK panel state for guild %s", target.guild.id)
            await ctx.send(
                "R.A. could not save the AFK panel state. "
                + ("The panel was removed; check the bot data file and try again." if removed
                   else "Delete the untracked panel manually and check the bot data file.")
            )
            return
        await ctx.send(f"The Bitcoin Access panel is ready in {target.mention}.")

    async def create_afk_payment_order(
        self,
        guild_id: int,
        user_id: int,
        duration: str,
        tier: str,
    ) -> dict[str, Any]:
        if self.electrum is None:
            raise RuntimeError("Set ELECTRUM_ZPUB in the bot environment to enable tracked checkouts.")
        _, _, amount_btc = afk_payment_details(duration, tier)
        amount_sat = afk_amount_satoshis(duration, tier)
        async with self.afk_order_lock:
            try:
                address_index = int(self.store.data.get("afk_next_index", 0))
            except (TypeError, ValueError) as exc:
                raise RuntimeError("The saved AFK address index is invalid.") from exc
            if address_index < 0 or address_index >= 0x80000000:
                raise RuntimeError("The saved AFK address index is outside the BIP32 range.")
            address = self.electrum.derive_address(address_index)
            payment_uri = normalize_bitcoin_uri(f"bitcoin:{address}?amount={amount_btc}")
            order_id = uuid4().hex
            order = {
                "order_id": order_id,
                "guild_id": guild_id,
                "user_id": user_id,
                "duration": duration,
                "tier": tier,
                "amount_btc": amount_btc,
                "amount_sat": amount_sat,
                "address_index": address_index,
                "address": address,
                "payment_uri": payment_uri,
                "payment_ref": f"zpub:{guild_id}:{address_index}",
                "status": "awaiting_payment",
                "confirmations": 0,
                "created_at": utcnow().isoformat(),
            }
            previous_index = self.store.data.get("afk_next_index", 0)
            self.store.data["afk_next_index"] = address_index + 1
            self.store.data["afk_orders"][order_id] = order
            try:
                await self.store.save()
            except (OSError, TypeError, ValueError):
                self.store.data["afk_orders"].pop(order_id, None)
                self.store.data["afk_next_index"] = previous_index
                log.exception("Could not save AFK order %s", order_id)
                raise RuntimeError("Could not save AFK checkout state.")
            return order

    async def monitor_afk_payments(self) -> None:
        if self.electrum is None:
            return
        orders = self.store.data.get("afk_orders", {})
        pending = [
            value for value in orders.values()
            if isinstance(value, dict) and value.get("status") == "awaiting_payment"
        ]
        if not pending and not any(
            isinstance(value, dict)
            and value.get("status") == "issued"
            and value.get("delivery_status") == "pending"
            for value in orders.values()
        ):
            return

        if pending:
            try:
                payment_status = await self.electrum.check_orders(pending)
            except ElectrumError:
                now = time.monotonic()
                if now - self.afk_monitor_last_error_at >= 300:
                    log.exception("AFK Bitcoin payment polling failed against Mempool.space and Blockstream")
                    self.afk_monitor_last_error_at = now
                return

            for order in pending:
                order_id = str(order.get("order_id", ""))
                status = payment_status.get(order_id)
                if not isinstance(status, dict):
                    continue
                if status.get("error"):
                    if status.get("invalid_order"):
                        order["status"] = "manual_review"
                        order["review_reason"] = "Saved payment address or amount did not match its zpub derivation."
                        await self.store.save()
                        log.error("AFK payment order %s failed address derivation verification.", order_id)
                    else:
                        log.warning("AFK order %s could not be checked: %s", order_id, status["error"])
                    continue
                if not status.get("paid"):
                    continue
                order["status"] = "issuing"
                order["confirmations"] = int(status.get("confirmations", 0))
                order["received_sat"] = int(status.get("received_sat", 0))
                order["confirmed_sat"] = int(status.get("confirmed_sat", 0))
                order["txids"] = status.get("txids", [])
                order["paid_at"] = utcnow().isoformat()
                await self.store.save()
                await self.issue_afk_order_key(str(order.get("order_id", "")), order)

        for order_id, order in list(orders.items()):
            if isinstance(order, dict) and order.get("status") == "issuing":
                await self.issue_afk_order_key(str(order_id), order)
            elif (
                isinstance(order, dict)
                and order.get("status") == "issued"
                and order.get("delivery_status") == "pending"
            ):
                await self.deliver_afk_order_key(str(order_id), order)

    async def issue_afk_order_key(self, order_id: str, order: dict[str, Any]) -> None:
        retry_after = float(order.get("retry_after", 0) or 0)
        if time.time() < retry_after:
            return
        key_generator = getattr(self.bot, "insert_sunset_key", None)
        if not callable(key_generator):
            log.error("AFK order %s is confirmed but the key generator is unavailable.", order_id)
            return

        tier = {"standard": "Standard", "plus": "Plus", "premium": "Premium"}.get(str(order.get("tier")))
        expiration = {
            "7-day": "7 Days", "30-day": "30 Days", "90-day": "90 Days", "lifetime": "Lifetime",
        }.get(str(order.get("duration")))
        if tier is None or expiration is None:
            order["status"] = "manual_review"
            order["review_reason"] = "The saved AFK tier or duration is invalid."
            await self.store.save()
            log.error("AFK order %s has an unsupported tier or duration.", order_id)
            return

        key_code, expires_at, error = await key_generator(tier, expiration, str(order["payment_ref"]))
        if error or key_code is None:
            order["retry_after"] = time.time() + 300
            order["last_key_error"] = (error or "Unknown Supabase error")[:300]
            await self.store.save()
            log.error("Key issuance for AFK order %s failed: %s", order_id, order["last_key_error"])
            return

        order.update({
            "status": "issued",
            "key_code": key_code,
            "expires_at": expires_at,
            "issued_at": utcnow().isoformat(),
            "delivery_status": "pending",
        })
        order.pop("retry_after", None)
        order.pop("last_key_error", None)
        await self.store.save()
        await self.deliver_afk_order_key(order_id, order)

    async def deliver_afk_order_key(self, order_id: str, order: dict[str, Any]) -> None:
        user_id = int(order.get("user_id", 0))
        user = self.bot.get_user(user_id)
        if user is None:
            try:
                user = await self.bot.fetch_user(user_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                order["delivery_status"] = "failed"
                await self.store.save()
                log.warning("Could not find Discord user for AFK order %s; key is stored in Supabase.", order_id)
                return
        expiration = order.get("expires_at")
        expiry_text = "Lifetime" if not expiration else str(expiration)
        embed = discord.Embed(
            title="Your AFK access key is ready",
            description=(
                f"Your **{str(order.get('tier', '')).title()}** plan has been confirmed.\n\n"
                f"**Access key:** `{order.get('key_code', '')}`\n"
                f"**Expiration:** {expiry_text}"
            ),
            color=GREEN,
        )
        try:
            await user.send(embed=embed)
        except (discord.Forbidden, discord.HTTPException):
            order["delivery_status"] = "failed"
            await self.store.save()
            log.warning("Could not DM the AFK key for order %s; the key remains in Supabase.", order_id)
            return
        order["delivery_status"] = "sent"
        order["delivered_at"] = utcnow().isoformat()
        await self.store.save()
        log.info("Issued and delivered AFK key for order %s to user %s.", order_id, user_id)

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

    async def save_bitcoin_panel(
        self,
        interaction: discord.Interaction,
        *,
        panel_key: str | None,
        panel_name: str,
        slug: str,
        target: str,
        target_kind: str,
        price_text: str,
        title: str,
        description: str,
    ) -> str:
        guild = interaction.guild
        channel = interaction.channel
        if guild is None or not isinstance(channel, discord.TextChannel):
            return "Create or edit Bitcoin panels from a server text channel."
        new_key = f"{guild.id}:{slug}"
        async with self.bitcoin_panel_lock:
            panels = self.store.data["bitcoin_panels"]
            if new_key in panels and new_key != panel_key:
                return "A panel with that name already exists in this server. Use `!edit_bitcoin <panel name>` to change it."
            now = utcnow().isoformat()
            record: dict[str, Any] = {
                "name": panel_name,
                "slug": slug,
                "target": target,
                "target_kind": target_kind,
                "price_text": price_text,
                "title": title,
                "description": description,
                "guild_id": guild.id,
                "channel_id": channel.id,
                "created_at": now,
                "updated_at": now,
            }
            embed = build_bitcoin_panel_embed(record)
            view = BitcoinAddressBuyView(self) if target_kind == "bitcoin_uri" else BitcoinLinkBuyView(target)
            if panel_key is None:
                try:
                    message = await channel.send(
                        embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none(),
                    )
                except discord.Forbidden:
                    return "R.A. cannot post in this channel. Check View Channel, Send Messages, and Embed Links permissions."
                except discord.HTTPException:
                    log.exception("Could not post Bitcoin panel in channel %s", channel.id)
                    return "Discord could not post the Bitcoin panel. Please try again."
                record["message_id"] = message.id
                panels[new_key] = record
                try:
                    await self.store.save()
                except OSError:
                    panels.pop(new_key, None)
                    removed = True
                    try:
                        await message.delete()
                    except discord.HTTPException:
                        removed = False
                        log.exception("Could not remove Bitcoin panel %s after state-save failure", message.id)
                    log.exception("Could not save Bitcoin panel state %s", new_key)
                    if removed:
                        return "R.A. removed the panel because it could not save its state. Check the bot's data file permissions."
                    return "R.A. could not save the panel or remove its message. It may still be visible without saved state; delete it manually and check the data file permissions."
                return f"Bitcoin panel **{panel_name}** posted in {channel.mention}."

            raw_old_record = panels.get(panel_key)
            if not isinstance(raw_old_record, dict):
                return "That saved Bitcoin panel no longer exists."
            old_record = dict(raw_old_record)
            try:
                old_guild_id = int(old_record.get("guild_id", 0))
                old_channel_id = int(old_record["channel_id"])
                old_message_id = int(old_record["message_id"])
            except (KeyError, TypeError, ValueError):
                return "The saved panel record is incomplete. Its data was left unchanged."
            if old_guild_id != guild.id:
                return "That panel belongs to a different server."
            panel_channel: discord.abc.GuildChannel | None = guild.get_channel(old_channel_id)
            if panel_channel is None:
                try:
                    panel_channel = await guild.fetch_channel(old_channel_id)
                except discord.NotFound:
                    return "The saved panel channel is no longer available. Its data was left unchanged."
                except (discord.Forbidden, discord.HTTPException):
                    log.exception("Could not fetch Bitcoin panel channel %s", old_channel_id)
                    return "R.A. could not access the saved panel channel. Check the bot's permissions."
            if not isinstance(panel_channel, discord.TextChannel):
                return "The saved panel channel is no longer a text channel. Its data was left unchanged."
            try:
                message = await panel_channel.fetch_message(old_message_id)
            except discord.NotFound:
                return "The saved panel message no longer exists. Its data was left unchanged."
            except (discord.Forbidden, discord.HTTPException):
                log.exception("Could not fetch Bitcoin panel message %s", old_message_id)
                return "R.A. could not access the existing panel message. Check channel history and message permissions."
            record["channel_id"] = old_channel_id
            record["message_id"] = old_message_id
            record["created_at"] = old_record.get("created_at", now)
            try:
                await message.edit(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
            except discord.Forbidden:
                return "R.A. cannot edit the existing panel message. Check Manage Messages and Embed Links permissions."
            except discord.HTTPException:
                log.exception("Could not edit Bitcoin panel message %s", old_message_id)
                return "Discord could not update that panel. The saved panel data was left unchanged."
            panels.pop(panel_key, None)
            panels[new_key] = record
            try:
                await self.store.save()
            except OSError:
                panels.pop(new_key, None)
                panels[panel_key] = old_record
                rollback_ok = True
                try:
                    old_target, old_kind = validate_payment_target(str(old_record.get("target", "")))
                    old_view = BitcoinAddressBuyView(self) if old_kind == "bitcoin_uri" else BitcoinLinkBuyView(old_target)
                    await message.edit(embed=build_bitcoin_panel_embed(old_record), view=old_view,
                                       allowed_mentions=discord.AllowedMentions.none())
                except (ValueError, discord.HTTPException):
                    rollback_ok = False
                    log.exception("Could not roll back Bitcoin panel message %s after state-save failure", old_message_id)
                log.exception("Could not save edited Bitcoin panel state %s", new_key)
                if rollback_ok:
                    return "R.A. restored the saved panel because it could not save the edit. Check the bot's data file permissions."
                return "R.A. could not save the edit and could not restore the message. The saved record is unchanged; rerun `!edit_bitcoin` to synchronize it after fixing the data file."
            return f"Bitcoin panel **{panel_name}** updated."

    def find_ticket(self, guild_id: int, channel_id: int) -> tuple[str, int, int] | None:
        for key, raw_channel_id in self.store.data["tickets"].items():
            try:
                saved_guild_id, opener_id = (int(value) for value in key.split(":", 1))
                saved_channel_id = int(raw_channel_id)
            except (AttributeError, TypeError, ValueError):
                continue
            if saved_guild_id == guild_id and saved_channel_id == channel_id:
                return key, opener_id, saved_channel_id
        return None

    @staticmethod
    def can_close_ticket(user: discord.abc.User, guild: discord.Guild, opener_id: int) -> bool:
        if user.id in {opener_id, OWNER_ID}:
            return True
        member = user if isinstance(user, discord.Member) else guild.get_member(user.id)
        return bool(member and STAFF_ROLE_ID and any(role.id == STAFF_ROLE_ID for role in member.roles))

    async def close_ticket_with_transcript(
        self, channel: discord.TextChannel, closer: discord.abc.User,
    ) -> str:
        async with self.ticket_close_locks[channel.id]:
            current_ticket = self.find_ticket(channel.guild.id, channel.id)
            if current_ticket is None:
                return "This ticket was already closed or is no longer tracked."
            if not LOG_CHANNEL_ID:
                return "Ticket left open: set `LOG_CHANNEL_ID` so R.A. can save the transcript before closing."
            log_channel = self.bot.get_channel(LOG_CHANNEL_ID)
            if log_channel is None:
                try:
                    log_channel = await self.bot.fetch_channel(LOG_CHANNEL_ID)
                except discord.NotFound:
                    return "Ticket left open: the configured log channel no longer exists. Check `LOG_CHANNEL_ID`."
                except (discord.Forbidden, discord.HTTPException):
                    log.exception("Could not fetch ticket log channel %s", LOG_CHANNEL_ID)
                    return "Ticket left open: R.A. could not access the configured log channel."
            if not isinstance(log_channel, discord.TextChannel):
                return "Ticket left open: `LOG_CHANNEL_ID` must point to a text channel."
            if log_channel.id == channel.id:
                return "Ticket left open: the ticket channel cannot also be its transcript log channel."

            header = [
                f"R.A. ticket transcript — {channel.guild.name} ({channel.guild.id})",
                f"Channel: #{channel.name} ({channel.id})",
                f"Requester ID: {current_ticket[1]}",
                f"Closed by: {closer} ({closer.id})",
                f"Exported: {utcnow().isoformat()}",
                "",
            ]
            body: list[str] = []
            truncated = False
            transcript_chars = sum(map(len, header))
            recent_messages: list[discord.Message] = []
            try:
                async for message in channel.history(limit=1001, oldest_first=False):
                    if len(recent_messages) == 1000:
                        truncated = True
                        break
                    recent_messages.append(message)
                for message in recent_messages:
                    lines = [
                        f"[{message.created_at.isoformat()}] {message.author} ({message.author.id}):",
                        message.content or "(no text content)",
                    ]
                    for attachment in message.attachments:
                        lines.append(f"[attachment: {attachment.filename}] {attachment.url}")
                    for embed in message.embeds:
                        if embed.url:
                            lines.append(f"[embed link] {embed.url}")
                    lines.append("")
                    entry = "\n".join(lines)
                    if transcript_chars + len(entry) > 800_000:
                        truncated = True
                        break
                    body.append(entry)
                    transcript_chars += len(entry)
                body.reverse()
            except (discord.Forbidden, discord.HTTPException):
                log.exception("Could not read ticket history for transcript %s", channel.id)
                return "Ticket left open: R.A. could not read the ticket history to build its transcript."
            transcript = "\n".join(header + body)
            if truncated:
                transcript += "\n[Transcript truncated to the most recent 1,000 messages or 800,000 characters.]\n"
            embed = make_embed(
                "Ticket Transcript",
                f"Ticket `#{channel.name}` (`{channel.id}`) was closed by <@{closer.id}>.\n"
                f"Requester: <@{current_ticket[1]}> (`{current_ticket[1]}`)\n"
                f"Messages included: **{len(body)}**" + (" (truncated)" if truncated else ""),
                LAVENDER,
            )
            try:
                await log_channel.send(
                    embed=embed,
                    file=discord.File(io.BytesIO(transcript.encode("utf-8")), filename=f"ticket-{channel.guild.id}-{channel.id}.txt"),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except (discord.Forbidden, discord.HTTPException):
                log.exception("Could not save transcript for ticket %s", channel.id)
                return "Ticket left open: R.A. could not upload the transcript to the configured log channel."
            try:
                await channel.delete(reason=f"Ticket closed by {closer} ({closer.id}) after transcript logging")
            except discord.Forbidden:
                return "The transcript was logged, but R.A. could not delete the ticket channel. Check Manage Channels."
            except discord.HTTPException:
                log.exception("Could not delete ticket channel %s after transcript logging", channel.id)
                return "The transcript was logged, but Discord could not delete the ticket channel."
            self.store.data["tickets"].pop(current_ticket[0], None)
            try:
                await self.store.save()
            except OSError:
                log.exception("Ticket %s was deleted but the state file could not be updated", channel.id)
                return "Ticket closed and transcript logged. The state file could not be updated; R.A. will remove its stale entry when the requester next opens a ticket."
            return "Ticket transcript saved and channel closed."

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
        if not member.bot:
            verification = self.verification_config(member.guild.id)
            if verification and verification.get("status") in {"active", "applying"}:
                try:
                    unverified = member.guild.get_role(int(verification["unverified_role_id"]))
                except (KeyError, TypeError, ValueError):
                    unverified = None
                if unverified is None:
                    log.error("Unverified role is missing for active verification in guild %s", member.guild.id)
                elif unverified not in member.roles:
                    try:
                        await member.add_roles(unverified, reason="Require verification for new server members")
                    except (discord.Forbidden, discord.HTTPException):
                        log.exception("Could not assign the unverified role to joining member %s in guild %s", member.id, member.guild.id)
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
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        guild = channel.guild
        async with self.verification_locks[guild.id]:
            record = self.verification_config(guild.id)
            if not record or record.get("status") not in {"active", "applying"}:
                return
            try:
                role = guild.get_role(int(record["unverified_role_id"]))
            except (KeyError, TypeError, ValueError):
                role = None
            if role is None:
                log.error("Cannot restrict new channel %s: verification role is missing in guild %s", channel.id, guild.id)
                return
            snapshots = record.setdefault("original_overwrites", {})
            channel_key = str(channel.id)
            if channel_key not in snapshots:
                snapshots[channel_key] = serialize_role_overwrite(channel, role)
                try:
                    await self.store.save()
                except (OSError, TypeError, ValueError):
                    log.exception("Could not save original overwrite for new channel %s", channel.id)
                    return
            overwrite = channel.overwrites_for(role)
            panel_channel_id = int(record.get("panel_channel_id", 0) or 0)
            overwrite.view_channel = channel.id == panel_channel_id
            if channel.id == panel_channel_id:
                overwrite.read_message_history = True
                overwrite.send_messages = False
            try:
                await channel.set_permissions(
                    role, overwrite=overwrite,
                    reason="Keep new channels hidden from unverified members",
                )
            except (discord.Forbidden, discord.HTTPException):
                log.exception("Could not restrict new channel %s from unverified members", channel.id)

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
        guild = ctx.guild
        if guild is None:
            await ctx.send("Run `!ticket_panel` inside the server that owns the ticket panel channel.")
            return
        if not TICKET_PANEL_CHANNEL_ID:
            await ctx.send("The ticket panel channel is not configured. Set `RA_TICKET_PANEL_CHANNEL_ID` and restart the bot.")
            return
        target = self.bot.get_channel(TICKET_PANEL_CHANNEL_ID)
        if target is None:
            try:
                target = await self.bot.fetch_channel(TICKET_PANEL_CHANNEL_ID)
            except discord.NotFound:
                await ctx.send(f"The configured ticket panel channel `{TICKET_PANEL_CHANNEL_ID}` was not found.")
                return
            except discord.Forbidden:
                await ctx.send("R.A. cannot access the configured ticket panel channel. Check View Channel permissions.")
                return
            except discord.HTTPException:
                log.exception("Could not fetch ticket panel channel %s", TICKET_PANEL_CHANNEL_ID)
                await ctx.send("Discord could not load the ticket panel channel. Please try again later.")
                return
        if not isinstance(target, discord.TextChannel):
            await ctx.send("The configured ticket panel channel must be a server text channel.")
            return
        if target.guild.id != guild.id:
            await ctx.send("Run `!ticket_panel` in the same server as the configured ticket panel channel.")
            return
        me = target.guild.me
        permissions = target.permissions_for(me) if me else None
        if permissions is None or not permissions.view_channel or not permissions.send_messages or not permissions.embed_links:
            await ctx.send("R.A. needs View Channel, Send Messages, and Embed Links in the ticket panel channel.")
            return
        try:
            await target.send(
                embed=make_embed("Support Tickets", "Open one private support channel with the server team. The requester and configured staff role can see it. Closing saves a transcript to the configured log channel first."),
                view=TicketPanelView(self),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.Forbidden:
            await ctx.send("R.A. cannot post in the ticket panel channel. Check its channel permissions.")
            return
        except discord.HTTPException:
            log.exception("Could not post ticket panel in channel %s", target.id)
            await ctx.send("Discord could not post the ticket panel. Please try again later.")
            return
        await ctx.send(f"The support ticket panel is ready in {target.mention}.")

    @commands.command(name="ticket_close")
    @commands.guild_only()
    async def ticket_close(self, ctx: commands.Context) -> None:
        if not isinstance(ctx.channel, discord.TextChannel):
            await ctx.send("Use this command inside a ticket text channel.")
            return
        ticket = self.find_ticket(ctx.guild.id, ctx.channel.id)
        if ticket is None:
            await ctx.send("This channel is not a tracked R.A. ticket.")
            return
        if not self.can_close_ticket(ctx.author, ctx.guild, ticket[1]):
            await ctx.send("Only the ticket opener or configured staff can close this ticket.")
            return
        await ctx.send(
            "Confirm ticket closure? R.A. will save the transcript to the configured log channel before deleting this channel.",
            view=TicketCloseConfirmationView(self, ctx.channel.id, ctx.author.id),
            delete_after=120,
        )

    @commands.command(name="setup_bitcoin")
    @commands.guild_only()
    async def setup_bitcoin(self, ctx: commands.Context) -> None:
        try:
            await ctx.send(
                embed=make_embed(
                    "Bitcoin Payment Panel Setup",
                    "Use the button to enter a unique name, HTTPS payment URL or Bitcoin address/URI, display price, and optional title and description. Only the configured bot owner can open or submit the form.",
                    AMBER,
                ),
                view=BitcoinSetupView(self),
            )
        except discord.HTTPException as exc:
            log.error(
                "Could not post Bitcoin setup workflow in channel %s",
                getattr(ctx.channel, "id", "unknown"),
                exc_info=(type(exc), exc, exc.__traceback__),
            )
            message = (
                "R.A. couldn't post the Bitcoin setup panel. Check that it has View Channel, "
                "Send Messages, and Embed Links in this channel, then rerun `!setup_bitcoin`. "
                "If those permissions are present, check the bot logs for the Discord error."
            )
            try:
                await ctx.send(message)
            except discord.HTTPException:
                try:
                    await ctx.author.send(f"{message}\nChannel: {getattr(ctx.channel, 'mention', 'unknown')}")
                except discord.HTTPException:
                    log.exception("Could not notify the owner that Bitcoin setup failed to post")

    @commands.command(name="add_verification")
    @commands.guild_only()
    async def add_verification(self, ctx: commands.Context) -> None:
        await self.configure_verification(ctx)

    @commands.command(name="bitcoin_panel", aliases=["afk"])
    @commands.guild_only()
    async def bitcoin_panel(self, ctx: commands.Context) -> None:
        await self.setup_afk_panel(ctx)

    @commands.command(name="remove_verification")
    @commands.guild_only()
    async def remove_verification_command(self, ctx: commands.Context) -> None:
        await self.remove_verification(ctx)

    @commands.command(name="edit_bitcoin")
    @commands.guild_only()
    async def edit_bitcoin(self, ctx: commands.Context, *, panel_name: str) -> None:
        try:
            slug = bitcoin_panel_slug(panel_name)
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        key = f"{ctx.guild.id}:{slug}"
        record = self.store.data["bitcoin_panels"].get(key)
        if not isinstance(record, dict):
            await ctx.send(f"No Bitcoin panel named **{panel_name.strip()}** exists in this server.")
            return
        await ctx.send(
            embed=make_embed("Edit Bitcoin Panel", f"Open the form to edit **{record.get('name', panel_name)}**.", AMBER),
            view=BitcoinEditView(self, ctx.guild.id, key),
        )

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
        try:
            await self.monitor_afk_payments()
        except Exception:
            log.exception("AFK payment monitoring loop failed")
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
