import asyncio
import datetime
import io
import os
import re
import sqlite3
import time
from collections import defaultdict, deque

import discord
from aiohttp import web
from discord import app_commands
from discord.ext import commands

# ================= ENVIRONMENT CONFIG (SET IN RENDER) =================
BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
DEFAULT_LOG_CHANNEL_ID = int(os.environ.get("LOG_CHANNEL_ID", "0").strip() or 0)
DEFAULT_TICKET_CATEGORY_ID = int(os.environ.get("TICKET_CATEGORY_ID", "0").strip() or 0)
DEFAULT_STAFF_ROLE_ID = int(os.environ.get("STAFF_ROLE_ID", "0").strip() or 0)
ALLOWED_SERVER_ID = int(os.environ.get("ALLOWED_SERVER_ID", "0").strip() or 0)  # 0 = allow any server
BOT_NAME = os.environ.get("BOT_NAME", "Fort Redfield Moderation").strip()

# ================= AUTOMOD SETTINGS =================
BAD_WORDS = {
    "slur1", "slur2", "badword1", "badword2", "scamlink",
}
INVITE_REGEX = re.compile(r"(discord\.gg/|discord\.com/invite/|discordapp\.com/invite/)", re.IGNORECASE)
SPAM_LIMIT = 5          # Max messages allowed...
SPAM_WINDOW = 5.0       # ...within this many seconds
MAX_MENTIONS = 5        # Max user/role pings per message
CAPS_MIN_LEN = 15       # Minimum letters before checking ALL CAPS
CAPS_RATIO = 0.75       # 75%+ uppercase triggers AutoMod
WARN_TIMEOUT_AT = 3     # Auto 10-min timeout at 3 warnings
WARN_KICK_AT = 5        # Auto kick at 5 warnings

# ================= DATABASE (WARNINGS & SETTINGS) =================
DB_PATH = "mod_data.db"


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS warnings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                mod_id INTEGER NOT NULL,
                reason TEXT NOT NULL,
                created_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS guild_config (
                guild_id INTEGER PRIMARY KEY,
                log_channel_id INTEGER DEFAULT 0,
                automod_enabled INTEGER DEFAULT 1,
                ticket_category_id INTEGER DEFAULT 0,
                staff_role_id INTEGER DEFAULT 0
            )
            """
        )
        # Safe migration if upgrading from an older mod_data.db
        for col_sql in (
            "ALTER TABLE guild_config ADD COLUMN ticket_category_id INTEGER DEFAULT 0",
            "ALTER TABLE guild_config ADD COLUMN staff_role_id INTEGER DEFAULT 0",
        ):
            try:
                conn.execute(col_sql)
            except sqlite3.OperationalError:
                pass
        conn.commit()


def db_get_config(guild_id: int) -> dict:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT log_channel_id, automod_enabled, ticket_category_id, staff_role_id FROM guild_config WHERE guild_id = ?",
            (guild_id,),
        ).fetchone()
    if row:
        return {
            "log_channel_id": row[0] or DEFAULT_LOG_CHANNEL_ID,
            "automod_enabled": bool(row[1]),
            "ticket_category_id": row[2] or DEFAULT_TICKET_CATEGORY_ID,
            "staff_role_id": row[3] or DEFAULT_STAFF_ROLE_ID,
        }
    return {
        "log_channel_id": DEFAULT_LOG_CHANNEL_ID,
        "automod_enabled": True,
        "ticket_category_id": DEFAULT_TICKET_CATEGORY_ID,
        "staff_role_id": DEFAULT_STAFF_ROLE_ID,
    }


def db_update_config(guild_id: int, **kwargs):
    cfg = db_get_config(guild_id)
    cfg.update(kwargs)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO guild_config
            (guild_id, log_channel_id, automod_enabled, ticket_category_id, staff_role_id)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                guild_id,
                int(cfg["log_channel_id"]),
                int(bool(cfg["automod_enabled"])),
                int(cfg["ticket_category_id"]),
                int(cfg["staff_role_id"]),
            ),
        )
        conn.commit()


def db_add_warning(guild_id: int, user_id: int, mod_id: int, reason: str) -> tuple[int, int]:
    now = int(time.time())
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            "INSERT INTO warnings (guild_id, user_id, mod_id, reason, created_at) VALUES (?, ?, ?, ?, ?)",
            (guild_id, user_id, mod_id, reason, now),
        )
        warn_id = cur.lastrowid
        total = conn.execute(
            "SELECT COUNT(*) FROM warnings WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        ).fetchone()[0]
        conn.commit()
    return warn_id, total


def db_get_warnings(guild_id: int, user_id: int):
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            "SELECT id, mod_id, reason, created_at FROM warnings WHERE guild_id = ? AND user_id = ? ORDER BY id DESC",
            (guild_id, user_id),
        ).fetchall()


def db_clear_warnings(guild_id: int, user_id: int, warn_id: int | None = None) -> int:
    with sqlite3.connect(DB_PATH) as conn:
        if warn_id is not None:
            cur = conn.execute(
                "DELETE FROM warnings WHERE guild_id = ? AND user_id = ? AND id = ?",
                (guild_id, user_id, warn_id),
            )
        else:
            cur = conn.execute(
                "DELETE FROM warnings WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            )
        conn.commit()
        return cur.rowcount


# ================= HELPER FUNCTIONS =================
def clip(text: str | None, limit: int = 1000) -> str:
    if not text or not text.strip():
        return "*[No text content]*"
    return text if len(text) <= limit else text[: limit - 3] + "..."


def parse_ticket_owner(topic: str | None) -> int | None:
    if not topic:
        return None
    m = re.search(r"ticket_owner:(\d+)", topic)
    return int(m.group(1)) if m else None


def is_ticket_channel(channel: discord.abc.GuildChannel) -> bool:
    return isinstance(channel, discord.TextChannel) and parse_ticket_owner(channel.topic) is not None


async def send_log(guild: discord.Guild, embed: discord.Embed, file: discord.File | None = None):
    log_channel_id = db_get_config(guild.id)["log_channel_id"]
    if not log_channel_id:
        return
    ch = guild.get_channel(log_channel_id)
    if ch is None:
        try:
            ch = await guild.fetch_channel(log_channel_id)
        except Exception:
            return
    try:
        if file:
            await ch.send(embed=embed, file=file)
        else:
            await ch.send(embed=embed)
    except discord.HTTPException:
        pass


async def notify_user_dm(
    member: discord.abc.Messageable,
    guild: discord.Guild,
    action: str,
    reason: str,
    moderator: str,
    color: int,
    extra: str = "",
    file: discord.File | None = None,
) -> bool:
    embed = discord.Embed(
        title=f"{action} — {guild.name}",
        description=f"You have received a notification from **{guild.name}**.",
        color=color,
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(name="Action", value=action, inline=True)
    embed.add_field(name="Staff / System", value=moderator, inline=True)
    embed.add_field(name="Details / Reason", value=clip(reason, 500), inline=False)
    if extra:
        embed.add_field(name="Info", value=extra, inline=False)
    embed.set_footer(text=BOT_NAME)
    try:
        if file:
            await member.send(embed=embed, file=file)
        else:
            await member.send(embed=embed)
        return True
    except (discord.Forbidden, discord.HTTPException):
        return False


def check_hierarchy(interaction: discord.Interaction, target: discord.Member) -> str | None:
    if target.id == interaction.user.id:
        return "You cannot target yourself."
    if target.id == interaction.guild.owner_id:
        return "You cannot moderate the server owner."
    if interaction.user.id != interaction.guild.owner_id and target.top_role >= interaction.user.top_role:
        return "You cannot moderate a member with an equal or higher role than yours."
    if target.top_role >= interaction.guild.me.top_role:
        return "My bot role must be positioned **above** that member's highest role."
    return None


async def enforce_warning_escalation(guild: discord.Guild, member: discord.Member, total_warns: int, mod_label: str):
    if total_warns == WARN_TIMEOUT_AT:
        until = discord.utils.utcnow() + datetime.timedelta(minutes=10)
        try:
            await member.timeout(until, reason=f"Auto-escalation: reached {WARN_TIMEOUT_AT} warnings")
            await notify_user_dm(
                member, guild, "Auto-Timeout (10 Minutes)",
                f"Reached {WARN_TIMEOUT_AT} total warnings.", mod_label, 0xE67E22,
            )
            log = discord.Embed(
                title="⏳ Auto-Escalation: Member Timed Out",
                description=f"{member.mention} reached **{WARN_TIMEOUT_AT} warnings** and was timed out for **10 minutes**.",
                color=0xE67E22,
                timestamp=discord.utils.utcnow(),
            )
            await send_log(guild, log)
        except discord.HTTPException:
            pass
    elif total_warns >= WARN_KICK_AT:
        await notify_user_dm(
            member, guild, "Auto-Kick",
            f"Reached {WARN_KICK_AT} total warnings.", mod_label, 0xE74C3C,
        )
        try:
            await member.kick(reason=f"Auto-escalation: reached {WARN_KICK_AT} warnings")
            log = discord.Embed(
                title="🥾 Auto-Escalation: Member Kicked",
                description=f"{member.mention} reached **{WARN_KICK_AT} warnings** and was automatically kicked.",
                color=0xE74C3C,
                timestamp=discord.utils.utcnow(),
            )
            await send_log(guild, log)
        except discord.HTTPException:
            pass


# ================= PERSISTENT TICKET SYSTEM VIEWS =================
async def create_ticket_channel(interaction: discord.Interaction, category_label: str, slug: str):
    guild = interaction.guild
    user = interaction.user
    if not guild:
        return

    # Prevent duplicate open tickets by the same user
    for ch in guild.text_channels:
        if parse_ticket_owner(ch.topic) == user.id:
            return await interaction.response.send_message(
                f"You already have an open ticket: {ch.mention}. Please use or close it first.",
                ephemeral=True,
            )

    await interaction.response.defer(ephemeral=True)

    cfg = db_get_config(guild.id)
    ticket_category = guild.get_channel(cfg["ticket_category_id"]) if cfg["ticket_category_id"] else None
    if not isinstance(ticket_category, discord.CategoryChannel):
        ticket_category = discord.utils.get(guild.categories, name="Tickets")
        if ticket_category is None:
            try:
                ticket_category = await guild.create_category("Tickets", reason="Auto-created ticket category")
            except discord.HTTPException:
                ticket_category = None

    staff_role = guild.get_role(cfg["staff_role_id"]) if cfg["staff_role_id"] else None

    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        user: discord.PermissionOverwrite(
            view_channel=True, send_messages=True, read_message_history=True, attach_files=True, embed_links=True
        ),
        guild.me: discord.PermissionOverwrite(
            view_channel=True, send_messages=True, manage_channels=True, manage_messages=True, read_message_history=True
        ),
    }
    if staff_role:
        overwrites[staff_role] = discord.PermissionOverwrite(
            view_channel=True, send_messages=True, read_message_history=True, manage_messages=True, attach_files=True
        )

    safe_user = re.sub(r"[^a-z0-9]", "", user.name.lower())[:14] or str(user.id)
    ch_name = f"{slug}-{safe_user}"
    topic = f"ticket_owner:{user.id} | type:{category_label} | claimed_by:none"

    try:
        ticket_ch = await guild.create_text_channel(
            name=ch_name,
            category=ticket_category,
            overwrites=overwrites,
            topic=topic,
            reason=f"Ticket opened by {user} ({category_label})",
        )
    except discord.Forbidden:
        return await interaction.followup.send(
            "❌ I need the **Manage Channels** permission to create tickets.", ephemeral=True
        )

    staff_ping = staff_role.mention if staff_role else "@here"
    welcome_embed = discord.Embed(
        title=f"🎫 {category_label} Ticket",
        description=(
            f"Welcome {user.mention}! Thank you for contacting **{guild.name}** staff.\n\n"
            "Please explain your issue, report, or request clearly below (include Roblox usernames or screenshots if relevant). "
            "A staff member will assist you shortly."
        ),
        color=0x3498DB,
        timestamp=discord.utils.utcnow(),
    )
    welcome_embed.add_field(name="Opened By", value=f"{user.mention} (`{user.id}`)", inline=True)
    welcome_embed.add_field(name="Category", value=category_label, inline=True)
    welcome_embed.add_field(name="Claimed By", value="*Unclaimed*", inline=True)
    welcome_embed.set_footer(text=BOT_NAME)

    await ticket_ch.send(
        content=f"{user.mention} | {staff_ping}",
        embed=welcome_embed,
        view=TicketControlView(),
    )
    await interaction.followup.send(f"✅ Your ticket has been created: {ticket_ch.mention}", ephemeral=True)

    log_embed = discord.Embed(
        title="🎫 Ticket Opened",
        color=0x2ECC71,
        timestamp=discord.utils.utcnow(),
    )
    log_embed.add_field(name="Channel", value=ticket_ch.mention, inline=True)
    log_embed.add_field(name="Opened By", value=f"{user.mention} (`{user.id}`)", inline=True)
    log_embed.add_field(name="Category", value=category_label, inline=True)
    await send_log(guild, log_embed)


class TicketPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="General Support", emoji="🎫", style=discord.ButtonStyle.primary, custom_id="frf_ticket:support")
    async def btn_support(self, interaction: discord.Interaction, button: discord.ui.Button):
        await create_ticket_channel(interaction, "General Support", "support")

    @discord.ui.button(label="Report / MP Issue", emoji="🛡️", style=discord.ButtonStyle.danger, custom_id="frf_ticket:report")
    async def btn_report(self, interaction: discord.Interaction, button: discord.ui.Button):
        await create_ticket_channel(interaction, "Report / MP Issue", "report")

    @discord.ui.button(label="Rank / Appeal", emoji="🎖️", style=discord.ButtonStyle.secondary, custom_id="frf_ticket:appeal")
    async def btn_appeal(self, interaction: discord.Interaction, button: discord.ui.Button):
        await create_ticket_channel(interaction, "Rank / Appeal", "appeal")

    @discord.ui.button(label="Partnership / HC", emoji="🤝", style=discord.ButtonStyle.success, custom_id="frf_ticket:partner")
    async def btn_partner(self, interaction: discord.Interaction, button: discord.ui.Button):
        await create_ticket_channel(interaction, "Partnership / HC", "hc")


class TicketControlView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Claim Ticket", emoji="✋", style=discord.ButtonStyle.primary, custom_id="frf_ticket_ctrl:claim")
    async def btn_claim(self, interaction: discord.Interaction, button: discord.ui.Button):
        ch = interaction.channel
        if not is_ticket_channel(ch):
            return await interaction.response.send_message("This is not a ticket channel.", ephemeral=True)

        cfg = db_get_config(interaction.guild.id)
        staff_role_id = cfg["staff_role_id"]
        is_staff = (
            interaction.user.guild_permissions.manage_messages
            or interaction.user.guild_permissions.administrator
            or (staff_role_id and any(r.id == staff_role_id for r in interaction.user.roles))
        )
        if not is_staff:
            return await interaction.response.send_message("❌ Only staff members can claim tickets.", ephemeral=True)

        new_topic = re.sub(r"claimed_by:\S+", f"claimed_by:{interaction.user.id}", ch.topic or "")
        try:
            await ch.edit(topic=new_topic)
        except discord.HTTPException:
            pass

        if interaction.message and interaction.message.embeds:
            emb = interaction.message.embeds[0]
            for idx, field in enumerate(emb.fields):
                if field.name == "Claimed By":
                    emb.set_field_at(idx, name="Claimed By", value=interaction.user.mention, inline=True)
                    break
            await interaction.message.edit(embed=emb)

        await interaction.response.send_message(f"✋ {interaction.user.mention} has claimed this ticket.")

    @discord.ui.button(label="Close & Save Transcript", emoji="🔒", style=discord.ButtonStyle.danger, custom_id="frf_ticket_ctrl:close")
    async def btn_close(self, interaction: discord.Interaction, button: discord.ui.Button):
        ch = interaction.channel
        guild = interaction.guild
        if not is_ticket_channel(ch):
            return await interaction.response.send_message("This is not a ticket channel.", ephemeral=True)

        owner_id = parse_ticket_owner(ch.topic)
        cfg = db_get_config(guild.id)
        staff_role_id = cfg["staff_role_id"]
        can_close = (
            interaction.user.id == owner_id
            or interaction.user.guild_permissions.manage_messages
            or interaction.user.guild_permissions.administrator
            or (staff_role_id and any(r.id == staff_role_id for r in interaction.user.roles))
        )
        if not can_close:
            return await interaction.response.send_message("❌ You don't have permission to close this ticket.", ephemeral=True)

        await interaction.response.send_message("🔒 Generating transcript and closing ticket in **5 seconds**...")

        # Build plain-text transcript
        lines = [
            f"=== {guild.name} — TICKET TRANSCRIPT ===",
            f"Channel: #{ch.name}",
            f"Topic: {ch.topic or 'N/A'}",
            f"Closed By: {interaction.user} ({interaction.user.id})",
            f"Closed At (UTC): {discord.utils.utcnow().strftime('%Y-%m-%d %H:%M:%S UTC')}",
            "=" * 44,
            "",
        ]
        msg_count = 0
        async for msg in ch.history(limit=500, oldest_first=True):
            msg_count += 1
            ts = msg.created_at.strftime("%Y-%m-%d %H:%M:%S")
            body = msg.content or ""
            if msg.attachments:
                att_urls = ", ".join(a.url for a in msg.attachments)
                body = f"{body} [Attachments: {att_urls}]".strip()
            if not body and msg.embeds:
                body = f"[Embed: {msg.embeds[0].title or 'Untitled'}]"
            lines.append(f"[{ts}] {msg.author} ({msg.author.id}): {body}")

        transcript_bytes = "\n".join(lines).encode("utf-8")
        filename = f"transcript-{ch.name}.txt"

        log_embed = discord.Embed(
            title="🔒 Ticket Closed",
            color=0xE74C3C,
            timestamp=discord.utils.utcnow(),
        )
        log_embed.add_field(name="Ticket", value=f"`#{ch.name}`", inline=True)
        log_embed.add_field(name="Opened By", value=f"<@{owner_id}> (`{owner_id}`)", inline=True)
        log_embed.add_field(name="Closed By", value=f"{interaction.user.mention}", inline=True)
        log_embed.add_field(name="Messages Logged", value=str(msg_count), inline=True)
        await send_log(guild, log_embed, file=discord.File(io.BytesIO(transcript_bytes), filename=filename))

        if owner_id:
            owner = guild.get_member(owner_id)
            if owner:
                await notify_user_dm(
                    owner,
                    guild,
                    "Ticket Closed",
                    f"Your ticket `#{ch.name}` has been closed. A copy of your transcript is attached.",
                    str(interaction.user),
                    0x3498DB,
                    file=discord.File(io.BytesIO(transcript_bytes), filename=filename),
                )

        await asyncio.sleep(5)
        try:
            await ch.delete(reason=f"Ticket closed by {interaction.user}")
        except discord.HTTPException:
            pass


# ================= BOT SETUP =================
intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.moderation = True


class AllInOneModBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=intents)
        self.web_runner = None
        self.spam_tracker: dict[tuple[int, int], deque[float]] = defaultdict(lambda: deque(maxlen=10))
        self.audit_delete_counts: dict[int, int] = {}
        self.bot_deleted_msgs: set[int] = set()

    async def setup_hook(self):
        init_db()

        # Register persistent ticket views so buttons survive restarts
        self.add_view(TicketPanelView())
        self.add_view(TicketControlView())

        await self.tree.sync()

        # Lightweight health server for Render Free Web Service
        app = web.Application()
        app.router.add_get("/", lambda request: web.Response(text=f"{BOT_NAME} is online."))
        self.web_runner = web.AppRunner(app)
        await self.web_runner.setup()
        port = int(os.environ.get("PORT", 10000))
        site = web.TCPSite(self.web_runner, "0.0.0.0", port)
        await site.start()
        print(f"Health server running on port {port}")


bot = AllInOneModBot()


# ================= SERVER ALLOW-LIST & READY =================
@bot.event
async def on_ready():
    print(f"{BOT_NAME} logged in as {bot.user} ({bot.user.id})")
    await bot.change_presence(
        activity=discord.Activity(type=discord.ActivityType.watching, name="Server Security, Tickets & Logs")
    )
    if ALLOWED_SERVER_ID:
        for guild in list(bot.guilds):
            if guild.id != ALLOWED_SERVER_ID:
                await guild.leave()


@bot.event
async def on_guild_join(guild: discord.Guild):
    if ALLOWED_SERVER_ID and guild.id != ALLOWED_SERVER_ID:
        await guild.leave()


# ================= JOIN / LEAVE LOGGING =================
@bot.event
async def on_member_join(member: discord.Member):
    account_age_days = (discord.utils.utcnow() - member.created_at).days
    is_new_alt = account_age_days < 7

    embed = discord.Embed(
        title="📥 Member Joined" + (" — ⚠️ NEW ACCOUNT" if is_new_alt else ""),
        color=0xF39C12 if is_new_alt else 0x2ECC71,
        timestamp=discord.utils.utcnow(),
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.add_field(name="Member", value=f"{member.mention} (`{member}`)", inline=True)
    embed.add_field(name="User ID", value=f"`{member.id}`", inline=True)
    embed.add_field(name="Member Count", value=str(member.guild.member_count), inline=True)
    embed.add_field(
        name="Account Created",
        value=f"<t:{int(member.created_at.timestamp())}:F> (<t:{int(member.created_at.timestamp())}:R>)",
        inline=False,
    )
    if is_new_alt:
        embed.add_field(name="Security Notice", value="Account is under 7 days old — monitor for raiding/alt activity.", inline=False)
    await send_log(member.guild, embed)


@bot.event
async def on_member_remove(member: discord.Member):
    leave_type = "Left Voluntarily"
    mod_info = None

    await asyncio.sleep(0.75)
    try:
        now = discord.utils.utcnow()
        async for entry in member.guild.audit_logs(limit=5, action=discord.AuditLogAction.kick):
            if entry.target and entry.target.id == member.id and (now - entry.created_at).total_seconds() <= 10:
                leave_type = "Kicked by Moderator"
                mod_info = f"{entry.user.mention} — Reason: {entry.reason or 'No reason'}"
                break
    except (discord.Forbidden, Exception):
        pass

    roles = [r.mention for r in member.roles if r != member.guild.default_role]
    roles_text = ", ".join(roles[:15]) if roles else "None"

    embed = discord.Embed(
        title="📤 Member Left",
        color=0xE74C3C,
        timestamp=discord.utils.utcnow(),
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.add_field(name="Member", value=f"{member.mention} (`{member}`)", inline=True)
    embed.add_field(name="User ID", value=f"`{member.id}`", inline=True)
    embed.add_field(name="Status", value=leave_type, inline=True)
    if mod_info:
        embed.add_field(name="Moderator Action", value=clip(mod_info, 500), inline=False)
    if member.joined_at:
        embed.add_field(name="Joined Server", value=f"<t:{int(member.joined_at.timestamp())}:R>", inline=True)
    embed.add_field(name="Remaining Members", value=str(member.guild.member_count), inline=True)
    embed.add_field(name="Roles Held", value=clip(roles_text, 900), inline=False)
    await send_log(member.guild, embed)


# ================= MEMBER ROLE & NICKNAME CHANGE LOGGING =================
@bot.event
async def on_member_update(before: discord.Member, after: discord.Member):
    # 1. Role changes
    added_roles = [r for r in after.roles if r not in before.roles]
    removed_roles = [r for r in before.roles if r not in after.roles]

    if added_roles or removed_roles:
        actor_text = "Unknown / System"
        await asyncio.sleep(0.75)
        try:
            now = discord.utils.utcnow()
            async for entry in after.guild.audit_logs(limit=6, action=discord.AuditLogAction.member_role_update):
                if entry.target and entry.target.id == after.id and (now - entry.created_at).total_seconds() <= 10:
                    if entry.user:
                        actor_text = f"{entry.user.mention} (`{entry.user}`)"
                    break
        except discord.Forbidden:
            actor_text = "Unknown *(Missing 'View Audit Log')*"
        except Exception:
            pass

        embed = discord.Embed(
            title="🎭 Member Roles Updated",
            color=0x9B59B6,
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(name="Member", value=f"{after.mention} (`{after.id}`)", inline=True)
        embed.add_field(name="Changed By", value=actor_text, inline=True)
        if added_roles:
            embed.add_field(name="➕ Roles Added", value=", ".join(r.mention for r in added_roles), inline=False)
        if removed_roles:
            embed.add_field(name="➖ Roles Removed", value=", ".join(r.mention for r in removed_roles), inline=False)
        await send_log(after.guild, embed)

    # 2. Nickname changes
    if before.nick != after.nick:
        embed = discord.Embed(
            title="🏷️ Nickname Changed",
            color=0x3498DB,
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(name="Member", value=f"{after.mention} (`{after.id}`)", inline=True)
        embed.add_field(name="Before", value=before.nick or f"*{before.name}*", inline=True)
        embed.add_field(name="After", value=after.nick or f"*{after.name}*", inline=True)
        await send_log(after.guild, embed)


# ================= MESSAGE DELETE LOGGER (WHO DELETED + CONTENT) =================
@bot.event
async def on_message_delete(message: discord.Message):
    if not message.guild or message.author.bot:
        return

    deleter_text = f"{message.author.mention} (`{message.author}`) — *Self-deleted*"

    if message.id in bot.bot_deleted_msgs:
        bot.bot_deleted_msgs.discard(message.id)
        deleter_text = f"{bot.user.mention} — *AutoMod / Bot*"
    else:
        await asyncio.sleep(0.75)
        try:
            now = discord.utils.utcnow()
            async for entry in message.guild.audit_logs(limit=6, action=discord.AuditLogAction.message_delete):
                target_match = entry.target and entry.target.id == message.author.id
                chan_match = getattr(entry.extra, "channel", None) and entry.extra.channel.id == message.channel.id
                if not (target_match and chan_match):
                    continue

                entry_count = getattr(entry.extra, "count", 1)
                prev_count = bot.audit_delete_counts.get(entry.id, 0)
                age_sec = (now - entry.created_at).total_seconds()

                if (prev_count == 0 and age_sec <= 10) or (entry_count > prev_count):
                    bot.audit_delete_counts[entry.id] = entry_count
                    if entry.user:
                        deleter_text = f"{entry.user.mention} (`{entry.user}`) — *Moderator*"
                    break
        except discord.Forbidden:
            deleter_text = "Unknown *(Grant 'View Audit Log' permission to detect who deleted)*"
        except Exception:
            pass

    embed = discord.Embed(
        title="🗑️ Message Deleted",
        color=0xE74C3C,
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(name="Message Author", value=f"{message.author.mention} (`{message.author.id}`)", inline=True)
    embed.add_field(name="Deleted By", value=deleter_text, inline=True)
    embed.add_field(name="Channel", value=message.channel.mention, inline=True)
    embed.add_field(name="Deleted Message", value=clip(message.content), inline=False)

    if message.attachments:
        att_list = "\n".join(f"• {a.filename}: {a.url}" for a in message.attachments[:5])
        embed.add_field(name="Attachments", value=clip(att_list, 900), inline=False)

    embed.set_footer(text=f"Message ID: {message.id}")
    await send_log(message.guild, embed)


# ================= MESSAGE EDIT LOGGER (WHO EDITED + BEFORE/AFTER) =================
@bot.event
async def on_message_edit(before: discord.Message, after: discord.Message):
    if not before.guild or before.author.bot:
        return
    if before.content == after.content:
        return

    embed = discord.Embed(
        title="✏️ Message Edited",
        description=f"[Jump to Message]({after.jump_url})",
        color=0xF1C40F,
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(name="Edited By", value=f"{before.author.mention} (`{before.author.id}`)", inline=True)
    embed.add_field(name="Channel", value=before.channel.mention, inline=True)
    embed.add_field(name="Before", value=clip(before.content, 1000), inline=False)
    embed.add_field(name="After", value=clip(after.content, 1000), inline=False)
    embed.set_footer(text=f"Message ID: {after.id}")
    await send_log(before.guild, embed)


# ================= REAL-TIME AUTOMOD ENGINE =================
@bot.event
async def on_message(message: discord.Message):
    if not message.guild or message.author.bot:
        return

    automod_on = db_get_config(message.guild.id)["automod_enabled"]
    perms = message.author.guild_permissions
    is_staff = perms.administrator or perms.manage_messages

    if automod_on and not is_staff:
        violation = None
        content = message.content or ""
        low = content.lower()

        for word in BAD_WORDS:
            if word and re.search(rf"\b{re.escape(word)}\b", low):
                violation = f"Blocked language detected (`{word}`)"
                break

        if not violation and INVITE_REGEX.search(content):
            violation = "Unauthorized Discord invite link"

        if not violation and (len(message.mentions) + len(message.role_mentions)) >= MAX_MENTIONS:
            violation = f"Mass mention spam ({len(message.mentions) + len(message.role_mentions)} pings)"

        if not violation:
            letters = [c for c in content if c.isalpha()]
            if len(letters) >= CAPS_MIN_LEN:
                upper_ratio = sum(1 for c in letters if c.isupper()) / len(letters)
                if upper_ratio >= CAPS_RATIO:
                    violation = "Excessive ALL-CAPS shouting"

        if not violation:
            now = time.monotonic()
            key = (message.guild.id, message.author.id)
            dq = bot.spam_tracker[key]
            dq.append(now)
            while dq and (now - dq[0]) > SPAM_WINDOW:
                dq.popleft()
            if len(dq) >= SPAM_LIMIT:
                dq.clear()
                violation = f"Message spam ({SPAM_LIMIT} messages in {int(SPAM_WINDOW)}s)"

        if violation:
            bot.bot_deleted_msgs.add(message.id)
            try:
                await message.delete()
            except discord.HTTPException:
                pass

            warn_id, total_warns = db_add_warning(
                message.guild.id, message.author.id, bot.user.id, f"[AutoMod] {violation}"
            )
            dm_sent = await notify_user_dm(
                message.author,
                message.guild,
                "AutoMod Warning",
                violation,
                f"{BOT_NAME} (AutoMod)",
                0xE67E22,
                extra=f"Warning #{warn_id} | Total Warnings: **{total_warns}**",
            )

            try:
                await message.channel.send(
                    f"🛡️ {message.author.mention} **AutoMod:** {violation} (Warning **{total_warns}**).",
                    delete_after=6,
                )
            except discord.HTTPException:
                pass

            log_embed = discord.Embed(
                title="🛡️ AutoMod Triggered",
                color=0xE67E22,
                timestamp=discord.utils.utcnow(),
            )
            log_embed.add_field(name="User", value=f"{message.author.mention} (`{message.author.id}`)", inline=True)
            log_embed.add_field(name="Channel", value=message.channel.mention, inline=True)
            log_embed.add_field(name="Violation", value=violation, inline=True)
            log_embed.add_field(name="Total Warnings", value=f"{total_warns} (DM Sent: {'Yes' if dm_sent else 'No'})", inline=True)
            log_embed.add_field(name="Blocked Content", value=clip(content), inline=False)
            await send_log(message.guild, log_embed)

            await enforce_warning_escalation(message.guild, message.author, total_warns, "AutoMod")
            return

    await bot.process_commands(message)


# ================= SLASH COMMANDS: TICKET SYSTEM =================
@bot.tree.command(name="ticketsetup", description="Set the category and staff role for tickets")
@app_commands.checks.has_permissions(administrator=True)
async def cmd_ticketsetup(
    interaction: discord.Interaction,
    category: discord.CategoryChannel | None = None,
    staff_role: discord.Role | None = None,
):
    updates = {}
    if category:
        updates["ticket_category_id"] = category.id
    if staff_role:
        updates["staff_role_id"] = staff_role.id
    if updates:
        db_update_config(interaction.guild.id, **updates)

    cfg = db_get_config(interaction.guild.id)
    cat_txt = f"<#{cfg['ticket_category_id']}>" if cfg["ticket_category_id"] else "Auto (`Tickets` category)"
    role_txt = f"<@&{cfg['staff_role_id']}>" if cfg["staff_role_id"] else "Not set (`@here` ping)"
    await interaction.response.send_message(
        f"✅ Ticket settings updated:\n• **Category:** {cat_txt}\n• **Staff Role:** {role_txt}",
        ephemeral=True,
    )


@bot.tree.command(name="ticketpanel", description="Post the interactive Ticket Support panel in a channel")
@app_commands.checks.has_permissions(administrator=True)
async def cmd_ticketpanel(
    interaction: discord.Interaction,
    channel: discord.TextChannel | None = None,
    category: discord.CategoryChannel | None = None,
    staff_role: discord.Role | None = None,
):
    target_ch = channel or interaction.channel
    updates = {}
    if category:
        updates["ticket_category_id"] = category.id
    if staff_role:
        updates["staff_role_id"] = staff_role.id
    if updates:
        db_update_config(interaction.guild.id, **updates)

    embed = discord.Embed(
        title=f"🎫 {interaction.guild.name} — Support & Ticket Desk",
        description=(
            "Need help from staff, Military Police, or High Command? Click one of the buttons below to open a private ticket:\n\n"
            "🎫 **General Support** — Questions, verification help, or server issues\n"
            "🛡️ **Report / MP Issue** — Report rulebreakers, raiders, or MP abuse\n"
            "🎖️ **Rank / Appeal** — Rank sync requests, BMT passes, or ban/warn appeals\n"
            "🤝 **Partnership / HC** — Server partnerships, merges, or High Command inquiries"
        ),
        color=0xF1C40F,
    )
    embed.set_footer(text=f"{BOT_NAME} • One open ticket per member")
    await target_ch.send(embed=embed, view=TicketPanelView())
    await interaction.response.send_message(f"✅ Ticket panel posted in {target_ch.mention}!", ephemeral=True)


@bot.tree.command(name="adduser", description="Add another member to the current ticket channel")
@app_commands.checks.has_permissions(manage_messages=True)
async def cmd_adduser(interaction: discord.Interaction, member: discord.Member):
    if not is_ticket_channel(interaction.channel):
        return await interaction.response.send_message("❌ Run this command inside an active ticket channel.", ephemeral=True)
    await interaction.channel.set_permissions(member, view_channel=True, send_messages=True, read_message_history=True)
    await interaction.response.send_message(f"➕ Added {member.mention} to this ticket.")


@bot.tree.command(name="removeuser", description="Remove a member from the current ticket channel")
@app_commands.checks.has_permissions(manage_messages=True)
async def cmd_removeuser(interaction: discord.Interaction, member: discord.Member):
    if not is_ticket_channel(interaction.channel):
        return await interaction.response.send_message("❌ Run this command inside an active ticket channel.", ephemeral=True)
    await interaction.channel.set_permissions(member, overwrite=None)
    await interaction.response.send_message(f"➖ Removed {member.mention} from this ticket.")


# ================= SLASH COMMANDS: WARNINGS & PUNISHMENTS =================
@bot.tree.command(name="warn", description="Warn a member and notify them via DM")
@app_commands.checks.has_permissions(moderate_members=True)
async def cmd_warn(interaction: discord.Interaction, member: discord.Member, reason: str):
    err = check_hierarchy(interaction, member)
    if err:
        return await interaction.response.send_message(err, ephemeral=True)

    warn_id, total = db_add_warning(interaction.guild.id, member.id, interaction.user.id, reason)
    dm_ok = await notify_user_dm(
        member, interaction.guild, "Official Server Warning", reason, str(interaction.user), 0xF1C40F,
        extra=f"Warning ID: `#{warn_id}` | Total Warnings: **{total}**",
    )

    embed = discord.Embed(title="⚠️ Member Warned", color=0xF1C40F, timestamp=discord.utils.utcnow())
    embed.add_field(name="Member", value=f"{member.mention} (`{member.id}`)", inline=True)
    embed.add_field(name="Moderator", value=interaction.user.mention, inline=True)
    embed.add_field(name="Warnings", value=f"Total: **{total}** (ID `#{warn_id}`)", inline=True)
    embed.add_field(name="Reason", value=clip(reason, 500), inline=False)
    embed.set_footer(text=f"DM Notification Sent: {'Yes' if dm_ok else 'No (DMs closed)'}")

    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, embed)
    await enforce_warning_escalation(interaction.guild, member, total, str(interaction.user))


@bot.tree.command(name="warnings", description="View all warnings for a member")
@app_commands.checks.has_permissions(moderate_members=True)
async def cmd_warnings(interaction: discord.Interaction, member: discord.Member):
    rows = db_get_warnings(interaction.guild.id, member.id)
    if not rows:
        return await interaction.response.send_message(f"✅ {member.mention} has **0 warnings**.", ephemeral=True)

    lines = [f"**#{wid}** (<t:{ts}:d>) by <@{mod_id}>: {reason}" for wid, mod_id, reason, ts in rows[:15]]
    embed = discord.Embed(title=f"📋 Warnings for {member} ({len(rows)} total)", description="\n".join(lines), color=0x3498DB)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="clearwarn", description="Clear one warning by ID, or clear all warnings for a member")
@app_commands.checks.has_permissions(moderate_members=True)
async def cmd_clearwarn(interaction: discord.Interaction, member: discord.Member, warn_id: int | None = None):
    removed = db_clear_warnings(interaction.guild.id, member.id, warn_id)
    if removed == 0:
        return await interaction.response.send_message("No matching warning found to remove.", ephemeral=True)

    msg = f"Cleared warning `#{warn_id}` for {member.mention}." if warn_id else f"Cleared all **{removed}** warnings for {member.mention}."
    await interaction.response.send_message(f"✅ {msg}")
    log = discord.Embed(title="🧹 Warnings Cleared", description=f"{interaction.user.mention}: {msg}", color=0x2ECC71, timestamp=discord.utils.utcnow())
    await send_log(interaction.guild, log)


@bot.tree.command(name="timeout", description="Timeout (mute) a member for a number of minutes")
@app_commands.checks.has_permissions(moderate_members=True)
async def cmd_timeout(interaction: discord.Interaction, member: discord.Member, minutes: app_commands.Range[int, 1, 40320], reason: str):
    err = check_hierarchy(interaction, member)
    if err:
        return await interaction.response.send_message(err, ephemeral=True)

    until = discord.utils.utcnow() + datetime.timedelta(minutes=minutes)
    dm_ok = await notify_user_dm(
        member, interaction.guild, f"Server Timeout ({minutes} min)", reason, str(interaction.user), 0xE67E22,
    )
    await member.timeout(until, reason=f"{interaction.user}: {reason}")

    embed = discord.Embed(title="🔇 Member Timed Out", color=0xE67E22, timestamp=discord.utils.utcnow())
    embed.add_field(name="Member", value=f"{member.mention} (`{member.id}`)", inline=True)
    embed.add_field(name="Moderator", value=interaction.user.mention, inline=True)
    embed.add_field(name="Duration", value=f"{minutes} minute(s)", inline=True)
    embed.add_field(name="Reason", value=clip(reason, 500), inline=False)
    embed.set_footer(text=f"DM Notification Sent: {'Yes' if dm_ok else 'No (DMs closed)'}")

    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, embed)


@bot.tree.command(name="untimeout", description="Remove timeout from a member")
@app_commands.checks.has_permissions(moderate_members=True)
async def cmd_untimeout(interaction: discord.Interaction, member: discord.Member, reason: str = "Timeout lifted"):
    await member.timeout(None, reason=f"{interaction.user}: {reason}")
    embed = discord.Embed(title="🔊 Timeout Removed", description=f"{member.mention} was untimed out by {interaction.user.mention}.\n**Reason:** {reason}", color=0x2ECC71, timestamp=discord.utils.utcnow())
    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, embed)


@bot.tree.command(name="kick", description="Kick a member and DM them the reason first")
@app_commands.checks.has_permissions(kick_members=True)
async def cmd_kick(interaction: discord.Interaction, member: discord.Member, reason: str):
    err = check_hierarchy(interaction, member)
    if err:
        return await interaction.response.send_message(err, ephemeral=True)

    dm_ok = await notify_user_dm(
        member, interaction.guild, "Kicked From Server", reason, str(interaction.user), 0xE74C3C,
    )
    await member.kick(reason=f"{interaction.user}: {reason}")

    embed = discord.Embed(title="🥾 Member Kicked", color=0xE74C3C, timestamp=discord.utils.utcnow())
    embed.add_field(name="Member", value=f"{member} (`{member.id}`)", inline=True)
    embed.add_field(name="Moderator", value=interaction.user.mention, inline=True)
    embed.add_field(name="Reason", value=clip(reason, 500), inline=False)
    embed.set_footer(text=f"DM Notification Sent: {'Yes' if dm_ok else 'No (DMs closed)'}")

    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, embed)


@bot.tree.command(name="ban", description="Ban a member and DM them the reason first")
@app_commands.checks.has_permissions(ban_members=True)
async def cmd_ban(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str,
    delete_days: app_commands.Range[int, 0, 7] = 0,
):
    err = check_hierarchy(interaction, member)
    if err:
        return await interaction.response.send_message(err, ephemeral=True)

    dm_ok = await notify_user_dm(
        member, interaction.guild, "Banned From Server", reason, str(interaction.user), 0x992D22,
    )
    await member.ban(reason=f"{interaction.user}: {reason}", delete_message_days=delete_days)

    embed = discord.Embed(title="🔨 Member Banned", color=0x992D22, timestamp=discord.utils.utcnow())
    embed.add_field(name="Member", value=f"{member} (`{member.id}`)", inline=True)
    embed.add_field(name="Moderator", value=interaction.user.mention, inline=True)
    embed.add_field(name="Reason", value=clip(reason, 500), inline=False)
    embed.set_footer(text=f"DM Notification Sent: {'Yes' if dm_ok else 'No (DMs closed)'}")

    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, embed)


@bot.tree.command(name="unban", description="Unban a user by their Discord User ID")
@app_commands.checks.has_permissions(ban_members=True)
async def cmd_unban(interaction: discord.Interaction, user_id: str, reason: str = "Appeal approved"):
    try:
        user = await bot.fetch_user(int(user_id.strip()))
        await interaction.guild.unban(user, reason=f"{interaction.user}: {reason}")
    except Exception as e:
        return await interaction.response.send_message(f"Could not unban `{user_id}`: {e}", ephemeral=True)

    embed = discord.Embed(title="🔓 User Unbanned", description=f"**{user}** (`{user.id}`) was unbanned by {interaction.user.mention}.\n**Reason:** {reason}", color=0x2ECC71, timestamp=discord.utils.utcnow())
    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, embed)


# ================= SLASH COMMANDS: CHANNEL & SERVER ADMIN =================
@bot.tree.command(name="purge", description="Bulk delete messages (optionally from one specific member)")
@app_commands.checks.has_permissions(manage_messages=True)
async def cmd_purge(interaction: discord.Interaction, amount: app_commands.Range[int, 1, 100], member: discord.Member | None = None):
    await interaction.response.defer(ephemeral=True)
    check = (lambda m: m.author.id == member.id) if member else None
    deleted = await interaction.channel.purge(limit=amount, check=check)
    for m in deleted:
        bot.bot_deleted_msgs.add(m.id)

    target_txt = f" from {member.mention}" if member else ""
    await interaction.followup.send(f"🧹 Deleted **{len(deleted)}** message(s){target_txt}.", ephemeral=True)

    log = discord.Embed(
        title="🧹 Bulk Purge Executed",
        description=f"{interaction.user.mention} purged **{len(deleted)}** messages{target_txt} in {interaction.channel.mention}.",
        color=0x3498DB,
        timestamp=discord.utils.utcnow(),
    )
    await send_log(interaction.guild, log)


@bot.tree.command(name="lock", description="Lock a channel so @everyone cannot send messages")
@app_commands.checks.has_permissions(manage_channels=True)
async def cmd_lock(interaction: discord.Interaction, channel: discord.TextChannel | None = None, reason: str = "Channel locked by staff"):
    ch = channel or interaction.channel
    await ch.set_permissions(interaction.guild.default_role, send_messages=False, reason=f"{interaction.user}: {reason}")
    await interaction.response.send_message(f"🔒 Locked {ch.mention}. **Reason:** {reason}")
    await send_log(interaction.guild, discord.Embed(title="🔒 Channel Locked", description=f"{ch.mention} locked by {interaction.user.mention}\n**Reason:** {reason}", color=0xE74C3C, timestamp=discord.utils.utcnow()))


@bot.tree.command(name="unlock", description="Unlock a channel for @everyone")
@app_commands.checks.has_permissions(manage_channels=True)
async def cmd_unlock(interaction: discord.Interaction, channel: discord.TextChannel | None = None):
    ch = channel or interaction.channel
    await ch.set_permissions(interaction.guild.default_role, send_messages=None, reason=f"Unlocked by {interaction.user}")
    await interaction.response.send_message(f"🔓 Unlocked {ch.mention}.")
    await send_log(interaction.guild, discord.Embed(title="🔓 Channel Unlocked", description=f"{ch.mention} unlocked by {interaction.user.mention}", color=0x2ECC71, timestamp=discord.utils.utcnow()))


@bot.tree.command(name="slowmode", description="Set channel slowmode in seconds (0 to disable)")
@app_commands.checks.has_permissions(manage_channels=True)
async def cmd_slowmode(interaction: discord.Interaction, seconds: app_commands.Range[int, 0, 21600], channel: discord.TextChannel | None = None):
    ch = channel or interaction.channel
    await ch.edit(slowmode_delay=seconds)
    status = f"set to **{seconds}s**" if seconds > 0 else "**disabled**"
    await interaction.response.send_message(f"🐢 Slowmode in {ch.mention} {status}.")


@bot.tree.command(name="nick", description="Change or reset a member's nickname")
@app_commands.checks.has_permissions(manage_nicknames=True)
async def cmd_nick(interaction: discord.Interaction, member: discord.Member, nickname: str | None = None):
    err = check_hierarchy(interaction, member)
    if err:
        return await interaction.response.send_message(err, ephemeral=True)
    await member.edit(nick=nickname)
    msg = f"Changed {member.mention}'s nickname to **{nickname}**." if nickname else f"Reset {member.mention}'s nickname."
    await interaction.response.send_message(f"✅ {msg}")


@bot.tree.command(name="role", description="Add or remove a role from a member")
@app_commands.checks.has_permissions(manage_roles=True)
@app_commands.choices(action=[
    app_commands.Choice(name="Add Role", value="add"),
    app_commands.Choice(name="Remove Role", value="remove"),
])
async def cmd_role(interaction: discord.Interaction, action: app_commands.Choice[str], member: discord.Member, role: discord.Role):
    if role >= interaction.guild.me.top_role:
        return await interaction.response.send_message("That role is higher than or equal to my bot role.", ephemeral=True)
    if interaction.user.id != interaction.guild.owner_id and role >= interaction.user.top_role:
        return await interaction.response.send_message("You cannot manage a role equal to or higher than your highest role.", ephemeral=True)

    if action.value == "add":
        await member.add_roles(role, reason=f"Added by {interaction.user}")
        txt = f"Added {role.mention} to {member.mention}."
    else:
        await member.remove_roles(role, reason=f"Removed by {interaction.user}")
        txt = f"Removed {role.mention} from {member.mention}."

    await interaction.response.send_message(f"✅ {txt}")
    await send_log(interaction.guild, discord.Embed(title="🎭 Role Updated", description=f"{interaction.user.mention}: {txt}", color=0x3498DB, timestamp=discord.utils.utcnow()))


@bot.tree.command(name="setlogs", description="Set the channel where all logs and transcripts are posted")
@app_commands.checks.has_permissions(administrator=True)
async def cmd_setlogs(interaction: discord.Interaction, channel: discord.TextChannel):
    db_update_config(interaction.guild.id, log_channel_id=channel.id)
    await interaction.response.send_message(f"✅ All moderation, join/leave, role, message, and ticket logs will now be sent to {channel.mention}.")


@bot.tree.command(name="automod", description="Enable or disable server AutoMod")
@app_commands.checks.has_permissions(administrator=True)
async def cmd_automod(interaction: discord.Interaction, enabled: bool):
    db_update_config(interaction.guild.id, automod_enabled=enabled)
    await interaction.response.send_message(f"🛡️ AutoMod is now **{'ENABLED' if enabled else 'DISABLED'}**.")


# ================= ERROR HANDLER =================
@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        msg = "❌ You don't have permission to use this command."
    elif isinstance(error, app_commands.BotMissingPermissions):
        msg = "❌ I am missing required Discord permissions to complete that action."
    else:
        msg = f"❌ Command error: `{error}`"

    if interaction.response.is_done():
        await interaction.followup.send(msg, ephemeral=True)
    else:
        await interaction.response.send_message(msg, ephemeral=True)


bot.run(BOT_TOKEN)
