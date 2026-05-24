
import os
import json
import time
import asyncio
import logging
from datetime import datetime, timezone
from threading import Thread

import discord
from discord.ext import commands
from discord import app_commands
from flask import Flask, jsonify, request, render_template

# =========================================================
# CONFIG
# =========================================================

TOKEN = os.getenv("TOKEN")
ADMIN_KEY = os.getenv("ADMIN_KEY", "")

OWNER_ID = 1334959659924324394
GUILD_ID = 1497207287104802946
LEADERBOARD_ROLE_ID = 1505215433530409161

DATA_FILE = "data.json"

def _get_int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw)
        if value < 0:
            raise ValueError("must be non-negative")
        return value
    except ValueError:
        logging.warning(
            "Invalid value %r for env var %s — using default %d",
            raw, name, default
        )
        return default

AUTO_DELETE_SECONDS    = _get_int_env("AUTO_DELETE_SECONDS",    30)
MIN_ACCOUNT_AGE_DAYS   = _get_int_env("MIN_ACCOUNT_AGE_DAYS",   7)
MIN_SERVER_AGE_DAYS    = _get_int_env("MIN_SERVER_AGE_DAYS",    3)
VOUCH_COOLDOWN         = _get_int_env("VOUCH_COOLDOWN",         86400)
SCAM_REPORT_COOLDOWN   = _get_int_env("SCAM_REPORT_COOLDOWN",   86400)
TICKET_COOLDOWN        = _get_int_env("TICKET_COOLDOWN",        30)
MIN_PROOF_SIZE         = _get_int_env("MIN_PROOF_SIZE",         15000)

SETTINGS_FILE = "settings.json"

def _load_settings():
    if os.path.exists(SETTINGS_FILE):
        try:
            with open(SETTINGS_FILE, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def _save_settings(cfg):
    with open(SETTINGS_FILE, "w") as f:
        json.dump(cfg, f, indent=4)

def _apply_settings(cfg):
    global AUTO_DELETE_SECONDS, MIN_ACCOUNT_AGE_DAYS, MIN_SERVER_AGE_DAYS
    global VOUCH_COOLDOWN, SCAM_REPORT_COOLDOWN, TICKET_COOLDOWN, MIN_PROOF_SIZE
    if "AUTO_DELETE_SECONDS"  in cfg: AUTO_DELETE_SECONDS  = cfg["AUTO_DELETE_SECONDS"]
    if "MIN_ACCOUNT_AGE_DAYS" in cfg: MIN_ACCOUNT_AGE_DAYS = cfg["MIN_ACCOUNT_AGE_DAYS"]
    if "MIN_SERVER_AGE_DAYS"  in cfg: MIN_SERVER_AGE_DAYS  = cfg["MIN_SERVER_AGE_DAYS"]
    if "VOUCH_COOLDOWN"        in cfg: VOUCH_COOLDOWN        = cfg["VOUCH_COOLDOWN"]
    if "SCAM_REPORT_COOLDOWN"  in cfg: SCAM_REPORT_COOLDOWN  = cfg["SCAM_REPORT_COOLDOWN"]
    if "TICKET_COOLDOWN"       in cfg: TICKET_COOLDOWN       = cfg["TICKET_COOLDOWN"]
    if "MIN_PROOF_SIZE"        in cfg: MIN_PROOF_SIZE        = cfg["MIN_PROOF_SIZE"]

_apply_settings(_load_settings())

VOUCH_CHANNEL_KEYWORDS = [
    "vouch", "proof", "review",
    "reputation", "rep"
]

PRICE_CHANNEL_KEYWORDS = [
    "price", "prices", "services",
    "menu", "shop", "store"
]

CARRIER_ROLE_KEYWORDS = [
    "carrier", "staff",
    "support", "seller"
]

# =========================================================
# LOGGING
# =========================================================

logging.basicConfig(level=logging.INFO)

logger = logging.getLogger("vouchbot")

# =========================================================
# BOT
# =========================================================

intents = discord.Intents.default()
intents.members = True

bot = commands.Bot(
    command_prefix="!",
    intents=intents
)

bot_enabled = True

data_lock = asyncio.Lock()

ticket_cooldowns = {}

# =========================================================
# DATABASE
# =========================================================

def create_database():

    if not os.path.exists(DATA_FILE):

        with open(DATA_FILE, "w") as f:
            json.dump({}, f, indent=4)

def load_data():

    with open(DATA_FILE, "r") as f:
        return json.load(f)

def save_data(data):

    with open(DATA_FILE, "w") as f:
        json.dump(data, f, indent=4)

def ensure_user(data, user_id, member=None):

    user_id = str(user_id)

    if user_id not in data:

        data[user_id] = {
            "vouches": 0,
            "scam_vouches": 0,
            "trust_score": 50,
            "vouch_history": [],
            "scam_history": [],
            "username": "",
            "display_name": ""
        }

    if member:

        data[user_id]["username"] = str(member)
        data[user_id]["display_name"] = member.display_name

# =========================================================
# HELPERS
# =========================================================

def clean_text(text):

    if not text:
        return text

    return discord.utils.escape_mentions(text)

def get_vouch_channel(guild):

    for keyword in VOUCH_CHANNEL_KEYWORDS:

        for channel in guild.text_channels:

            if keyword in channel.name.lower():
                return channel

    return None

def get_price_channel(guild):

    for keyword in PRICE_CHANNEL_KEYWORDS:

        for channel in guild.text_channels:

            if keyword in channel.name.lower():
                return channel

    return None

def get_transcripts_channel(guild):

    for channel in guild.text_channels:

        if "transcript" in channel.name.lower():
            return channel

    return None

def get_carrier_role(guild):

    for keyword in CARRIER_ROLE_KEYWORDS:

        for role in guild.roles:

            if keyword in role.name.lower():
                return role

    return None

def calculate_trust_score(member, user_data):

    score = 50

    score += user_data.get("vouches", 0) * 3

    account_age_days = (
        datetime.now(timezone.utc)
        - member.created_at
    ).days

    score += min(account_age_days // 30, 20)

    if member.joined_at:

        joined_days = (
            datetime.now(timezone.utc)
            - member.joined_at
        ).days

        score += min(joined_days // 15, 15)

    for role in member.roles:

        if any(
            k in role.name.lower()
            for k in ["verified", "trusted", "seller"]
        ):
            score += 15
            break

    score -= user_data.get("scam_vouches", 0) * 15

    if user_data.get("scam_vouches", 0) >= 3:
        score -= 25

    score = max(0, min(score, 100))

    return score

def get_trust_label(score):

    if score >= 90:
        return "🟢 Extremely Trusted"

    if score >= 75:
        return "🟢 Trusted"

    if score >= 50:
        return "🟡 Neutral"

    if score >= 25:
        return "🟠 Risky"

    return "🔴 Dangerous"

async def validate_account(interaction):

    age = (
        datetime.now(timezone.utc)
        - interaction.user.created_at
    )

    if age.days < MIN_ACCOUNT_AGE_DAYS:

        await interaction.response.send_message(
            "❌ Your account is too new.",
            ephemeral=True
        )

        return False

    return True

async def validate_server_age(interaction):

    if not interaction.user.joined_at:
        return False

    age = (
        datetime.now(timezone.utc)
        - interaction.user.joined_at
    )

    if age.days < MIN_SERVER_AGE_DAYS:

        await interaction.response.send_message(
            "❌ You must stay in the server longer.",
            ephemeral=True
        )

        return False

    return True

async def validate_image(interaction, proof):

    if (
        not proof.content_type
        or not proof.content_type.startswith("image")
    ):

        await interaction.response.send_message(
            "❌ Proof must be an image.",
            ephemeral=True
        )

        return False

    if proof.size < MIN_PROOF_SIZE:

        await interaction.response.send_message(
            "❌ Image is too small.",
            ephemeral=True
        )

        return False

    return True

def update_trust_score(data, member):

    uid = str(member.id)

    data[uid]["trust_score"] = calculate_trust_score(
        member,
        data[uid]
    )

# =========================================================
# CHECKS
# =========================================================

def bot_enabled_check():

    async def predicate(interaction):

        if not bot_enabled:

            await interaction.response.send_message(
                "🔴 Bot is currently disabled.",
                ephemeral=True
            )

            return False

        return True

    return app_commands.check(predicate)

# =========================================================
# VIEWS
# =========================================================

class CloseView(discord.ui.View):

    def __init__(self):

        super().__init__(
            timeout=AUTO_DELETE_SECONDS
        )

        self.message = None

    async def on_timeout(self):

        if self.message:

            try:
                await self.message.delete()
            except Exception:
                pass

    @discord.ui.button(
        label="✖ Close",
        style=discord.ButtonStyle.danger
    )
    async def close_btn(
        self,
        interaction,
        button
    ):

        await interaction.message.delete()

async def _do_close_ticket(interaction):

    channel = interaction.channel
    closed_by = interaction.user
    guild = interaction.guild
    topic = channel.topic or ""
    claimed_by = "unknown"
    if "Claimed by:" in topic:
        claimed_by = topic.split("Claimed by:", 1)[1].strip()

    lines = [
        f"Ticket Transcript — #{channel.name}",
        f"Server  : {guild.name}",
        f"Closed  : {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}",
        f"Closed by: {closed_by} ({closed_by.id})",
        "=" * 60,
        f"Status: completed | Claimed by: {claimed_by}",
    ]

    messages = []
    try:
        messages = [
            msg async for msg in channel.history(
                limit=None,
                oldest_first=True
            )
        ]
        for msg in messages:
            ts = msg.created_at.strftime("%Y-%m-%d %H:%M:%S")
            author = f"{msg.author} ({msg.author.id})"
            content = msg.content or ""
            if msg.embeds:
                for emb in msg.embeds:
                    if emb.title:
                        content += f" [Embed: {emb.title}]"
            if msg.attachments:
                for att in msg.attachments:
                    content += f" [Attachment: {att.url}]"
            lines.append(f"[{ts}] {author}: {content}")
    except discord.errors.HTTPException:
        lines.append("(Could not fetch message history)")

    transcript_text = "\n".join(lines)

    summary_embed = discord.Embed(
        title="📋 Ticket Closed",
        color=discord.Color.blurple()
    )
    summary_embed.add_field(name="Channel", value=f"#{channel.name}")
    summary_embed.add_field(name="Server", value=guild.name)
    summary_embed.add_field(
        name="Closed by",
        value=f"{closed_by.mention} ({closed_by.id})",
        inline=False
    )
    summary_embed.add_field(name="Messages", value=str(len(messages)))
    summary_embed.set_footer(
        text=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    )

    try:
        owner = await interaction.client.fetch_user(OWNER_ID)
        dm = await owner.create_dm()
        await dm.send(content=transcript_text[:1900], embed=summary_embed)
    except (discord.errors.Forbidden, discord.errors.HTTPException):
        pass

    try:
        tr_ch = get_transcripts_channel(guild)
        if tr_ch:
            await tr_ch.send(content=transcript_text[:1900], embed=summary_embed)
    except (discord.errors.Forbidden, discord.errors.HTTPException):
        pass

    await asyncio.sleep(5)

    try:
        await channel.delete()
    except discord.errors.HTTPException:
        pass


class TicketActionsView(discord.ui.View):

    def __init__(self):

        super().__init__(timeout=None)

    @discord.ui.button(
        label="📌 Claim Ticket",
        style=discord.ButtonStyle.success,
        custom_id="claim_ticket"
    )
    async def claim_ticket(
        self,
        interaction,
        button
    ):

        channel = interaction.channel
        if not channel:
            return

        topic = channel.topic or ""
        if "Status: ongoing" in topic:
            await interaction.response.send_message(
                "❌ This ticket is already claimed.",
                ephemeral=True
            )
            return

        status = f"Status: ongoing | Claimed by: {interaction.user.id}"

        try:
            await channel.edit(topic=status)
        except discord.errors.HTTPException:
            await interaction.response.send_message(
                "❌ I couldn't update the ticket status.",
                ephemeral=True
            )
            return

        await interaction.response.send_message(
            f"✅ Ticket claimed by {interaction.user.mention}.",
            ephemeral=True
        )

        try:
            await channel.send(
                embed=discord.Embed(
                    title="📌 Ticket Claimed",
                    description=(
                        f"This ticket has been claimed by {interaction.user.mention}.\n"
                        "Use the button below to close it when done."
                    ),
                    color=discord.Color.green()
                ),
                view=TicketCloseOnlyView()
            )
        except discord.errors.HTTPException:
            pass

    @discord.ui.button(
        label="🔒 Close Ticket",
        style=discord.ButtonStyle.danger,
        custom_id="close_ticket"
    )
    async def close_ticket(
        self,
        interaction,
        button
    ):

        try:
            await interaction.response.send_message(
                "🔒 Generating transcript and closing in 5 seconds...",
                ephemeral=True
            )
        except discord.errors.HTTPException:
            return

        await _do_close_ticket(interaction)


class TicketCloseOnlyView(discord.ui.View):

    def __init__(self):

        super().__init__(timeout=None)

    @discord.ui.button(
        label="🔒 Close Ticket",
        style=discord.ButtonStyle.danger,
        custom_id="close_ticket_claimed"
    )
    async def close_ticket(
        self,
        interaction,
        button
    ):

        try:
            await interaction.response.send_message(
                "🔒 Generating transcript and closing in 5 seconds...",
                ephemeral=True
            )
        except discord.errors.HTTPException:
            return

        await _do_close_ticket(interaction)

class TicketPanelView(discord.ui.View):

    def __init__(self):

        super().__init__(timeout=None)

    @discord.ui.button(
        label="🎫 Create Ticket",
        style=discord.ButtonStyle.primary,
        custom_id="create_ticket"
    )
    async def create_ticket(
        self,
        interaction,
        button
    ):

        try:
            await interaction.response.defer(
                ephemeral=True
            )
        except discord.errors.HTTPException:
            return

        uid = interaction.user.id

        now = time.time()

        if uid in ticket_cooldowns:

            elapsed = now - ticket_cooldowns[uid]

            if elapsed < TICKET_COOLDOWN:

                remaining = int(
                    TICKET_COOLDOWN - elapsed
                )

                await interaction.followup.send(
                    f"❌ Please wait {remaining}s before opening another ticket.",
                    ephemeral=True
                )

                return

        ticket_cooldowns[uid] = now

        guild = interaction.guild

        base_name = interaction.user.display_name.lower()
        base_name = "".join(
            ch if ch.isalnum() or ch == "-" else "-"
            for ch in base_name
        ).strip("-")
        if not base_name:
            base_name = "ticket"

        channel_name = f"{base_name}-ticket"

        existing = discord.utils.get(
            guild.text_channels,
            name=channel_name
        )

        if existing:

            await interaction.followup.send(
                f"❌ You already have an open ticket: {existing.mention}",
                ephemeral=True
            )

            return

        carrier_role = get_carrier_role(guild)

        overwrites = {
            guild.default_role:
                discord.PermissionOverwrite(
                    view_channel=False
                ),

            interaction.user:
                discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=True,
                    read_message_history=True
                ),

            guild.me:
                discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=True,
                    manage_channels=True
                )
        }

        if carrier_role:

            overwrites[carrier_role] = (
                discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=True,
                    read_message_history=True
                )
            )

        try:

            channel = await guild.create_text_channel(
                name=channel_name,
                overwrites=overwrites
            )

        except discord.errors.Forbidden:

            await interaction.followup.send(
                "❌ I don't have permission to create channels.",
                ephemeral=True
            )

            return

        embed = discord.Embed(
            title="🎫 Support Ticket",
            description=(
                f"Welcome {interaction.user.mention}!\n\n"
                "Please describe your issue and a carrier will assist you shortly.\n"
                "Status starts as **pending** until a support member claims it.\n"
                "Click **🔒 Close Ticket** when you're done."
            ),
            color=discord.Color.blurple()
        )

        embed.set_footer(text=f"Ticket opened by {interaction.user}")

        try:
            await channel.edit(topic="Status: pending | Claimed by: none")
        except discord.errors.HTTPException:
            pass

        await channel.send(
            content=interaction.user.mention,
            embed=embed,
            view=TicketActionsView()
        )

        await interaction.followup.send(
            f"✅ Your ticket has been created: {channel.mention}",
            ephemeral=True
        )

# =========================================================
# READY
# =========================================================

@bot.event
async def on_ready():

    logger.info(f"Logged in as {bot.user}")

    guild = discord.Object(id=GUILD_ID)

    try:

        synced = await bot.tree.sync(guild=guild)

        logger.info(
            f"Guild sync: {len(synced)} commands."
        )

    except discord.errors.Forbidden:

        logger.warning(
            "Guild sync failed (bot not in guild or "
            "missing applications.commands scope). "
            "Falling back to global sync."
        )

        try:

            synced = await bot.tree.sync()

            logger.info(
                f"Global sync: {len(synced)} commands "
                f"(takes up to 1 hour to appear)."
            )

        except Exception as e:
            logger.exception(e)

    except Exception as e:
        logger.exception(e)

async def _setup_hook():

    bot.add_view(TicketPanelView())
    bot.add_view(TicketActionsView())
    bot.add_view(TicketCloseOnlyView())

bot.setup_hook = _setup_hook

# =========================================================
# VOUCH
# =========================================================

@bot.tree.command(
    name="vouch",
    description="Vouch for a user"
)
@app_commands.checks.cooldown(1, 60)
@bot_enabled_check()
async def vouch(
    interaction,
    user: discord.Member,
    proof: discord.Attachment,
    review: str = None
):

    if user.id == interaction.user.id:

        await interaction.response.send_message(
            "❌ Cannot vouch yourself.",
            ephemeral=True
        )

        return

    if not await validate_account(interaction):
        return

    if not await validate_server_age(interaction):
        return

    if not await validate_image(interaction, proof):
        return

    review = clean_text(review)

    async with data_lock:

        data = load_data()

        ensure_user(data, user.id, member=user)

        uid = str(user.id)

        history = data[uid]["vouch_history"]

        for entry in history:

            if entry["giver"] == interaction.user.id:

                elapsed = (
                    time.time()
                    - entry["timestamp"]
                )

                if elapsed < VOUCH_COOLDOWN:

                    await interaction.response.send_message(
                        "❌ You already vouched this user recently.",
                        ephemeral=True
                    )

                    return

        data[uid]["vouches"] += 1

        history.append({
            "giver": interaction.user.id,
            "timestamp": time.time()
        })

        update_trust_score(data, user)

        save_data(data)

        trust = data[uid]["trust_score"]

    embed = discord.Embed(
        title="✅ New Vouch",
        color=discord.Color.green()
    )

    embed.add_field(
        name="Customer",
        value=interaction.user.mention
    )

    embed.add_field(
        name="Seller",
        value=user.mention
    )

    embed.add_field(
        name="Trust",
        value=f"{trust}/100"
    )

    if review:

        embed.add_field(
            name="Review",
            value=review,
            inline=False
        )

    embed.set_image(url=proof.url)

    channel = get_vouch_channel(
        interaction.guild
    )

    if channel:

        await channel.send(
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none()
        )

    await interaction.response.send_message(
        "✅ Vouch recorded.",
        ephemeral=True
    )

# =========================================================
# SCAM REPORT
# =========================================================

@bot.tree.command(
    name="scam",
    description="Report a user as a scammer"
)
@app_commands.checks.cooldown(1, 60)
@bot_enabled_check()
async def scam(
    interaction,
    user: discord.Member,
    proof: discord.Attachment,
    reason: str = None
):

    if user.id == interaction.user.id:

        await interaction.response.send_message(
            "❌ Cannot report yourself.",
            ephemeral=True
        )

        return

    if user.bot:

        await interaction.response.send_message(
            "❌ Cannot report a bot.",
            ephemeral=True
        )

        return

    if not await validate_account(interaction):
        return

    if not await validate_server_age(interaction):
        return

    if not await validate_image(interaction, proof):
        return

    reason = clean_text(reason)

    async with data_lock:

        data = load_data()

        ensure_user(data, user.id, member=user)

        uid = str(user.id)

        history = data[uid]["scam_history"]

        for entry in history:

            if entry["reporter"] == interaction.user.id:

                elapsed = (
                    time.time()
                    - entry["timestamp"]
                )

                if elapsed < SCAM_REPORT_COOLDOWN:

                    await interaction.response.send_message(
                        "❌ You already reported this user recently.",
                        ephemeral=True
                    )

                    return

        data[uid]["scam_vouches"] += 1

        history.append({
            "reporter": interaction.user.id,
            "timestamp": time.time()
        })

        update_trust_score(data, user)

        save_data(data)

        trust = data[uid]["trust_score"]
        scam_count = data[uid]["scam_vouches"]

    embed = discord.Embed(
        title="⚠️ Scam Report",
        color=discord.Color.red()
    )

    embed.add_field(
        name="Reported By",
        value=interaction.user.mention
    )

    embed.add_field(
        name="Accused",
        value=user.mention
    )

    embed.add_field(
        name="Trust Score",
        value=f"{trust}/100"
    )

    embed.add_field(
        name="Total Reports",
        value=str(scam_count)
    )

    if reason:

        embed.add_field(
            name="Reason",
            value=reason,
            inline=False
        )

    embed.set_image(url=proof.url)

    channel = get_vouch_channel(
        interaction.guild
    )

    if channel:

        await channel.send(
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none()
        )

    await interaction.response.send_message(
        "✅ Scam report submitted.",
        ephemeral=True
    )

# =========================================================
# TRUST
# =========================================================

@bot.tree.command(
    name="trust",
    description="View trust score"
)
@bot_enabled_check()
async def trust(
    interaction,
    user: discord.Member
):

    async with data_lock:

        data = load_data()

        ensure_user(data, user.id, member=user)

        update_trust_score(data, user)

        save_data(data)

        user_data = data[str(user.id)]

    score = user_data["trust_score"]

    embed = discord.Embed(
        title="🛡 Trust Score",
        color=discord.Color.blurple()
    )

    embed.add_field(
        name="User",
        value=user.mention
    )

    embed.add_field(
        name="Score",
        value=f"{score}/100"
    )

    embed.add_field(
        name="Rating",
        value=get_trust_label(score),
        inline=False
    )

    embed.add_field(
        name="Stats",
        value=(
            f"✅ Vouches: {user_data['vouches']}\n"
            f"⚠ Scam Reports: {user_data['scam_vouches']}"
        ),
        inline=False
    )

    view = CloseView()

    await interaction.response.send_message(
        embed=embed,
        view=view
    )

    view.message = await interaction.original_response()

# =========================================================
# LEADERBOARD
# =========================================================

@bot.tree.command(
    name="leaderboard",
    description="Top trusted users"
)
@bot_enabled_check()
async def leaderboard(interaction):

    async with data_lock:

        data = load_data()

    role = interaction.guild.get_role(
        LEADERBOARD_ROLE_ID
    )

    if not role:

        await interaction.response.send_message(
            "❌ Role missing.",
            ephemeral=True
        )

        return

    members = [
        m for m in interaction.guild.members
        if role in m.roles and not m.bot
    ]

    rankings = []

    for member in members:

        ensure_user(data, member.id, member)

        update_trust_score(data, member)

        rankings.append(
            (
                member,
                data[str(member.id)]["trust_score"]
            )
        )

    rankings.sort(
        key=lambda x: x[1],
        reverse=True
    )

    text = ""

    for i, (member, score) in enumerate(
        rankings[:10],
        start=1
    ):

        text += (
            f"**{i}.** {member.mention} "
            f"— 🛡 {score}/100\n"
        )

    embed = discord.Embed(
        title="🏆 Trust Leaderboard",
        description=text or "No data.",
        color=discord.Color.gold()
    )

    view = CloseView()

    await interaction.response.send_message(
        embed=embed,
        view=view
    )

    view.message = await interaction.original_response()

# =========================================================
# TICKET PANEL
# =========================================================

@bot.tree.command(
    name="ticket_panel",
    description="Create ticket panel"
)
@app_commands.checks.has_permissions(
    manage_channels=True
)
@bot_enabled_check()
async def ticket_panel(interaction):

    embed = discord.Embed(
        title="🎫 Open Ticket",
        description=(
            "Click below to open a support ticket."
        ),
        color=discord.Color.blurple()
    )

    await interaction.response.send_message(
        embed=embed,
        view=TicketPanelView()
    )

# =========================================================
# ROLE SETUP
# =========================================================

SETUP_ROLES = [
    {
        "name": "Carrier",
        "color": discord.Color.blue(),
        "hoist": True,
        "mentionable": True,
        "reason": "Created by /rolesetup"
    },
    {
        "name": "Carry",
        "color": discord.Color.green(),
        "hoist": True,
        "mentionable": True,
        "reason": "Created by /rolesetup"
    },
    {
        "name": "Ticket Support",
        "color": discord.Color.purple(),
        "hoist": False,
        "mentionable": True,
        "reason": "Created by /rolesetup"
    },
]

@bot.tree.command(
    name="rolesetup",
    description="Create Carrier, Carry and Ticket Support roles"
)
@app_commands.checks.has_permissions(manage_roles=True)
@bot_enabled_check()
async def rolesetup(interaction):

    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild

    created = []
    existing = []

    for role_def in SETUP_ROLES:

        found = discord.utils.get(
            guild.roles,
            name=role_def["name"]
        )

        if found:
            existing.append(found)
            continue

        try:

            new_role = await guild.create_role(
                name=role_def["name"],
                color=role_def["color"],
                hoist=role_def["hoist"],
                mentionable=role_def["mentionable"],
                reason=role_def["reason"]
            )

            created.append(new_role)

        except discord.errors.Forbidden:

            await interaction.followup.send(
                "❌ I don't have permission to manage roles.",
                ephemeral=True
            )

            return

    lines = []

    for role in created:
        lines.append(f"✅ Created {role.mention}")

    for role in existing:
        lines.append(f"⏭ Already exists: {role.mention}")

    embed = discord.Embed(
        title="🔧 Role Setup Complete",
        description="\n".join(lines) if lines else "No changes made.",
        color=discord.Color.blurple()
    )

    embed.set_footer(
        text=f"Run by {interaction.user} — assign these roles to your staff."
    )

    await interaction.followup.send(embed=embed, ephemeral=True)

# =========================================================
# CHANNEL SETUP
# =========================================================

@bot.tree.command(
    name="channelsetup",
    description="Create vouch, scam-reports and tickets channels"
)
@app_commands.checks.has_permissions(manage_channels=True)
@bot_enabled_check()
async def channelsetup(interaction):

    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild

    carrier_role = get_carrier_role(guild)

    everyone = guild.default_role

    created = []
    existing_names = []

    # ── helper ──────────────────────────────────────────
    def _exists(name):
        return discord.utils.get(guild.text_channels, name=name)

    async def _make(name, overwrites, topic=""):
        ch = _exists(name)
        if ch:
            existing_names.append(name)
            return ch, False
        try:
            ch = await guild.create_text_channel(
                name=name,
                overwrites=overwrites,
                topic=topic,
                reason="Created by /channelsetup"
            )
            created.append(ch)
            return ch, True
        except discord.errors.Forbidden:
            return None, None

    # ── base overwrites ──────────────────────────────────
    read_only = {
        everyone: discord.PermissionOverwrite(
            send_messages=False,
            view_channel=True,
            read_message_history=True
        ),
        guild.me: discord.PermissionOverwrite(
            send_messages=True,
            view_channel=True,
            embed_links=True,
            attach_files=True
        )
    }

    if carrier_role:
        read_only[carrier_role] = discord.PermissionOverwrite(
            send_messages=True,
            view_channel=True,
            read_message_history=True
        )

    ticket_ow = {
        everyone: discord.PermissionOverwrite(
            send_messages=False,
            view_channel=True,
            read_message_history=True
        ),
        guild.me: discord.PermissionOverwrite(
            send_messages=True,
            view_channel=True,
            embed_links=True,
            manage_channels=True
        )
    }

    if carrier_role:
        ticket_ow[carrier_role] = discord.PermissionOverwrite(
            send_messages=False,
            view_channel=True,
            read_message_history=True
        )

    # ── create channels ──────────────────────────────────
    vouch_ch, v_new = await _make(
        "vouches",
        read_only,
        topic="✅ Verified vouches posted here automatically by the bot."
    )

    if v_new is None:
        await interaction.followup.send(
            "❌ Missing permission to create channels.", ephemeral=True
        )
        return

    scam_ch, s_new = await _make(
        "scam-reports",
        read_only,
        topic="⚠️ Scam reports posted here automatically by the bot."
    )

    ticket_ch, t_new = await _make(
        "tickets",
        ticket_ow,
        topic="🎫 Open a support ticket by clicking the button below."
    )

    transcripts_ow = {
        everyone: discord.PermissionOverwrite(
            send_messages=False,
            view_channel=False
        ),
        guild.me: discord.PermissionOverwrite(
            send_messages=True,
            view_channel=True,
            embed_links=True
        )
    }

    if carrier_role:
        transcripts_ow[carrier_role] = discord.PermissionOverwrite(
            send_messages=False,
            view_channel=True,
            read_message_history=True
        )

    await _make(
        "transcripts",
        transcripts_ow,
        topic="📋 Closed ticket transcripts are posted here automatically."
    )

    # ── post ticket panel in tickets channel ─────────────
    if t_new is True and ticket_ch:

        panel_embed = discord.Embed(
            title="🎫 Open a Ticket",
            description=(
                "Need help? Click the button below to open a private support ticket.\n"
                "A carrier will assist you shortly."
            ),
            color=discord.Color.blurple()
        )

        await ticket_ch.send(embed=panel_embed, view=TicketPanelView())

    # ── summary embed ─────────────────────────────────────
    lines = []

    for ch in created:
        lines.append(f"✅ Created {ch.mention}")

    for name in existing_names:
        ch = _exists(name)
        mention = ch.mention if ch else f"#{name}"
        lines.append(f"⏭ Already exists: {mention}")

    embed = discord.Embed(
        title="📋 Channel Setup Complete",
        description="\n".join(lines) if lines else "No changes made.",
        color=discord.Color.blurple()
    )

    embed.set_footer(
        text=f"Run by {interaction.user}"
    )

    await interaction.followup.send(embed=embed, ephemeral=True)

# =========================================================
# ADMIN COMMANDS
# =========================================================

def owner_only():

    async def predicate(interaction):

        if interaction.user.id != OWNER_ID:

            await interaction.response.send_message(
                "❌ Owner only.",
                ephemeral=True
            )

            return False

        return True

    return app_commands.check(predicate)

admin_group = app_commands.Group(
    name="admin",
    description="Owner-only admin commands"
)

@admin_group.command(
    name="clearscam",
    description="Remove all scam reports from a user"
)
@owner_only()
async def admin_clearscam(
    interaction,
    user: discord.Member
):

    async with data_lock:

        data = load_data()

        ensure_user(data, user.id, member=user)

        uid = str(user.id)

        old = data[uid]["scam_vouches"]

        data[uid]["scam_vouches"] = 0
        data[uid]["scam_history"] = []

        update_trust_score(data, user)

        save_data(data)

        new_trust = data[uid]["trust_score"]

    embed = discord.Embed(
        title="🧹 Scam Reports Cleared",
        color=discord.Color.green()
    )

    embed.add_field(name="User", value=user.mention)
    embed.add_field(name="Reports Removed", value=str(old))
    embed.add_field(
        name="New Trust Score",
        value=f"{new_trust}/100",
        inline=False
    )

    await interaction.response.send_message(
        embed=embed,
        ephemeral=True
    )

@admin_group.command(
    name="resetvouches",
    description="Reset a user's vouch count to zero"
)
@owner_only()
async def admin_resetvouches(
    interaction,
    user: discord.Member
):

    async with data_lock:

        data = load_data()

        ensure_user(data, user.id, member=user)

        uid = str(user.id)

        old = data[uid]["vouches"]

        data[uid]["vouches"] = 0
        data[uid]["vouch_history"] = []

        update_trust_score(data, user)

        save_data(data)

        new_trust = data[uid]["trust_score"]

    embed = discord.Embed(
        title="🔄 Vouches Reset",
        color=discord.Color.orange()
    )

    embed.add_field(name="User", value=user.mention)
    embed.add_field(name="Vouches Removed", value=str(old))
    embed.add_field(
        name="New Trust Score",
        value=f"{new_trust}/100",
        inline=False
    )

    await interaction.response.send_message(
        embed=embed,
        ephemeral=True
    )

@admin_group.command(
    name="wipe",
    description="Completely remove a user's record from the database"
)
@owner_only()
async def admin_wipe(
    interaction,
    user: discord.Member
):

    async with data_lock:

        data = load_data()

        uid = str(user.id)

        if uid not in data:

            await interaction.response.send_message(
                "❌ No record found for that user.",
                ephemeral=True
            )

            return

        del data[uid]

        save_data(data)

    embed = discord.Embed(
        title="🗑 User Record Wiped",
        description=f"{user.mention}'s data has been removed.",
        color=discord.Color.red()
    )

    await interaction.response.send_message(
        embed=embed,
        ephemeral=True
    )

@admin_group.command(
    name="view",
    description="View full data record for a user"
)
@owner_only()
async def admin_view(
    interaction,
    user: discord.Member
):

    async with data_lock:

        data = load_data()

        ensure_user(data, user.id, member=user)

        update_trust_score(data, user)

        save_data(data)

        user_data = data[str(user.id)]

    last_vouch = "Never"

    if user_data["vouch_history"]:

        ts = max(
            e.get("timestamp", 0)
            for e in user_data["vouch_history"]
        )

        last_vouch = f"<t:{int(ts)}:R>"

    embed = discord.Embed(
        title=f"🔍 Record: {user.display_name}",
        color=discord.Color.blurple()
    )

    embed.add_field(name="User", value=user.mention)
    embed.add_field(
        name="Trust Score",
        value=f"{user_data['trust_score']}/100 — {get_trust_label(user_data['trust_score'])}"
    )
    embed.add_field(
        name="Vouches",
        value=str(user_data["vouches"])
    )
    embed.add_field(
        name="Scam Reports",
        value=str(user_data["scam_vouches"])
    )
    embed.add_field(
        name="Last Vouch",
        value=last_vouch
    )
    embed.add_field(
        name="Vouch History Entries",
        value=str(len(user_data["vouch_history"]))
    )

    await interaction.response.send_message(
        embed=embed,
        ephemeral=True
    )

@admin_group.command(
    name="addvouch",
    description="Manually add vouches to a user"
)
@owner_only()
async def admin_addvouch(
    interaction,
    user: discord.Member,
    amount: int
):

    if amount <= 0:

        await interaction.response.send_message(
            "❌ Amount must be positive.",
            ephemeral=True
        )

        return

    async with data_lock:

        data = load_data()

        ensure_user(data, user.id, member=user)

        uid = str(user.id)

        data[uid]["vouches"] += amount

        update_trust_score(data, user)

        save_data(data)

        new_trust = data[uid]["trust_score"]
        total = data[uid]["vouches"]

    embed = discord.Embed(
        title="➕ Vouches Added",
        color=discord.Color.green()
    )

    embed.add_field(name="User", value=user.mention)
    embed.add_field(name="Added", value=str(amount))
    embed.add_field(name="Total Vouches", value=str(total))
    embed.add_field(
        name="New Trust Score",
        value=f"{new_trust}/100",
        inline=False
    )

    await interaction.response.send_message(
        embed=embed,
        ephemeral=True
    )

bot.tree.add_command(admin_group)

# =========================================================
# BOT STATS
# =========================================================

@bot.tree.command(
    name="stats",
    description="Bot statistics"
)
@bot_enabled_check()
async def stats(interaction):

    async with data_lock:

        data = load_data()

    total_vouches = sum(
        v["vouches"]
        for v in data.values()
    )

    total_scam = sum(
        v["scam_vouches"]
        for v in data.values()
    )

    embed = discord.Embed(
        title="📊 Statistics",
        color=discord.Color.blurple()
    )

    embed.add_field(
        name="Total Vouches",
        value=str(total_vouches)
    )

    embed.add_field(
        name="Total Scam Reports",
        value=str(total_scam)
    )

    embed.add_field(
        name="Users Tracked",
        value=str(len(data))
    )

    view = CloseView()

    await interaction.response.send_message(
        embed=embed,
        view=view
    )

    view.message = await interaction.original_response()

# =========================================================
# ERROR HANDLER
# =========================================================

@bot.tree.error
async def on_app_command_error(
    interaction,
    error
):

    if isinstance(
        error,
        app_commands.CommandOnCooldown
    ):

        await interaction.response.send_message(
            f"⏳ Slow down. "
            f"Retry in {round(error.retry_after)}s.",
            ephemeral=True
        )

        return

    logger.exception(error)

# =========================================================
# WEB DASHBOARD
# =========================================================

app = Flask(__name__)

@app.route("/")

def home():

    data = load_data()

    total_vouches = sum(
        v["vouches"] for v in data.values()
    )

    total_scam = sum(
        v["scam_vouches"] for v in data.values()
    )

    users_vouched = sum(
        1 for v in data.values() if v.get("vouches", 0) > 0
    )

    users_flagged = sum(
        1 for v in data.values() if v.get("scam_vouches", 0) > 0
    )

    avg_vouches = (
        round(total_vouches / len(data), 1)
        if data else 0
    )

    def last_updated(user):
        history = user.get("vouch_history", [])
        if not history:
            return None
        ts = max(
            (e.get("timestamp", 0) for e in history),
            default=0
        )
        if not ts:
            return None
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        return dt.strftime("%b %d, %Y")

    lb_list = sorted(
        data.values(),
        key=lambda x: x.get("vouches", 0),
        reverse=True
    )[:10]

    leaderboard = []

    for user in lb_list:

        entry = dict(user)
        entry["last_updated"] = last_updated(user)
        leaderboard.append(entry)

    cfg = {
        "vouch_cooldown":    VOUCH_COOLDOWN,
        "scam_cooldown":     SCAM_REPORT_COOLDOWN,
        "ticket_cooldown":   TICKET_COOLDOWN,
        "auto_delete":       AUTO_DELETE_SECONDS,
        "min_account_age":   MIN_ACCOUNT_AGE_DAYS,
        "min_server_age":    MIN_SERVER_AGE_DAYS,
        "min_proof_size":    MIN_PROOF_SIZE,
    }

    saved = request.args.get("saved") == "1"

    return render_template(
        "index.html",
        total_vouches=total_vouches,
        total_scam=total_scam,
        users_tracked=len(data),
        users_vouched=users_vouched,
        users_flagged=users_flagged,
        avg_vouches=avg_vouches,
        leaderboard=leaderboard,
        bot_on=bot_enabled,
        cfg=cfg,
        saved=saved
    )

@app.route("/api/status")

def status():

    return jsonify({
        "enabled": bot_enabled
    })

@app.route("/api/toggle", methods=["POST"])

def toggle():

    global bot_enabled

    payload = request.get_json() or {}

    if payload.get("key") != ADMIN_KEY:

        return jsonify({
            "error": "Unauthorized"
        }), 403

    bot_enabled = not bot_enabled

    return jsonify({
        "enabled": bot_enabled
    })

@app.route("/toggle", methods=["POST"])

def toggle_ui():

    global bot_enabled

    bot_enabled = not bot_enabled

    from flask import redirect
    return redirect("/")

@app.route("/config", methods=["POST"])

def update_config():

    from flask import redirect

    fields = {
        "VOUCH_COOLDOWN":       request.form.get("vouch_cooldown"),
        "SCAM_REPORT_COOLDOWN": request.form.get("scam_cooldown"),
        "TICKET_COOLDOWN":      request.form.get("ticket_cooldown"),
        "AUTO_DELETE_SECONDS":  request.form.get("auto_delete"),
        "MIN_ACCOUNT_AGE_DAYS": request.form.get("min_account_age"),
        "MIN_SERVER_AGE_DAYS":  request.form.get("min_server_age"),
        "MIN_PROOF_SIZE":       request.form.get("min_proof_size"),
    }

    cfg = _load_settings()

    for key, val in fields.items():

        if val is not None:

            try:
                cfg[key] = max(0, int(val))
            except ValueError:
                pass

    _save_settings(cfg)
    _apply_settings(cfg)

    return redirect("/?saved=1")

def run_web():

    app.run(
        host="0.0.0.0",
        port=5000,
        use_reloader=False
    )

# =========================================================
# STARTUP
# =========================================================

create_database()

Thread(
    target=run_web,
    daemon=True
).start()

bot.run(TOKEN)
